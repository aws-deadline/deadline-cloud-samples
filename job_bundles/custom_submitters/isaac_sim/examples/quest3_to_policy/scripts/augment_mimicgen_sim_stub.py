#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""Dry-run stand-in for the Isaac Lab replays (PAI_SIM_STUB=1 only; never on a farm).

Writes the files augment_mimicgen_replay.py / augment_mimicgen_batch_replay.py write, from the plan alone, so the
rest of the workload (selection, augmentation bookkeeping, dataset assembly, plans/ export) runs on a laptop:
verify.json (engine "stub"), replay_log.npz (measured = commanded joints), ego_256.mp4 (flat frames, needs PyAV).
An entry "fails" when crc32(name) % 4 == 0, so the seated-only filters have something to drop.

  augment_mimicgen_sim_stub.py single --clip-dir D --output-dir O [--video-size 640 --small-size 256 ...]
  augment_mimicgen_sim_stub.py batch  --batch-file F --output-dir O [--video-size 256 --render-size 640 ...]
"""

import argparse
import json
import os
import sys
import zlib

import numpy as np


def write_video(path, n, size, hz, shade):
    try:
        import av
    except ImportError:
        return False
    with av.open(path, "w") as c:
        st = c.add_stream("libx264", rate=int(round(hz)))
        st.width = st.height = size
        st.pix_fmt = "yuv420p"
        for k in range(n):
            img = np.full((size, size, 3), (shade + k) % 255, np.uint8)
            for pkt in st.encode(av.VideoFrame.from_ndarray(img, format="rgb24")):
                c.mux(pkt)
        for pkt in st.encode():
            c.mux(pkt)
    return True


def replay(entry_dir, out_dir, name, settle_s, sizes, video):
    with np.load(os.path.join(entry_dir, "gr1t2.npz"), allow_pickle=False) as z:
        d = {k: z[k] for k in z.files}
    hz = float(d["control_hz"])
    Q = d["q"].astype(np.float32)
    n_settle = int(round(settle_s * hz))
    steps = len(Q) + n_settle
    qi = [min(k, len(Q) - 1) for k in range(steps)]
    T_wr = d["T_world_robot"]
    log = dict(t=np.arange(steps) / hz, phase=np.concatenate([d["phase"], np.full(n_settle, d["phase"][-1])]),
               expect_held=np.concatenate([d["expect_held"], np.zeros(n_settle, bool)]),
               q_target=Q[qi], q_actual=Q[qi], T_base=np.repeat(d["T_world_base"][None], steps, 0),
               T_cube=np.repeat((d["T_world_base"] @ d["cube_start_base"])[None], steps, 0),
               T_rhand=np.array([T_wr @ d["eef_achieved_right"][i] for i in qi]))
    if "q_label" in d:
        log["q_label"] = d["q_label"].astype(np.float32)[qi]
    out = os.path.join(out_dir, name)
    os.makedirs(out, exist_ok=True)
    np.savez_compressed(os.path.join(out, "replay_log.npz"), **log)
    ok = zlib.crc32(name.encode()) % 4 != 0
    videos = []
    if video:
        for s in sorted(set(sizes[-1:])):
            if write_video(os.path.join(out, f"ego_{s}.mp4"), steps, s, hz, zlib.crc32(name.encode()) % 200):
                videos.append(f"ego_{s}.mp4")
    meta = json.loads(str(d["meta"])) if "meta" in d else {}
    tol = dict(pos_mm=float(os.environ.get("PAI_SEAT_POS_TOL_MM") or 2.0),
               rot_deg=float(os.environ.get("PAI_SEAT_ROT_TOL_DEG") or 3.0))
    res = dict(clip=name, engine="stub (PAI_SIM_STUB=1: no simulator)", seated=ok, seated_stays=ok,
               seat_final=dict(pos_mm=0.5 if ok else 9.0, rot_deg=0.5 if ok else 20.0, tolerance=tol),
               grasp_held_fraction=1.0, max_penetration_mm=0.0, control_hz=hz, settle_s=settle_s,
               trajectory_steps=len(Q), video_status="ok" if videos else "disabled", videos=videos,
               camera=dict(prim="EgoCam", sizes=list(sizes)),
               scene=dict(antialiasing=os.environ.get("PAI_STUB_AA", "FXAA"), mimic="hard (stub)",
                          base_friction="0.3/0.3 combine min (cube-base contact)"),
               plan_meta=meta, augment=meta.get("augment"), versions={"stub": True})
    with open(os.path.join(out, "verify.json"), "w") as f:
        json.dump(res, f, indent=1)
    print(f"[stub] {name}: seated={ok} ({steps} steps)", flush=True)
    return ok


def main():
    mode = sys.argv[1]
    ap = argparse.ArgumentParser()
    ap.add_argument("--clip-dir")
    ap.add_argument("--batch-file")
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--settle-s", type=float, default=1.5)
    ap.add_argument("--video", default="true")
    ap.add_argument("--video-size", type=int, default=640)
    ap.add_argument("--small-size", type=int, default=256)
    ap.add_argument("--render-size", type=int, default=640)
    a, _rest = ap.parse_known_args(sys.argv[2:])
    video = a.video == "true"
    if mode == "single":
        replay(a.clip_dir, a.output_dir, os.path.basename(os.path.normpath(a.clip_dir)), a.settle_s,
               [a.video_size, a.small_size], video)
        return 0
    with open(a.batch_file) as f:
        entries = [ln.strip() for ln in f if ln.strip()]
    results, seated = [], set()
    for e in entries:
        name = os.path.basename(os.path.normpath(e))
        sample = name.rsplit("__", 1)[0]
        if sample in seated:
            results.append(dict(entry=name, skipped="an earlier profile of this sample seated"))
            continue
        ok = replay(e, a.output_dir, name, a.settle_s, [a.render_size or a.video_size, a.video_size], video)
        if ok:
            seated.add(sample)
        results.append(dict(entry=name, sample=sample, seated=ok))
    os.makedirs(a.output_dir, exist_ok=True)
    with open(os.path.join(a.output_dir, "batch_summary.json"), "w") as f:
        json.dump(dict(entries=results, seated_samples=sorted(seated), episodes=len(results)), f, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
