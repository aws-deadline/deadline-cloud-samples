# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Build the GR1T2 robot kit the retarget steps read, from public sources only.

Usage: python robot_assets.py --out <kit dir> [--scripts <dir with retarget_*.py and trophy_task/>]

The kit layout is the one retarget_common.py expects (ROOT = <kit dir>):

  scripts/retarget_*.py                  copied from --scripts (the bundle's own task scripts)
  retarget/assets/gr1t2/                 GR1T2_fourier_hand_6dof.urdf + meshes/*_collision.stl, derived from
                                         NVIDIA's GR1T2 USD by retarget_usd_to_urdf.py
  retarget/assets/nvidia/IsaacLab/...    the DexPilot hand URDFs Isaac Lab ships on its asset server
  retarget/_ref/isaaclab-v2.3.2/...      the DexPilot hand configs from Isaac Lab v2.3.2 on GitHub
  retarget/grasps, retarget/placement.json, assets/build/
                                         the trophy task's grasps, placement and object meshes (trophy_task/)

Every download is pinned in robot_assets.lock.json by URL and SHA-256. The robot USD itself is only read here
to derive the URDF and is not kept in the kit.
"""

import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
LOCK = os.path.join(HERE, "robot_assets.lock.json")
MAX_JOINT_FRAME_MISMATCH_MM = 0.01


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch(url, dest, want):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    for attempt in range(1, 4):
        try:
            tmp = dest + ".part"
            with urllib.request.urlopen(url, timeout=120) as r, open(tmp, "wb") as f:
                shutil.copyfileobj(r, f)
            got = sha256(tmp)
            if got != want:
                os.remove(tmp)
                raise RuntimeError(f"SHA-256 mismatch for {url}: got {got}, want {want}")
            os.replace(tmp, dest)
            return
        except RuntimeError:
            raise
        except Exception as exc:  # network errors: retry
            print(f"[robot] download attempt {attempt} failed: {url}: {exc}", flush=True)
            time.sleep(5 * attempt)
    raise RuntimeError(f"could not download {url}")


def meshes_digest(mesh_dir):
    h = hashlib.sha256()
    for f in sorted(os.listdir(mesh_dir)):
        h.update(f.encode() + b"\0" + bytes.fromhex(sha256(os.path.join(mesh_dir, f))))
    return h.hexdigest()


def build(out, scripts):
    lock = json.loads(Path(LOCK).read_text(encoding="utf-8"))
    lock_id = sha256(LOCK)
    # The task's own files, replaced even when the kit is already built, so edits and deletions take effect.
    # retarget/assets holds the downloaded and derived robot files, so it stays.
    os.makedirs(os.path.join(out, "scripts"), exist_ok=True)
    for f in glob.glob(os.path.join(out, "scripts", "retarget_*.py")):
        os.remove(f)
    shutil.rmtree(os.path.join(out, "retarget", "grasps"), ignore_errors=True)
    shutil.rmtree(os.path.join(out, "assets"), ignore_errors=True)
    for f in glob.glob(os.path.join(scripts, "retarget_*.py")):
        shutil.copy2(f, os.path.join(out, "scripts"))
    task = os.path.join(scripts, "trophy_task")
    shutil.copytree(os.path.join(task, "retarget"), os.path.join(out, "retarget"), dirs_exist_ok=True)
    shutil.copytree(os.path.join(task, "assets"), os.path.join(out, "assets"), dirs_exist_ok=True)

    marker = os.path.join(out, "robot_kit.json")
    if os.path.isfile(marker) and json.loads(Path(marker).read_text(encoding="utf-8")).get("lock_sha256") == lock_id:
        print(f"[robot] kit already built at {out}")
        return
    work = tempfile.mkdtemp(prefix="robot-kit-", dir=os.environ.get("TMPDIR"))
    try:
        for d in lock["downloads"]:
            dest = os.path.join(work if d["dest"].startswith("_src/") else out, d["dest"])
            print(f"[robot] {d['url']}", flush=True)
            fetch(d["url"], dest, d["sha256"])

        # Derive the arm-IK URDF with OpenUSD's pip package (pxr without Isaac Sim), installed into a scratch
        # directory on PYTHONPATH so the converter also sees this interpreter's numpy, scipy and trimesh.
        site = os.path.join(work, "site")
        req = os.path.join(work, "converter-requirements.txt")
        with open(req, "w") as f:
            f.write("\n".join(lock["converter"]["pip"]) + "\n")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                               "--no-deps", "--require-hashes", "--target", site, "-r", req])
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, [site, os.environ.get("PYTHONPATH")])))
        py = sys.executable
        usd = os.path.join(work, "_src", "GR1T2_fourier_hand_6dof", "GR1T2_fourier_hand_6dof.usd")
        gr1t2 = os.path.join(out, "retarget", "assets", "gr1t2")
        res = subprocess.run([py, os.path.join(scripts, "retarget_usd_to_urdf.py"), usd, gr1t2],
                             capture_output=True, text=True, env=env)
        sys.stdout.write(res.stdout)
        sys.stderr.write(res.stderr)
        if res.returncode:
            raise RuntimeError("retarget_usd_to_urdf.py failed")
        m = re.search(r"max joint-frame mismatch vs USD ([0-9.eE+-]+) mm", res.stdout)
        if not m or float(m.group(1)) > MAX_JOINT_FRAME_MISMATCH_MM:
            raise RuntimeError(f"derived URDF does not match the USD's joint frames ({m.group(1) if m else '?'} mm)")
        der = lock["derived"]
        got_urdf = sha256(os.path.join(out, der["urdf"]))
        got_meshes = meshes_digest(os.path.join(gr1t2, "meshes"))
        if got_urdf != der["urdf_sha256"] or got_meshes != der["meshes_digest"]:
            print("[robot] WARNING: derived URDF or meshes differ byte-wise from the reference build "
                  f"(urdf {got_urdf}, meshes {got_meshes}); the joint-frame check passed", flush=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    with open(marker, "w") as f:
        json.dump({"lock_sha256": lock_id, "urdf_sha256": got_urdf, "meshes_digest": got_meshes,
                   "sources": [{k: d[k] for k in ("url", "sha256", "license")} for d in lock["downloads"]]},
                  f, indent=1)
    print(f"[robot] kit ready at {out}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--scripts", default=HERE)
    a = ap.parse_args()
    build(os.path.abspath(a.out), os.path.abspath(a.scripts))


if __name__ == "__main__":
    main()
