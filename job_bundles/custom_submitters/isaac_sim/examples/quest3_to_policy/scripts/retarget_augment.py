"""MimicGen-style augmentation of one seated source clip: new cube start poses, object-centric approach, re-planned
contact phases.

For each of K sampled cube start poses (sheet / base frame, Stage A: the trophy base is fixed):
  * "near" samples: the source spot +- jitter (uniform per axis), any yaw in the cube's 90 deg symmetry range;
  * "sheet" samples: anywhere on an annulus around the base (radius AUG_R_MIN..AUG_R_MAX), any yaw, so start poses
    cover the sheet between and beyond the six printed spots.
The human hand track before the release frame is moved rigidly with the cube (T_new @ inv(T_source), MimicGen's
object-centric transform); the planner (retarget_clips.Retargeter) re-plans grasp, lift, transport, insert and
release for the new pose and writes one gr1t2.npz per release profile in --variants. Infeasible samples are
recorded, not failures.

Writes <out>/plans/<entry>/gr1t2.npz (+ retarget_report.json), entry = <clip>__s<NN>__<profile>, and
<out>/samples.json (every sample with its pose, mode and planning result), and <out>/batch.txt: the replay order,
every sample's first profile, then the next profiles (augment_replay skips a sample once one profile seated).

Usage: python retarget_augment.py --demo-dir OUT/demos/CLIP --variants slow,blend --k 28 --seed 7 --out OUT/aug/CLIP
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import sys
import time

import numpy as np
from scipy.spatial.transform import Rotation as R
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

AUG_R_MIN, AUG_R_MAX = 0.082, 0.100   # m from the base center: clears the hex base (50 mm) at any cube yaw
SHEET_HALF = (0.1395, 0.108)          # US Letter landscape half extents (m)


def sample_poses(cube_start, k, seed, jitter_m, sheet_fraction):
    rng = np.random.default_rng(seed)
    import retarget_common as C
    x0, y0 = cube_start[0, 3], cube_start[1, 3]
    out, tries = [], 0
    while len(out) < k and tries < 100 * k:
        tries += 1
        mode = "sheet" if rng.random() < sheet_fraction else "near"
        if mode == "near":
            x, y = x0 + rng.uniform(-jitter_m, jitter_m), y0 + rng.uniform(-jitter_m, jitter_m)
        else:
            r, a = rng.uniform(AUG_R_MIN, AUG_R_MAX), rng.uniform(-np.pi, np.pi)
            x, y = r * np.cos(a), r * np.sin(a)
        if np.hypot(x, y) < AUG_R_MIN:
            continue
        if abs(x) > SHEET_HALF[0] - C.CUBE_HALF or abs(y) > SHEET_HALF[1] - C.CUBE_HALF:
            continue
        yaw = rng.uniform(-45.0, 45.0)
        out.append(dict(x_mm=float(x * 1000), y_mm=float(y * 1000), yaw_deg=float(yaw), mode=mode))
    return out


def transformed_demo(demo, pose):
    import retarget_common as C
    d = {k: (v.copy() if isinstance(v, np.ndarray) else v) for k, v in demo.items()}
    T_new = C.make_T(R.from_euler("z", pose["yaw_deg"], degrees=True).as_matrix(),
                     [pose["x_mm"] / 1000, pose["y_mm"] / 1000, demo["cube_start"][2, 3]])
    D = T_new @ np.linalg.inv(demo["cube_start"])
    n = int(demo["release_frame"])
    for side in ("right", "left"):
        kp = d[f"{side}_kp"]
        kp[:n] = kp[:n] @ D[:3, :3].T + D[:3, 3]
        w = d[f"{side}_wrist"]
        w[:n] = D @ w[:n]
    d["cube_start"] = T_new
    d["cube_yaw_deg"] = np.float64(pose["yaw_deg"])
    return d


_RT = None


def _init(fingers, squeeze):
    global _RT
    import retarget_clips as RC
    _RT = RC.Retargeter(fingers=fingers, squeeze_scale=squeeze)


def _plan(job):
    import retarget_clips as RC  # noqa: F401
    i, pose, demo, name, variants, out = job
    rec = dict(sample=i, **pose, entries=[], ok=False)
    t0 = time.time()
    try:
        d = transformed_demo(demo, pose)
        for v in variants:
            _RT.release_profile = v
            npz, met = _RT.run(d, name)
            entry = f"{name}__s{i:02d}__{v}"
            od = os.path.join(out, "plans", entry)
            os.makedirs(od, exist_ok=True)
            meta = json.loads(str(npz["meta"]))
            meta.update(augment=dict(source_clip=name, sample=i, pose=pose, release_variant=v))
            npz["meta"] = np.array(json.dumps(meta))
            np.savez_compressed(os.path.join(od, "gr1t2.npz"), **npz)
            Path(os.path.join(od, "retarget_report.json")).write_text(json.dumps(met, indent=1), encoding="utf-8")
            rec["entries"].append(dict(entry=entry, variant=v, release_dz_mm=met["contact_plan"]["release_dz_mm"],
                                       grasp=met["contact_plan"]["grasp"]))
        rec["ok"] = True
    except RuntimeError as exc:   # infeasible pose: a result
        rec["reason"] = str(exc)
    finally:
        _RT.release_profile = "auto"
    rec["plan_s"] = time.time() - t0
    return rec


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo-dir", required=True)
    ap.add_argument("--variants", required=True, help="Release profiles to plan, in replay priority order.")
    ap.add_argument("--k", type=int, default=28)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--jitter-mm", type=float, default=15.0)
    ap.add_argument("--sheet-fraction", type=float, default=0.5)
    ap.add_argument("--fingers", type=int, default=4)
    ap.add_argument("--squeeze-scale", type=float, default=0.25)
    ap.add_argument("--procs", type=int, default=max(1, min(6, (os.cpu_count() or 2) - 1)))
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    name = os.path.basename(os.path.normpath(a.demo_dir))
    demo = dict(np.load(os.path.join(a.demo_dir, "demo.npz"), allow_pickle=False))
    variants = [v for v in a.variants.split(",") if v]
    poses = sample_poses(demo["cube_start"], a.k, a.seed, a.jitter_mm / 1000, a.sheet_fraction)
    os.makedirs(a.out, exist_ok=True)
    jobs = [(i, p, demo, name, variants, a.out) for i, p in enumerate(poses)]
    t0 = time.time()
    with mp.get_context("spawn").Pool(a.procs, initializer=_init, initargs=(a.fingers, a.squeeze_scale)) as pool:
        recs = pool.map(_plan, jobs, chunksize=1)
    order = [e["entry"] for r in recs if r["ok"] for e in r["entries"][:1]]
    order += [e["entry"] for r in recs if r["ok"] for e in r["entries"][1:]]
    with open(os.path.join(a.out, "batch.txt"), "w") as f:
        f.write("".join(os.path.join(a.out, "plans", e) + "\n" for e in order))
    summ = dict(source_clip=name, k=a.k, seed=a.seed, jitter_mm=a.jitter_mm, sheet_fraction=a.sheet_fraction,
                variants=variants, planned=sum(r["ok"] for r in recs), plan_wall_s=time.time() - t0, samples=recs)
    Path(os.path.join(a.out, "samples.json")).write_text(json.dumps(summ, indent=1), encoding="utf-8")
    print(f"[augment] {name}: {summ['planned']}/{len(recs)} samples planned, {len(order)} replay entries, "
          f"{summ['plan_wall_s']:.0f}s on {a.procs} procs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
