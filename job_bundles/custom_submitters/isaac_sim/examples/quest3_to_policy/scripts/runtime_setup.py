#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""Build, or reuse, the cached Python environment a workload runs in.

Runs inside the session (called by runtime_env.sh), with the session's own
interpreter. Stdlib only, Python >= 3.8, so it works in any environment.

Why this exists: the workloads run on the public isaaclab conda package, so
what they need on top (LeRobot at a pinned commit, a shared-library ffmpeg,
CPython 3.12 for GR00T) is installed here, once per (base python,
requirements) on the fleet's persistent volume, and reused by every later
session on that worker.

Layout under ROOT (``<persistent volume>/deadline-physical-ai/envs``):

    <key>/            one environment; <key> hashes the base python + requirements
      venv/           python -m venv --system-site-packages
      opt/            --tarball contents (bin/ on PATH, lib/ on LD_LIBRARY_PATH)
      constraints.txt every protected package pinned to the base environment's version
      activate.sh     sourced by runtime_env.sh
      .complete       written last; its presence is what "ready" means
    <key>.lock        flock(2) lock; concurrent sessions on one worker wait

Requirements format (one entry per line, ``#`` comments allowed):

    SPEC                      a pip requirement, installed with the constraints
    --no-deps SPEC            installed without its dependencies
    --tarball URL SHA256      extracted (top directory stripped) into opt/

Any other line starting with ``-`` is rejected: an arbitrary pip option (an
index URL, say) would change what gets installed without changing the key.

Command:
    runtime_setup.py ensure --root R --python PY --requirements FILE
        prints ``PAI_ENV_DIR=<dir>`` as its last line
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request

#: Bump to invalidate every cached environment (the layout or build steps changed).
LAYER_VERSION = "1"

#: Packages the conda environment provides that an install must never replace.
#: Their installed versions become constraints, so a requirement that needs a
#: different version fails to resolve instead of silently shadowing the
#: environment's CUDA build. The first six are pinned for the CUDA build.
PROTECTED_NAMES = (
    "packaging",
    "numpy",
    "lxml",
    "torch",
    "torchvision",
    "imageio",
    "torchaudio",
    "triton",
    "warp-lang",
)
PROTECTED_PREFIXES = ("nvidia-", "isaacsim", "isaaclab", "omni")

LOCK_TIMEOUT_S = int(os.environ.get("DEADLINE_PAI_LOCK_TIMEOUT_S", "5400"))
LOCK_POLL_S = float(os.environ.get("DEADLINE_PAI_LOCK_POLL_S", "2"))
COMPLETE = ".complete"

_DIRECTIVES = ("--no-deps", "--tarball")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class SetupError(Exception):
    """A requirements file that cannot be honored, or a build step that failed."""


def log(msg: str) -> None:
    print(f"[runtime] {msg}", flush=True)


# ------------------------------------------------------------------ parsing --


def parse_requirements(text: str) -> list:
    """Return ``[(kind, args)]``; ``kind`` is pip/nodeps/tarball.

    Raises :class:`SetupError` on any line it cannot honor, before anything is built.
    """
    entries = []
    for number, raw in enumerate((text or "").splitlines(), 1):
        line = raw.split(" #", 1)[0].strip() if not raw.lstrip().startswith("#") else ""
        if not line:
            continue
        where = f"line {number}: {raw.strip()!r}"
        if not line.startswith("-"):
            entries.append(("pip", (line,)))
            continue
        head, _, rest = line.partition(" ")
        rest = rest.strip()
        if head not in _DIRECTIVES:
            raise SetupError(
                f"{where}: unsupported option {head!r}; allowed: {', '.join(_DIRECTIVES)}"
            )
        if not rest:
            raise SetupError(f"{where}: {head} needs an argument")
        if head == "--no-deps":
            if rest.startswith("-"):
                raise SetupError(f"{where}: --no-deps takes one requirement")
            entries.append(("nodeps", (rest,)))
        else:  # --tarball
            parts = rest.split()
            if len(parts) != 2 or not parts[0].startswith("https://") or not _SHA256_RE.match(parts[1]):
                raise SetupError(f"{where}: --tarball needs an https URL and a lowercase sha256")
            entries.append(("tarball", (parts[0], parts[1])))
    return entries


def env_key(python: str, entries: list) -> str:
    """Stable key for one environment. ``python`` is the base interpreter's path,
    which names the conda environment (its hash changes with its packages)."""
    doc = {
        "layer": LAYER_VERSION,
        "python": python,
        "entries": [[kind, list(args)] for kind, args in entries],
    }
    blob = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(blob).hexdigest()[:20]


def _canon(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def is_protected(name: str) -> bool:
    canon = _canon(name)
    return canon in PROTECTED_NAMES or canon.startswith(PROTECTED_PREFIXES)


def constraints_for(installed: dict) -> list:
    """``name==version`` for every protected distribution."""
    return [f"{name}=={installed[name]}" for name in sorted(installed) if is_protected(name)]


# -------------------------------------------------------------------- lock --


@contextlib.contextmanager
def locked(path: str, timeout: float = LOCK_TIMEOUT_S, poll: float = LOCK_POLL_S):
    """Exclusive ``flock`` on ``path``. Released by the kernel if we die, so a
    crashed session never wedges the next one (unlike a pid file)."""
    import fcntl

    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)  # sessions run as the queue's job user, so owner-only is enough
    try:
        start = time.monotonic()
        announced = -1.0
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                waited = time.monotonic() - start
                if waited >= timeout:
                    raise SetupError(
                        f"timed out after {int(waited)}s waiting for {path}; another session "
                        "on this worker is still building the environment"
                    )
                if waited - announced >= 60 or announced < 0:
                    log(f"waiting for another session to finish building ({int(waited)}s)")
                    announced = waited
                time.sleep(poll)
        yield
    finally:
        os.close(fd)


def is_complete(env_dir: str) -> bool:
    return os.path.isfile(os.path.join(env_dir, COMPLETE))


def ensure(root: str, key: str, build) -> str:
    """Return a ready environment dir, calling ``build(env_dir)`` at most once
    across concurrent callers. A dir without the marker is a crashed build and
    is rebuilt from scratch (venvs are not relocatable, so build in place)."""
    env_dir = os.path.join(root, key)
    if is_complete(env_dir):
        log(f"reusing environment {env_dir}")
        return env_dir
    os.makedirs(root, exist_ok=True)
    with locked(env_dir + ".lock"):
        if is_complete(env_dir):
            log(f"reusing environment {env_dir} (built by another session)")
            return env_dir
        if os.path.exists(env_dir):
            log(f"removing incomplete environment {env_dir}")
            shutil.rmtree(env_dir)
        os.makedirs(env_dir)
        started = time.monotonic()
        build(env_dir)
        tmp = os.path.join(env_dir, COMPLETE + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"key": key, "built_s": round(time.monotonic() - started, 1)}, fh)
        os.replace(tmp, os.path.join(env_dir, COMPLETE))
        log(f"built environment {env_dir} in {time.monotonic() - started:.0f}s")
    return env_dir


