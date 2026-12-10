# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""DART-style perturb-and-recover variants of verified GR1T2 trophy plans.

For each source plan (a gr1t2.npz whose replay seated), write N perturbed copies. Each copy gets 1-3
perturbations at random times inside the reach ("approach") and pre-grasp ("descend") phases.

A perturbation is a joint-space offset d on the right arm's 7 joint targets (Gaussian, sigma from --sigmas,
clipped to the joint limits):
  * injection, M steps: executed target = nominal(k) + s(k) d, with s rising 0 -> 1 (min-jerk). This pushes the
    arm off its path, so the wrist ends up a few cm / degrees away.
  * recovery, R steps: executed target = nominal(k) + (1 - s'(k)) d, with the offset decaying 1 -> 0 (min-jerk).
    This re-solves from the perturbed state back onto the verified plan. Events start before the close phase,
    and the plan resumes where it paused, so grasp, lift, insert and release are the plan's own.

Action LABELS (DART: record the expert's action at the perturbed state, not the injected noise):
  * injection frames: the label is the recovery command from that state, nominal(k) + (1 - c) * offset_now with
    c = 1/R, so it already points back toward the plan;
  * recovery and nominal frames: the label is the executed target.
The executed targets go to "q" (what the replay applies). The labels go to "q_label" (what the dataset stores as
the action). Each event PAUSES the plan (the nominal target is held at that step) for its M + R steps, so the
episode grows by about 0.6-1 s per event and every per-step array is re-indexed (dart_src_idx = nominal step).

Usage: python recovery_dart_perturb.py --sources FILE (one plan dir per line) --shard I --num-shards N \
           --per-source K --seed S --urdf URDF --out DART_DIR
Writes DART_DIR/plans/<entry>/gr1t2.npz, entry = <source>__p<NN>__dart, and DART_DIR/batch_<I>.txt.
"""

import argparse
import json
import os
import sys
import xml.etree.ElementTree as ET
import zlib

import numpy as np
from pathlib import Path

RIGHT_ARM = ["right_shoulder_pitch_joint", "right_shoulder_roll_joint", "right_shoulder_yaw_joint",
             "right_elbow_pitch_joint", "right_wrist_yaw_joint", "right_wrist_roll_joint", "right_wrist_pitch_joint"]


def min_jerk(s):
    s = np.clip(s, 0.0, 1.0)
    return s * s * s * (10 - 15 * s + 6 * s * s)


def limits(urdf):
    out = {}
    for j in ET.parse(urdf).getroot().iter("joint"):
        lim = j.find("limit")
        if lim is not None and lim.get("lower") is not None:
            name = j.get("name").split("GR1T2_fourier_hand_6dof_")[-1]
            out[name] = (float(lim.get("lower")), float(lim.get("upper")))
    return out


def perturb(d, rng, sigmas, lim, n_max=3, phases=("approach", "descend")):
    """Returns (arrays to replace in the npz, events) or None. Each event PAUSES the plan at nominal step i (the
    nominal target is held) while the offset is injected over M steps and recovered over R steps, then the plan
    resumes at i. So a perturbation can land anywhere in the reach and pre-grasp, up to just before the close,
    and several can occur without crowding the window. Per-step arrays are re-indexed by the same map."""
    names = [str(x) for x in d["joint_names"]]
    pn = [str(x) for x in d["phase_names"]]
    ph = d["phase"]
    Q = d["q"].astype(np.float64)
    n = len(Q)
    arm = [names.index(j) for j in RIGHT_ARM]
    lo = np.array([lim[j][0] for j in RIGHT_ARM])
    hi = np.array([lim[j][1] for j in RIGHT_ARM])
    win = np.flatnonzero(np.isin(ph, [pn.index(p) for p in phases]))
    if len(win) < 8:
        return None
    n_ev = int(rng.integers(1, n_max + 1))
    # events start inside the chosen phases; the plan pauses there, so recovery is complete before the next phase
    # (close for the reach window, release for the carry window)
    starts = sorted(set(int(x) for x in rng.choice(win[2:], size=n_ev)))
    sigma = float(rng.choice(sigmas))
    src_idx, off_exec, off_label, events = [], [], [], []
    ev_at = {}
    for i0 in starts:
        M, R = int(rng.integers(3, 7)), int(rng.integers(8, 15))
        dq = rng.normal(0.0, sigma, size=7)
        base = Q[i0, arm]
        dq = np.clip(base + dq, lo + 0.02, hi - 0.02) - base     # keep the peak target inside the limits
        ev_at[i0] = (M, R, dq)
    for i in range(n):
        if i in ev_at:
            M, R, dq = ev_at[i]
            k0 = len(src_idx)
            for j in range(M):                  # injection: nominal held at i, offset rises
                off = min_jerk((j + 1) / M) * dq
                src_idx.append(i)
                off_exec.append(off)
                off_label.append((1.0 - 1.0 / R) * off)   # expert label: already returning from this state
            for j in range(R):                  # recovery: offset decays back onto the plan
                off = (1.0 - min_jerk((j + 1) / R)) * dq
                src_idx.append(i)
                off_exec.append(off)
                off_label.append(off)
            events.append(dict(start_step=k0, nominal_step=i, inject_steps=M, recover_steps=R, sigma_rad=sigma,
                               dq_rad=[round(float(x), 4) for x in dq],
                               dq_norm_rad=round(float(np.linalg.norm(dq)), 4), phase=pn[int(ph[i])]))
        src_idx.append(i)
        off_exec.append(np.zeros(7))
        off_label.append(np.zeros(7))
    if not events:
        return None
    src_idx = np.array(src_idx)
    q_exec, q_label = Q[src_idx].copy(), Q[src_idx].copy()
    q_exec[:, arm] += np.array(off_exec)
    q_label[:, arm] += np.array(off_label)
    hz = float(d["control_hz"])
    rep = {k: v[src_idx] for k, v in d.items()
           if isinstance(v, np.ndarray) and v.ndim >= 1 and len(v) == n and k not in ("q", "phase_names", "joint_names")}
    rep["t"] = np.arange(len(src_idx)) / hz
    rep["q"], rep["q_label"] = q_exec.astype(np.float32), q_label.astype(np.float32)
    rep["dart_src_idx"] = src_idx.astype(np.int32)
    return rep, events


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sources", required=True)
    ap.add_argument("--shard", type=int, required=True, help="1-based")
    ap.add_argument("--num-shards", type=int, required=True)
    ap.add_argument("--per-source", type=int, default=3)
    ap.add_argument("--sigmas", default="0.04,0.07,0.10", help="Per-joint sigma choices (rad) for the arm offset.")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--phases", default="approach,descend",
                    help="Phases the perturbations start in: approach,descend (reach / pre-grasp) or "
                         "transport,insert (carry / insert descent, cube in hand; recovered before release).")
    ap.add_argument("--urdf", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    srcs = [ln.strip() for ln in Path(a.sources).read_text(encoding="utf-8").splitlines() if ln.strip()]
    mine = [s for i, s in enumerate(srcs) if i % a.num_shards == a.shard - 1]
    lim = limits(a.urdf)
    sigmas = [float(x) for x in a.sigmas.split(",")]
    phases = tuple(x for x in a.phases.split(",") if x)
    entries, recs = [], []
    for si, src in enumerate(mine):
        name = os.path.basename(os.path.normpath(src))
        d = dict(np.load(os.path.join(src, "gr1t2.npz"), allow_pickle=False))
        for p in range(a.per_source):
            rng = np.random.default_rng([a.seed, zlib.crc32(name.encode()), p])
            r = perturb(d, rng, sigmas, lim, phases=phases)
            if r is None:
                recs.append(dict(source=name, p=p, ok=False))
                continue
            rep, events = r
            entry = f"{name}__p{p:02d}__dart"
            od = os.path.join(a.out, "plans", entry)
            os.makedirs(od, exist_ok=True)
            out = dict(d)
            out.update(rep)
            meta = json.loads(str(d["meta"])) if "meta" in d else {}
            meta["dart"] = dict(source_entry=name, perturbation=p, events=events, phases=list(phases),
                                label="expert recovery (DART)")
            out["meta"] = np.array(json.dumps(meta))
            np.savez_compressed(os.path.join(od, "gr1t2.npz"), **out)
            entries.append(od)
            recs.append(dict(source=name, p=p, ok=True, entry=entry, events=events))
    os.makedirs(a.out, exist_ok=True)
    Path(os.path.join(a.out, f"batch_{a.shard:02d}.txt")).write_text(
        "".join(e + "\n" for e in entries),
        encoding="utf-8",
    )
    Path(os.path.join(a.out, f"perturb_{a.shard:02d}.json")).write_text(json.dumps(recs, indent=1), encoding="utf-8")
    print(f"[dart] shard {a.shard}/{a.num_shards}: {len(mine)} sources -> {len(entries)} perturbed plans")
    return 0


if __name__ == "__main__":
    sys.exit(main())
