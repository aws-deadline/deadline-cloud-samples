#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""Download the GR00T inputs the Fine-tune and Evaluate steps need, once per worker.

    gr00t_fetch.py code --commit-file F --out-file F
        Isaac-GR00T source (Apache-2.0) at one commit, from GitHub. Standard library only.
    gr00t_fetch.py model --model-id-file F --revision-file F --backbone-id-file F
                         --backbone-revision-file F --out-file F
        The GR00T checkpoint (every file) and the VLM backbone's config and tokenizer files (no
        weights) from the Hugging Face Hub. Needs huggingface_hub: run it through
        ``gr00t_run.sh --online``, which also passes HF_TOKEN when the job has one.

The *-file arguments hold the values (embedded job files, never interpolated into a shell). The
downloads go under $PAI_ROOT/gr00t-inputs (the code) and HF_HOME (the Hub cache), so a second task
on the same worker reuses them. --out-file receives KEY=PATH lines: CODE, or WEIGHTS and BACKBONE.

The job runs `model` only in steps that check AcceptNvidiaGr00tModelLicense first, and this script
checks it again (PAI_ACCEPT_NVIDIA_GR00T_LICENSE) so that nothing downloads the model weights unless
you accepted NVIDIA's model license.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import shutil
import sys
import tarfile
import tempfile
import time
import urllib.request

CODE_URL = "https://github.com/NVIDIA/Isaac-GR00T/archive/{commit}.tar.gz"
#: Backbone files read by Isaac-GR00T's processor and model config. No weights.
BACKBONE_PATTERNS = ["*.json", "*.txt", "*.jinja", "tokenizer*", "vocab*", "merges*", "README.md"]
MODEL_CARD = "https://huggingface.co/nvidia/GR00T-N1.7-3B"


def safe_members(tf, top):
    """Every member of ``tf``, checked to extract only regular files, directories and
    links that stay inside ``top``. Raises ValueError on anything else."""
    members = []
    for m in tf.getmembers():
        parts = m.name.split("/")
        if m.name.startswith("/") or ".." in parts or parts[0] != top:
            raise ValueError(f"unexpected path {m.name!r}")
        if m.issym() or m.islnk():
            base = posixpath.dirname(m.name) if m.issym() else ""
            target = posixpath.normpath(posixpath.join(base, m.linkname))
            if m.linkname.startswith("/") or target.split("/")[0] != top:
                raise ValueError(f"link {m.name!r} points outside the archive")
        elif not (m.isfile() or m.isdir()):
            raise ValueError(f"unsupported member type {m.name!r}")
        members.append(m)
    return members


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read().strip()


def root():
    base = os.environ.get("PAI_ROOT") or os.environ.get("TMPDIR") or tempfile.gettempdir()
    path = os.path.join(base, "gr00t-inputs")
    os.makedirs(path, exist_ok=True)
    return path


def write_out(path, values):
    with open(path, "w", encoding="utf-8") as fh:
        fh.writelines(f"{k}={v}\n" for k, v in values.items())


def fetch_code(a):
    commit = read(a.commit_file)
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        print(
            f"ERROR: the Isaac-GR00T commit must be a full 40-character SHA, got {commit!r}",
            file=sys.stderr,
        )
        return 2
    dest = os.path.join(root(), f"isaac-gr00t-{commit}")
    if not os.path.isfile(os.path.join(dest, "gr00t", "__init__.py")):
        url = CODE_URL.format(commit=commit)
        tmp = tempfile.mkdtemp(prefix="isaac-gr00t-", dir=root())
        try:
            archive = os.path.join(tmp, "src.tar.gz")
            for attempt in range(1, 4):
                try:
                    print(f"[fetch] {url}", flush=True)
                    with urllib.request.urlopen(url, timeout=120) as r, open(archive, "wb") as fh:
                        shutil.copyfileobj(r, fh)
                    break
                except OSError as e:
                    if attempt == 3:
                        raise
                    print(f"[fetch] attempt {attempt} failed ({e}); retrying", flush=True)
                    time.sleep(10 * attempt)
            with tarfile.open(archive) as tf:
                try:
                    members = safe_members(tf, f"Isaac-GR00T-{commit}")
                except ValueError as e:
                    print(f"ERROR: refusing the Isaac-GR00T archive: {e}", file=sys.stderr)
                    return 2
                try:
                    tf.extractall(tmp, members=members, filter="data")
                except TypeError:  # Python without extraction filters: members were vetted above
                    tf.extractall(tmp, members=members)  # noqa: S202
            src = os.path.join(tmp, f"Isaac-GR00T-{commit}")
            with open(os.path.join(src, "GR00T_COMMIT"), "w", encoding="utf-8") as fh:
                fh.write(commit + "\n")
            if not os.path.isdir(dest):
                os.rename(src, dest)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    if not os.path.isfile(os.path.join(dest, "gr00t", "__init__.py")):
        print(f"ERROR: {dest} has no gr00t/__init__.py", file=sys.stderr)
        return 2
    print(f"[fetch] Isaac-GR00T {commit[:7]} at {dest}", flush=True)
    write_out(a.out_file, {"CODE": dest})
    return 0


