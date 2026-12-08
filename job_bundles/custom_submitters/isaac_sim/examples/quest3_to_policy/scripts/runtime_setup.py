#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""Build, or reuse, the cached Python environment a workload runs in.

Runs INSIDE the session container (called by runtime_env.sh), with the image's
own interpreter. Stdlib only, Python >= 3.8, so it works in any image.

Why this exists: the workloads run on public, unmodified images
(nvcr.io/nvidia/isaac-lab, ...), so whatever the old custom image baked in
(LeRobot at a pinned commit, packages with Git LFS
assets, a shared-library ffmpeg, a few X11 libraries) is installed here
instead, ONCE per (image, requirements) on the fleet's persistent volume, and
reused by every later session on that worker.

Layout under ROOT (``<persistent volume>/deadline-physical-ai/envs``):

    <key>/            one environment; <key> hashes image id + requirements
      venv/           python -m venv --system-site-packages
      opt/            --tarball contents (bin/ on PATH, lib/ on LD_LIBRARY_PATH)
      sysroot/        --apt packages, extracted (not installed)
      src/<name>/     --lfs-source checkouts, installed editable
      shim/           python / python3 -> the image's python.sh (Isaac images)
      constraints.txt every protected package pinned to the image's version
      activate.sh     sourced by runtime_env.sh
      .complete       written last; its presence is what "ready" means
    <key>.lock        flock(2) lock; concurrent sessions on one worker wait

Requirements format (one entry per line, ``#`` comments allowed):

    SPEC                      a pip requirement, installed with the constraints
    --no-deps SPEC            installed without its dependencies
    --lfs-source NAME URL DIR a GitHub archive URL; Git LFS pointers in it are
                              replaced with the real objects, then DIR inside it
                              is installed editable, without dependencies
    --tarball URL SHA256      extracted (top directory stripped) into opt/
    --apt PKG [PKG ...]       downloaded with apt (plus missing dependencies)
                              and extracted into sysroot/; needs root + apt
    --constraint SPEC         an extra constraint, e.g. pin a package the
                              image does not ship

Any other line starting with ``-`` is rejected: an arbitrary pip option (an
index URL, say) would change what gets installed without changing the key.

Commands:
    runtime_setup.py ensure --root R --image I [--image-id ID] --python PY
                            --requirements FILE [--isaac-sim DIR]
        prints ``PAI_ENV_DIR=<dir>`` as its last line
    runtime_setup.py key ...same arguments...   prints the key only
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

#: Packages the image provides that an install must never replace. Their
#: installed versions become constraints, so a requirement that needs a
#: different version fails to resolve instead of silently shadowing the image's
#: CUDA build. The first six are pinned for the CUDA build.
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

_DIRECTIVES = ("--no-deps", "--lfs-source", "--tarball", "--apt", "--constraint")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_GITHUB_ARCHIVE_RE = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/archive/[^/]+\.tar\.gz$")
_APT_PKG_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]*(=[A-Za-z0-9.+:~-]+)?$")


class SetupError(Exception):
    """A requirements file that cannot be honoured, or a build step that failed."""


def log(msg: str) -> None:
    print(f"[runtime] {msg}", flush=True)


# ------------------------------------------------------------------ parsing --