# ---------------------------------------------------------------- building --


def _run(argv: list, **kw) -> None:
    log("$ " + " ".join(argv))
    proc = subprocess.run(argv, **kw)
    if proc.returncode != 0:
        what = " ".join([os.path.basename(argv[0])] + [str(a) for a in argv[1:4]])
        raise SetupError(f"{what} exited {proc.returncode}")


def _download(url: str, dest: str, attempts: int = 3) -> None:
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(url, timeout=300) as resp, open(dest, "wb") as out:
                shutil.copyfileobj(resp, out, 1 << 20)
            return
        except OSError as exc:
            if attempt == attempts:
                raise SetupError(f"download failed: {url}: {exc}") from exc
            log(f"download attempt {attempt} failed ({exc}); retrying")
            time.sleep(10 * attempt)


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _extract(archive: str, dest: str, strip: int = 1) -> None:
    """Extract ``archive`` into ``dest``, dropping ``strip`` leading components
    and refusing members that would land outside ``dest``."""
    dest = os.path.realpath(dest)

    def inside(path: str) -> bool:
        path = os.path.realpath(path)
        return path == dest or path.startswith(dest + os.sep)

    with tarfile.open(archive) as tar:
        members = []
        for m in tar.getmembers():
            parts = m.name.split("/")[strip:]
            if not parts or parts == [""]:
                continue
            m.name = "/".join(parts)
            target = os.path.join(dest, m.name)
            if os.path.isabs(m.name) or not inside(target):
                raise SetupError(f"refusing archive member outside the target: {m.name}")
            if m.issym() and not inside(os.path.join(os.path.dirname(target), m.linkname)):
                raise SetupError(f"refusing symlink outside the target: {m.name}")
            if m.islnk():
                # Hard link names are archive-relative, so strip them too.
                m.linkname = "/".join(m.linkname.split("/")[strip:])
                if not inside(os.path.join(dest, m.linkname)):
                    raise SetupError(f"refusing hard link outside the target: {m.name}")
            if not (m.isfile() or m.isdir() or m.issym() or m.islnk()):
                continue  # no devices or fifos
            # Owned by whoever extracts, never by the archive's uids.
            m.uid = m.gid = 0
            m.uname = m.gname = ""
            m.mode &= 0o755 if not m.isdir() else 0o775
            members.append(m)
        kwargs = {"filter": "tar"} if hasattr(tarfile, "tar_filter") else {}
        tar.extractall(dest, members=members, **kwargs)  # noqa: S202 - members vetted above