def fetch_model(a):
    if os.environ.get("PAI_ACCEPT_NVIDIA_GR00T_LICENSE") != "true":
        print(
            "ERROR: AcceptNvidiaGr00tModelLicense is not true, so the GR00T weights are not downloaded.\n"
            f"Read the model card and license at {MODEL_CARD}.",
            file=sys.stderr,
        )
        return 3
    from huggingface_hub import snapshot_download

    model_id, revision = read(a.model_id_file), read(a.revision_file)
    backbone_id, backbone_rev = read(a.backbone_id_file), read(a.backbone_revision_file)
    for name, value in (("model", revision), ("backbone", backbone_rev)):
        if not re.fullmatch(r"[0-9a-f]{40}", value):
            print(
                f"ERROR: the {name} revision must be a full 40-character commit SHA, got {value!r}",
                file=sys.stderr,
            )
            return 2
    for name, value in (("model", model_id), ("backbone", backbone_id)):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*", value):
            print(
                f"ERROR: the {name} id must be a Hub repo id like org/name, got {value!r}",
                file=sys.stderr,
            )
            return 2
    token = "yes" if os.environ.get("HF_TOKEN") else "no"
    print(
        f"[fetch] {model_id}@{revision} (token: {token}, HF_HOME={os.environ.get('HF_HOME', '')})",
        flush=True,
    )
    weights = snapshot_download(repo_id=model_id, revision=revision)
    cfg = os.path.join(weights, "config.json")
    if not os.path.isfile(cfg):
        print(f"ERROR: {model_id} has no config.json", file=sys.stderr)
        return 2
    with open(cfg, encoding="utf-8") as fh:
        model_type = json.load(fh).get("model_type")
    if model_type != "Gr00tN1d7":
        print(
            f"ERROR: {model_id} is model_type {model_type!r}; this job fine-tunes Gr00tN1d7 checkpoints",
            file=sys.stderr,
        )
        return 2
    size = sum(os.path.getsize(os.path.join(r, f)) for r, _d, fs in os.walk(weights) for f in fs)
    print(f"[fetch] {weights} ({size / 2 ** 30:.2f} GiB)", flush=True)
    print(
        f"[fetch] {backbone_id}@{backbone_rev}: config and tokenizer files only",
        flush=True,
    )
    backbone = snapshot_download(
        repo_id=backbone_id, revision=backbone_rev, allow_patterns=BACKBONE_PATTERNS
    )
    if not os.path.isfile(os.path.join(backbone, "config.json")):
        print(f"ERROR: {backbone_id} has no config.json", file=sys.stderr)
        return 2
    write_out(a.out_file, {"WEIGHTS": weights, "BACKBONE": backbone})
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("code")
    c.add_argument("--commit-file", required=True)
    c.add_argument("--out-file", required=True)
    m = sub.add_parser("model")
    for name in (
        "--model-id-file",
        "--revision-file",
        "--backbone-id-file",
        "--backbone-revision-file",
        "--out-file",
    ):
        m.add_argument(name, required=True)
    a = ap.parse_args(argv)
    return fetch_code(a) if a.cmd == "code" else fetch_model(a)


if __name__ == "__main__":
    sys.exit(main())
