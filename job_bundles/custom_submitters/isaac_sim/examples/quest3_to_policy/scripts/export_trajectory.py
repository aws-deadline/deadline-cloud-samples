# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Write one verified replay as a trajectory the Deadline Cloud for Isaac Sim app can play.

Input: replay/<clip>/replay_log.npz (Isaac Lab replay: q_actual, T_cube, T_base per sim step) and
retarget/<clip>/gr1t2.npz (joint_names, T_world_robot, T_world_base). Output: <clip>.trajectory.npz with
joint_positions (T, J), joint_names (J,), hz, object_T_reference and robot_T_reference (T, 4, 4) in the
trophy base frame (the frame the evaluator's rollouts and the Quest calibration use), success and label.
"""
import argparse
import json
import os

import numpy as np


def inv_T(T):
    R, t = T[..., :3, :3], T[..., :3, 3:]
    out = np.zeros_like(T)
    out[..., :3, :3] = np.swapaxes(R, -1, -2)
    out[..., :3, 3:] = -np.swapaxes(R, -1, -2) @ t
    out[..., 3, 3] = 1.0
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--replay-dir", required=True, help="replay/<clip> folder (replay_log.npz, verify.json)")
    ap.add_argument("--retarget", required=True, help="retarget/<clip>/gr1t2.npz")
    ap.add_argument("--out", required=True, help="output .trajectory.npz path")
    a = ap.parse_args()
    log = np.load(os.path.join(a.replay_dir, "replay_log.npz"), allow_pickle=False)
    rt = np.load(a.retarget, allow_pickle=False)
    q = np.asarray(log["q_actual"], np.float32)
    names = np.asarray(rt["joint_names"]).astype(str)
    if q.shape[1] != names.shape[0]:
        raise SystemExit(f"ERROR: replay has {q.shape[1]} joints, retarget names {names.shape[0]}")
    t = np.asarray(log["t"], float)
    dt = float(np.median(np.diff(t))) if t.size > 1 else 0.0
    if dt <= 0:
        raise SystemExit("ERROR: replay_log t is not increasing")
    T_bw = inv_T(np.asarray(log["T_base"], float))
    obj = (T_bw @ np.asarray(log["T_cube"], float)).astype(np.float32)
    robot_base = (inv_T(np.asarray(rt["T_world_base"], float)) @ np.asarray(rt["T_world_robot"], float))
    robot = np.repeat(robot_base[None].astype(np.float32), q.shape[0], 0)
    seated = False
    vp = os.path.join(a.replay_dir, "verify.json")
    if os.path.exists(vp):
        with open(vp) as f:
            v = json.load(f)
        seated = bool(v.get("seated")) and bool(v.get("seated_stays", True))
    label = os.path.basename(os.path.normpath(a.replay_dir))
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    np.savez(a.out, joint_positions=q, joint_names=names, hz=np.float32(1.0 / dt),
             object_T_reference=obj, robot_T_reference=robot, success=np.bool_(seated), label=np.str_(label))
    print(f"wrote {a.out}: {q.shape[0]} frames at {1.0 / dt:.1f} Hz, {names.shape[0]} joints, seated={seated}")


if __name__ == "__main__":
    main()