def parse_requirements(text: str) -> list:
    """Return ``[(kind, args)]``; ``kind`` is pip/nodeps/lfs/tarball/apt/constraint.

    Raises :class:`SetupError` on any line it cannot honour, so a typo fails at
    submit time (the core validates with this same function) and not 20 minutes
    into a session.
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
        elif head == "--constraint":
            entries.append(("constraint", (rest,)))
        elif head == "--lfs-source":
            parts = rest.split()
            if len(parts) != 3:
                raise SetupError(f"{where}: --lfs-source needs NAME URL SUBDIR")
            name, url, subdir = parts
            if not re.match(r"^[A-Za-z0-9_.-]+$", name):
                raise SetupError(f"{where}: bad name {name!r}")
            if not _GITHUB_ARCHIVE_RE.match(url):
                raise SetupError(f"{where}: URL must be https://github.com/<owner>/<repo>/archive/<ref>.tar.gz")
            if subdir.startswith("/") or ".." in subdir.split("/"):
                raise SetupError(f"{where}: SUBDIR must be relative and stay inside the archive")
            entries.append(("lfs", (name, url, subdir)))
        elif head == "--tarball":
            parts = rest.split()
            if len(parts) != 2 or not parts[0].startswith("https://") or not _SHA256_RE.match(parts[1]):
                raise SetupError(f"{where}: --tarball needs an https URL and a lowercase sha256")
            entries.append(("tarball", (parts[0], parts[1])))
        elif head == "--apt":
            pkgs = rest.split()
            bad = [p for p in pkgs if not _APT_PKG_RE.match(p)]
            if bad:
                raise SetupError(f"{where}: not apt package names: {' '.join(bad)}")
            entries.append(("apt", tuple(pkgs)))
    return entries


def env_key(image: str, image_id: str, python: str, entries: list) -> str:
    """Stable key for one environment.

    The image ID (content digest) wins over the reference, so a moved tag gets a
    fresh environment; the reference is the fallback when the ID is unknown.
    """
    doc = {
        "layer": LAYER_VERSION,
        "image": image_id or image,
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


def constraints_for(installed: dict, extra: list) -> list:
    """``name==version`` for every protected distribution, plus explicit extras."""
    lines = [f"{name}=={installed[name]}" for name in sorted(installed) if is_protected(name)]
    return lines + list(extra)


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


def _download(url: str, dest: str, attempts: int = 3, headers: dict | None = None) -> None:
    for attempt in range(1, attempts + 1):
        try:
            req = urllib.request.Request(url, headers=headers or {})
            with urllib.request.urlopen(req, timeout=300) as resp, open(dest, "wb") as out:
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
            # Owned by whoever extracts (container root = the host job user),
            # never by the archive's uids, which map to unrepresentable subuids.
            m.uid = m.gid = 0
            m.uname = m.gname = ""
            m.mode &= 0o755 if not m.isdir() else 0o775
            members.append(m)
        kwargs = {"filter": "tar"} if hasattr(tarfile, "tar_filter") else {}
        tar.extractall(dest, members=members, **kwargs)  # noqa: S202 - members vetted above


_LFS_POINTER_RE = re.compile(
    rb"^version https://git-lfs\.github\.com/spec/v1\noid sha256:([0-9a-f]{64})\nsize (\d+)\n?$"
)


def lfs_pointers(tree: str) -> list:
    """``[(path, oid, size)]`` for every Git LFS pointer file under ``tree``."""
    found = []
    for dirpath, _dirs, files in os.walk(tree):
        for name in files:
            path = os.path.join(dirpath, name)
            try:
                if os.path.islink(path) or os.path.getsize(path) > 200:
                    continue
                with open(path, "rb") as fh:
                    match = _LFS_POINTER_RE.match(fh.read())
            except OSError:
                continue
            if match:
                found.append((path, match.group(1).decode(), int(match.group(2))))
    return found


def lfs_fetch(tree: str, owner: str, repo: str) -> int:
    """Replace LFS pointers under ``tree`` with their objects via the Git LFS
    batch API. GitHub archives contain only the pointers, and Isaac Sim reads a
    133-byte pointer as a corrupt USD deep into scene construction."""
    pointers = lfs_pointers(tree)
    if not pointers:
        return 0
    body = json.dumps(
        {
            "operation": "download",
            "transfers": ["basic"],
            "objects": [{"oid": oid, "size": size} for _p, oid, size in pointers],
        }
    ).encode()
    req = urllib.request.Request(
        f"https://github.com/{owner}/{repo}.git/info/lfs/objects/batch",
        data=body,
        headers={
            "Accept": "application/vnd.git-lfs+json",
            "Content-Type": "application/vnd.git-lfs+json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            answer = json.load(resp)
    except OSError as exc:
        raise SetupError(f"Git LFS batch request to {owner}/{repo} failed: {exc}") from exc
    by_oid = {o.get("oid"): o for o in answer.get("objects") or []}
    for path, oid, size in pointers:
        obj = by_oid.get(oid) or {}
        action = (obj.get("actions") or {}).get("download") or {}
        if not action.get("href"):
            raise SetupError(f"Git LFS has no download for {os.path.relpath(path, tree)}: {obj.get('error')}")
        tmp = path + ".lfs-tmp"
        _download(action["href"], tmp, headers=action.get("header") or {})
        if os.path.getsize(tmp) != size or _sha256(tmp) != oid:
            raise SetupError(f"Git LFS object for {os.path.relpath(path, tree)} failed verification")
        os.replace(tmp, path)
    log(f"fetched {len(pointers)} Git LFS object(s) for {owner}/{repo}")
    return len(pointers)


_FREEZE = (
    "import json,importlib.metadata as m\n"
    "d={}\n"
    "for x in m.distributions():\n"
    "    n=x.metadata.get('Name')\n"
    "    if n and n not in d: d[n]=x.version\n"
    "print(json.dumps(d))\n"
)


def installed_versions(python: str) -> dict:
    """Every distribution ``python`` can see (system site-packages and, for
    Isaac, everything setup_python_env.sh puts on PYTHONPATH). First on the path
    wins, the same rule the import system uses."""
    out = subprocess.run([python, "-c", _FREEZE], capture_output=True, text=True)
    if out.returncode != 0:
        raise SetupError(f"cannot list installed packages: {out.stderr.strip()[-500:]}")
    return json.loads(out.stdout.strip().splitlines()[-1])


def _site_packages(python: str) -> str:
    out = subprocess.run(
        [python, "-c", "import sysconfig;print(sysconfig.get_paths()['purelib'])"],
        capture_output=True,
        text=True,
    )
    if out.returncode != 0:
        raise SetupError("cannot locate the venv's site-packages")
    return out.stdout.strip()


def _apt_extract(pkgs: tuple, sysroot: str) -> None:
    if not shutil.which("apt-get") and not os.path.isdir("/isaac-sim"):
        # Not a Debian/Ubuntu image: a Conda queue environment session on the worker host (Amazon Linux 2023 on
        # service-managed fleets). The --apt lines are X11 libraries that Kit links in the Isaac Lab image; the
        # host provides what headless Kit needs, so skip them rather than fail.
        print(f"[runtime] no apt-get on this host: skipping --apt {' '.join(pkgs)}", file=sys.stderr)
        return
    if os.geteuid() != 0 or not shutil.which("apt-get") or not shutil.which("dpkg-deb"):
        raise SetupError("--apt needs root and apt-get/dpkg-deb (a Debian/Ubuntu image run as --user 0:0)")
    with tempfile.TemporaryDirectory(prefix="pai-apt-") as tmp:
        os.makedirs(os.path.join(tmp, "partial"))
        _run(["apt-get", "update", "-qq"])
        # --download-only fetches the packages plus whatever they need that the
        # image lacks, without touching the image; extracting them into sysroot/
        # lets the result live on the persistent volume.
        _run(
            ["apt-get", "install", "-y", "-qq", "--no-install-recommends", "--download-only",
             "-o", f"Dir::Cache::archives={tmp}", *pkgs]
        )
        debs = sorted(f for f in os.listdir(tmp) if f.endswith(".deb"))
        for deb in debs:
            _run(["dpkg-deb", "-x", os.path.join(tmp, deb), sysroot])
        log(f"extracted {len(debs)} package(s) into {sysroot}")


def _write_shims(env_dir: str, venv_python: str, isaac_sim: str) -> None:
    """``python``/``python3`` through the image's python.sh, the way the old image's
    /usr/local/bin/python shim did, but running the venv's interpreter
    (python.sh honours PYTHONEXE). python.sh also runs vulkan_check.sh and sets
    LD_PRELOAD=kit/libcarb.so and RESOURCE_NAME, which plain kit python lacks.

    python.sh ends in ``$python_exe "$@" || error_exit``, which turns EVERY failure
    into exit 1 (measured: a parity refusal's exit 3 arrived as
    1, after "There was an error running python"). So PYTHONEXE is a recorder,
    ``venv/bin/python-rc``, that runs the venv python and writes its exit code to
    ``$PAI_RC_FILE``; the shim exits with that code. Rewritten on every ensure, so
    environments cached on the volume pick up shim fixes.
    """
    shim = os.path.join(env_dir, "shim")
    os.makedirs(shim, exist_ok=True)
    recorder = os.path.join(os.path.dirname(venv_python), "python-rc")
    _write_exec(
        recorder,
        "#!/bin/bash\n"
        "# Generated by runtime_setup.py: run the venv python, record its exit code.\n"
        f"'{venv_python}' \"$@\"\n"
        "rc=$?\n"
        'if [ -n "${PAI_RC_FILE:-}" ]; then echo "$rc" > "$PAI_RC_FILE"; fi\n'
        'exit "$rc"\n',
    )
    body = (
        "#!/bin/bash\n"
        "# Generated by runtime_setup.py. python.sh collapses every failure to exit 1;\n"
        "# python-rc records the real code and this shim returns it.\n"
        'PAI_RC_FILE="$(mktemp "${TMPDIR:-/tmp}/pai-rc.XXXXXX")" || exit 70\n'
        "export PAI_RC_FILE\n"
        f"export PYTHONEXE='{recorder}'\n"
        f"'{isaac_sim}/python.sh' \"$@\"\n"
        "rc=$?\n"
        'if [ -s "$PAI_RC_FILE" ]; then rc="$(cat "$PAI_RC_FILE")"; fi\n'
        'rm -f "$PAI_RC_FILE"\n'
        'exit "$rc"\n'
    )
    for name in ("python", "python3"):
        _write_exec(os.path.join(shim, name), body)


def _write_exec(path: str, body: str) -> None:
    """Atomic: concurrent sessions may rewrite the same shim."""
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.chmod(tmp, 0o700)  # run only by the job user that wrote it
    os.replace(tmp, path)


def build(env_dir: str, base_python: str, entries: list, isaac_sim: str = "") -> None:
    venv = os.path.join(env_dir, "venv")
    _run([base_python, "-m", "venv", "--system-site-packages", "--without-pip", venv])
    vpy = os.path.join(venv, "bin", "python")
    # The image's own pip, reached through the system site-packages; pip then
    # installs into the venv (sys.prefix) and sees the image's packages as
    # installed. Bootstrap one only if the image has none.
    if subprocess.run([vpy, "-m", "pip", "--version"], capture_output=True).returncode != 0:
        _run([vpy, "-m", "ensurepip", "--default-pip"])

    before = installed_versions(vpy)
    extra = [args[0] for kind, args in entries if kind == "constraint"]
    constraints = constraints_for(before, extra)
    cpath = os.path.join(env_dir, "constraints.txt")
    with open(cpath, "w", encoding="utf-8") as fh:
        fh.write("\n".join(constraints) + "\n")
    log(f"constraints ({len(constraints)}): " + ", ".join(constraints))

    opt = os.path.join(env_dir, "opt")
    sysroot = os.path.join(env_dir, "sysroot")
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
        elif kind == "apt":
            os.makedirs(sysroot, exist_ok=True)
            _apt_extract(args, sysroot)

    pip = [vpy, "-m", "pip", "install", "--no-input", "--disable-pip-version-check",
           "--progress-bar", "off", "-c", cpath]
    editable = []
    for kind, args in entries:
        if kind == "lfs":
            name, url, subdir = args
            owner, repo = _GITHUB_ARCHIVE_RE.match(url).groups()
            src = os.path.join(env_dir, "src", name)
            os.makedirs(src)
            with tempfile.TemporaryDirectory(prefix="pai-src-", dir=env_dir) as tmp:
                path = os.path.join(tmp, "archive.tar.gz")
                log(f"downloading {url}")
                _download(url, path)
                _extract(path, src, strip=1)
            lfs_fetch(src, owner, repo)
            target = os.path.join(src, subdir)
            if not os.path.isdir(target):
                raise SetupError(f"{subdir} is not in {url}")
            editable += ["-e", target]
    nodeps = [args[0] for kind, args in entries if kind == "nodeps"]
    if nodeps or editable:
        _run(pip + ["--no-deps"] + nodeps + editable)
    specs = [args[0] for kind, args in entries if kind == "pip"]
    if specs:
        _run(pip + specs)

    after = installed_versions(vpy)
    changed = sorted(
        f"{n} {before[n]} -> {after.get(n)}" for n in before if is_protected(n) and after.get(n) != before[n]
    )
    if changed:
        raise SetupError("an install replaced packages the image provides: " + "; ".join(changed))

    site = _site_packages(vpy)
    if isaac_sim:
        _write_shims(env_dir, vpy, isaac_sim)
    _write_activate(env_dir, venv, site, isaac_sim, os.path.isdir(opt), os.path.isdir(sysroot))


def _write_activate(env_dir, venv, site, isaac_sim, has_opt, has_sysroot) -> None:
    path_parts = []
    if isaac_sim:
        path_parts.append(os.path.join(env_dir, "shim"))
    path_parts.append(os.path.join(venv, "bin"))
    if has_opt:
        path_parts.append(os.path.join(env_dir, "opt", "bin"))
    lib_parts = []
    if has_opt:
        lib_parts.append(os.path.join(env_dir, "opt", "lib"))
    if has_sysroot:
        for sub in ("usr/lib/x86_64-linux-gnu", "lib/x86_64-linux-gnu", "usr/lib"):
            lib_parts.append(os.path.join(env_dir, "sysroot", sub))
    lines = [
        "# Generated by runtime_setup.py. Sourced by runtime_env.sh.",
        f"export PAI_ENV_DIR='{env_dir}'",
        f"export VIRTUAL_ENV='{venv}'",
        f"export PATH='{':'.join(path_parts)}':\"$PATH\"",
    ]
    if lib_parts:
        lines.append(f"export LD_LIBRARY_PATH='{':'.join(lib_parts)}'\"${{LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}}\"")
    if isaac_sim:
        # setup_python_env.sh puts Isaac's own site-packages and every
        # pip_prebundle on PYTHONPATH, which outranks the venv. The old image
        # pip-installed INTO Isaac's site-packages, ahead of the prebundles; put
        # the venv first to keep that precedence. Protected packages cannot be
        # in the venv (the constraints pin them to the image's copies).
        lines.append(f"export PYTHONPATH='{site}'\"${{PYTHONPATH:+:$PYTHONPATH}}\"")
    with open(os.path.join(env_dir, "activate.sh"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


# --------------------------------------------------------------------- main --


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("command", choices=("ensure", "key"))
    p.add_argument("--root", required=True)
    p.add_argument("--image", default="")
    p.add_argument("--image-id", default="")
    p.add_argument("--python", required=True)
    p.add_argument("--requirements", required=True)
    p.add_argument("--isaac-sim", default="")
    args = p.parse_args(argv)
    try:
        with open(args.requirements, encoding="utf-8") as fh:
            entries = parse_requirements(fh.read())
        key = env_key(args.image, args.image_id, args.python, entries)
        if args.command == "key":
            print(key)
            return 0
        if not entries:
            log("no requirements: nothing to build")
            return 0
        if not args.image_id:
            log("WARNING: image id unknown; keying the environment on the image reference")
        env_dir = ensure(
            args.root, key, lambda d: build(d, args.python, entries, args.isaac_sim)
        )
        if args.isaac_sim:
            _write_shims(env_dir, os.path.join(env_dir, "venv", "bin", "python"), args.isaac_sim)
    except SetupError as exc:
        print(f"[runtime] ERROR: {exc}", file=sys.stderr, flush=True)
        return 1
    print(f"PAI_ENV_DIR={env_dir}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
