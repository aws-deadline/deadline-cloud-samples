#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""Stage the DART source plans from a verified dataset's plans/ (deterministic: the same list in every task).

Input: augment_mimicgen's `dataset`, whose plans/index.json lists every episode's verified plan
(plans/<name>/{gr1t2.npz, verify.json}). Sources = every non-augmented plan (the seated release variants of each
source clip) plus up to --aug-per-clip augmented plans per clip, spread by start-pose angle. A plan counts only when its verify.json says seated and stays.
Copies each gr1t2.npz to --stage-dir/<name>/ and writes --stage-dir/sources.txt (absolute paths).

Usage: python recovery_dart_sources.py --dataset DIR --stage-dir TMP [--aug-per-clip 8]
"""

import argparse
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gr1_common import read_json  # noqa: E402


def select(dataset, aug_per_clip):
    idx_path = os.path.join(dataset, "plans", "index.json")
    if not os.path.isfile(idx_path):
        raise SystemExit(f"ERROR: {dataset} has no plans/index.json: recovery_dart needs augment_mimicgen's dataset "
                         "(verified plans), not a plain LeRobot dataset")
    plans = read_json(idx_path)["plans"]
    for p in plans:   # plan names become directory names
        n = str(p.get("name", ""))
        if not n or "/" in n or "\\" in n or n.startswith(".") or " " in n:
            raise SystemExit(f"ERROR: bad plan name {n!r} in {idx_path}")

    def verified(p):
        vj = os.path.join(dataset, "plans", p["name"], "verify.json")
        npz = os.path.join(dataset, "plans", p["name"], "gr1t2.npz")
        if not (os.path.isfile(vj) and os.path.isfile(npz)):
            return False
        r = read_json(vj)
        return bool(r.get("seated") and r.get("seated_stays"))

    plans = [p for p in plans if verified(p)]
    chosen = sorted((p for p in plans if not p.get("augmented")), key=lambda p: p["name"])
    n_src = len(chosen)
    by_clip = {}
    for p in plans:
        if p.get("augmented"):
            by_clip.setdefault(p["clip"], []).append(p)
    for clip in sorted(by_clip):
        seated = sorted(by_clip[clip], key=lambda p: (p.get("start_pose_angle_rad") or 0.0, p["name"]))
        if aug_per_clip <= 0 or not seated:
            continue
        step = max(1, len(seated) // aug_per_clip)
        chosen += seated[::step][:aug_per_clip]
    return chosen, n_src


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--stage-dir", required=True)
    ap.add_argument("--aug-per-clip", type=int, default=8)
    a = ap.parse_args()
    ds, stage = os.path.abspath(a.dataset), os.path.abspath(a.stage_dir)
    chosen, n_src = select(ds, a.aug_per_clip)
    os.makedirs(stage, exist_ok=True)
    paths = []
    for p in chosen:
        d = os.path.join(stage, p["name"])
        os.makedirs(d, exist_ok=True)
        shutil.copy2(os.path.join(ds, "plans", p["name"], "gr1t2.npz"), os.path.join(d, "gr1t2.npz"))
        paths.append(d)
    with open(os.path.join(stage, "sources.txt"), "w") as f:
        f.write("".join(s + "\n" for s in paths))
    print(f"[dart-sources] {len(paths)} sources ({n_src} source variants + {len(paths) - n_src} augmented)")
    if not paths:
        print("ERROR: no verified plan in the input dataset", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