_FREEZE = (
    "import json,importlib.metadata as m\n"
    "d={}\n"
    "for x in m.distributions():\n"
    "    n=x.metadata.get('Name')\n"
    "    if n and n not in d: d[n]=x.version\n"
    "print(json.dumps(d))\n"
)


def installed_versions(python: str) -> dict:
    """Every distribution ``python`` can see (venv and the conda environment's
    site-packages). First on the path wins, the same rule the import system uses."""
    out = subprocess.run([python, "-c", _FREEZE], capture_output=True, text=True)
    if out.returncode != 0:
        raise SetupError(f"cannot list installed packages: {out.stderr.strip()[-500:]}")
    return json.loads(out.stdout.strip().splitlines()[-1])


def build(env_dir: str, base_python: str, entries: list) -> None:
    venv = os.path.join(env_dir, "venv")
    _run([base_python, "-m", "venv", "--system-site-packages", "--without-pip", venv])
    vpy = os.path.join(venv, "bin", "python")
    # The conda environment's pip, reached through the system site-packages; pip
    # then installs into the venv (sys.prefix) and sees the environment's packages
    # as installed. Bootstrap one only if it has none.
    if subprocess.run([vpy, "-m", "pip", "--version"], capture_output=True).returncode != 0:
        _run([vpy, "-m", "ensurepip", "--default-pip"])

    before = installed_versions(vpy)
    constraints = constraints_for(before)
    cpath = os.path.join(env_dir, "constraints.txt")
    with open(cpath, "w", encoding="utf-8") as fh:
        fh.write("\n".join(constraints) + "\n")
    log(f"constraints ({len(constraints)}): " + ", ".join(constraints))

    opt = os.path.join(env_dir, "opt")
    for kind, args in entries:
        if kind == "tarball":
            url, sha = args
            with tempfile.TemporaryDirectory(prefix="pai-tar-", dir=env_dir) as tmp:
                path = os.path.join(tmp, "archive")
                log(f"downloading {url}")
                _download(url, path)
                if _sha256(path) != sha:
                    raise SetupError(f"sha256 mismatch for {url}")
                os.makedirs(opt, exist_ok=True)
                _extract(path, opt, strip=1)

    pip = [vpy, "-m", "pip", "install", "--no-input", "--disable-pip-version-check",
           "--progress-bar", "off", "-c", cpath]
    nodeps = [args[0] for kind, args in entries if kind == "nodeps"]
    if nodeps:
        _run(pip + ["--no-deps"] + nodeps)
    specs = [args[0] for kind, args in entries if kind == "pip"]
    if specs:
        _run(pip + specs)

    after = installed_versions(vpy)
    changed = sorted(
        f"{n} {before[n]} -> {after.get(n)}" for n in before if is_protected(n) and after.get(n) != before[n]
    )
    if changed:
        raise SetupError("an install replaced packages the conda environment provides: " + "; ".join(changed))

    _write_activate(env_dir, venv, os.path.isdir(opt))


def _write_activate(env_dir, venv, has_opt) -> None:
    path_parts = [os.path.join(venv, "bin")]
    lib_parts = []
    if has_opt:
        path_parts.append(os.path.join(env_dir, "opt", "bin"))
        lib_parts.append(os.path.join(env_dir, "opt", "lib"))
    lines = [
        "# Generated by runtime_setup.py. Sourced by runtime_env.sh.",
        f"export PAI_ENV_DIR='{env_dir}'",
        f"export VIRTUAL_ENV='{venv}'",
        f"export PATH='{':'.join(path_parts)}':\"$PATH\"",
    ]
    if lib_parts:
        lines.append(f"export LD_LIBRARY_PATH='{':'.join(lib_parts)}'\"${{LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}}\"")
    with open(os.path.join(env_dir, "activate.sh"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


# --------------------------------------------------------------------- main --


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("command", choices=("ensure",))
    p.add_argument("--root", required=True)
    p.add_argument("--python", required=True)
    p.add_argument("--requirements", required=True)
    args = p.parse_args(argv)
    try:
        with open(args.requirements, encoding="utf-8") as fh:
            entries = parse_requirements(fh.read())
        if not entries:
            log("no requirements: nothing to build")
            return 0
        env_dir = ensure(args.root, env_key(args.python, entries), lambda d: build(d, args.python, entries))
    except SetupError as exc:
        print(f"[runtime] ERROR: {exc}", file=sys.stderr, flush=True)
        return 1
    print(f"PAI_ENV_DIR={env_dir}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
