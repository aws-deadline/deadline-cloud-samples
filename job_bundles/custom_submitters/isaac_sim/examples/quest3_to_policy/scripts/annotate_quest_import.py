#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""annotate_quest step 1: import one recorded Quest session (format in quest_capture.py).

    annotate_quest_import.py --clips-dir D --index N --output-dir OUT [--fps 30] [--max-gap-s 0.1]

Resamples the headset's head pose and hand joints onto the episode's frame clock (the video's frames when
the session has a video, else a uniform --fps grid), expresses them in the task (world) frame, and writes
the hand, camera and timeline files the phase rules read (n = frame count):

OUT/annotations/hands/<clip>/{right,left}.npz            joints_world (n,25,3), wrist_R_world (n,3,3),
                                                         confidence (n,), present (n,); NaN / 0 / False
                                                         where untracked (or the head is)
OUT/annotations/hands/<clip>/annotator.json
OUT/annotations/camera/<clip>/{camera.npz, camera.json}  T_world_camera (n,4,4), valid (n,), measured (n,)
OUT/annotations/quest/<clip>/{timeline.npz, timeline.json}
                                                         t (n,), T_world_head (n,4,4), head_valid (n,),
                                                         T_world_xr; frame count, clock, video, world frame
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import annotate_quest_common as common  # noqa: E402
import quest_capture as qc  # noqa: E402

import numpy as np  # noqa: E402


def world_frame(header, events, head0):
    """quest_capture.world_frame, plus a check of the optional +Y calibration point: a point on the wrong
    side means a mirrored task frame, which the pick-and-place rules cannot detect."""
    T_world_xr, info, flags = qc.world_frame(header, events, head0)
    pts = dict((header.get("world") or {}).get("points") or {})
    pts.update({str(e["name"])[len("calib_"):]: e["p"] for e in events
                if str(e.get("name", "")).startswith("calib_") and e.get("p") is not None})
    if info["method"] == "touch_points" and "y" in pts:
        py = T_world_xr[:3, :3] @ np.asarray(pts["y"], float) + T_world_xr[:3, 3]
        ang = float(np.degrees(np.arctan2(abs(py[0]), py[1])))  # from +Y, in the table plane
        info["y_point_angle_deg"] = round(ang, 1)
        if ang > 30:
            flags.append("calibration_y_point_disagrees")
    return T_world_xr, info, flags


# ------------------------------------------------------------------- main --


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--clips-dir", required=True, help="SessionsDir")
    ap.add_argument("--index", type=int)
    ap.add_argument("--clip")
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--fps", type=float, default=30.0, help="frame rate of sessions without video")
    ap.add_argument("--max-gap-s", type=float, default=0.1, help="bridge tracking gaps up to this long")
    a = ap.parse_args(argv)
    try:
        clip = a.clip or common.clip_for_index(a.clips_dir, a.index)[0]
        sdir = common.session_dir(a.clips_dir, clip)
        header, frames, events = qc.read_session(os.path.join(sdir, qc.SESSION_FILE))
        video = common.video_for(a.clips_dir, clip)
    except common.InputError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 2
    js = header["joint_set"]
    raw = qc.arrays(header, frames)
    ts, head, head_ok = raw["t"], raw["head"], raw["head_ok"]
    m = len(ts)

    # Frame clock.
    flags = []
    if video:
        try:
            vi = common.video_info(video)
        except common.InputError as exc:
            print("ERROR: %s" % exc, file=sys.stderr)
            return 2
        n = vi["frames"]
        t, t_src = common.video_times(sdir, n, vi["fps"], float(header.get("video_t0", ts[0])))
        fps = vi["fps"] or (1 / float(np.median(np.diff(t))) if n > 1 else a.fps)
        outside = float(np.mean((t < ts[0]) | (t > ts[-1])))
        if outside > 0.05:
            flags.append("video_outside_pose_stream_%.0f%%" % (100 * outside))
    else:
        vi = None
        n = int(np.floor((ts[-1] - ts[0]) * a.fps)) + 1
        t = ts[0] + np.arange(n) / a.fps
        t_src, fps = "resampled_%gfps" % a.fps, a.fps

    head_n, head_v = qc.resample(ts, head, head_ok, t, a.max_gap_s)
    T_xr_head = common.pose_to_T(head_n)
    h0 = head[head_ok][0, :3] if head_ok.any() else None
    try:
        T_world_xr, world_info, wflags = world_frame(header, events, h0)
    except common.InputError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 2
    flags += wflags
    cam = header.get("camera") or {}
    if "T_head_camera" in cam:
        if str(cam.get("convention", "opencv")).lower() != "opencv":
            print("ERROR: camera.convention must be opencv", file=sys.stderr)
            return 2
        T_head_cam = np.array(cam["T_head_camera"], float).reshape(4, 4)
        cam_src = "header T_head_camera"
    else:
        T_head_cam = np.array(common.T_HEAD_CVCAM)
        cam_src = "head (view) pose, OpenCV axes"
        if video:
            flags.append("video_extrinsics_missing")
    T_world_head = np.einsum("ij,njk->nik", T_world_xr, T_xr_head)
    T_world_cam = np.einsum("nij,jk->nik", T_world_head, T_head_cam)
    T_world_cam[~head_v] = np.nan

    hand_root = os.path.join(a.output_dir, "annotations", "hands", clip)
    cam_root = os.path.join(a.output_dir, "annotations", "camera", clip)
    tl_root = os.path.join(a.output_dir, "annotations", "quest", clip)
    for d in (hand_root, cam_root, tl_root):
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d)

    hand_stats = {}
    for side in qc.SIDES:
        ok_s = raw[side + "_ok"]
        poses, ok = qc.resample(ts, qc.transform_poses(T_world_xr, raw[side]), ok_s, t, a.max_gap_s)
        ok &= head_v  # the phase rules work in the camera frame
        conf = np.interp(t, ts[ok_s], raw[side + "_conf"][ok_s]) if ok_s.any() else np.zeros(n)
        np.savez_compressed(
            os.path.join(hand_root, "%s.npz" % side),
            joints_world=np.where(ok[:, None, None], poses[..., :3], np.nan).astype(np.float32),
            wrist_R_world=np.where(ok[:, None, None], common.pose_to_T(poses[:, 0])[:, :3, :3], np.nan).astype(np.float32),
            confidence=np.where(ok, conf, 0.0).astype(np.float32), present=ok)
        hand_stats[side] = {"tracked_fraction": round(float(ok.mean()), 4), "samples": int(ok_s.sum())}
    with open(os.path.join(hand_root, "annotator.json"), "w", encoding="utf-8") as fh:
        json.dump({"source": header.get("source"), "device": header.get("device"), "joint_set": js,
                   "reference_space": header.get("reference_space"), "recorder": header.get("recorder")}, fh, indent=1)

    np.savez_compressed(os.path.join(cam_root, "camera.npz"), T_world_camera=T_world_cam, valid=head_v,
                        measured=head_v)
    with open(os.path.join(cam_root, "camera.json"), "w", encoding="utf-8") as fh:
        json.dump({"method": "quest head tracking", "source": cam_src, "sheet": None, "median_reproj_px": None,
                   "valid_fraction": round(float(head_v.mean()), 4), "world_frame": world_info}, fh, indent=1)

    np.savez_compressed(os.path.join(tl_root, "timeline.npz"), t=t, T_world_head=T_world_head, head_valid=head_v,
                        T_world_xr=T_world_xr, T_head_camera=T_head_cam)
    rate = (m - 1) / float(ts[-1] - ts[0]) if ts[-1] > ts[0] else 0.0
    timeline = {
        "clip": clip, "frames": int(n), "fps": float(fps), "time_source": t_src, "t0": float(t[0]),
        "video": os.path.basename(video) if video else None,
        "video_info": vi or {"frames": int(n), "fps": float(fps), "width": 0, "height": 0, "codec": None},
        "source": header.get("source"), "device": header.get("device"), "joint_set": js,
        "reference_space": header.get("reference_space"), "task": header.get("task"), "hand": header.get("hand"),
        "pose_samples": m, "pose_rate_hz": round(rate, 2), "world_frame": world_info, "camera": cam_src,
        "hands": hand_stats, "head_valid_fraction": round(float(head_v.mean()), 4), "flags": flags,
    }
    Path(os.path.join(tl_root, "timeline.json")).write_text(json.dumps(timeline, indent=1), encoding="utf-8")
    print("[import] %s: %d samples @ %.1f Hz -> %d frames (%s); world %s; right %.0f%% left %.0f%% tracked; %s" % (
        clip, m, rate, n, t_src, world_info["method"], 100 * hand_stats["right"]["tracked_fraction"],
        100 * hand_stats["left"]["tracked_fraction"], flags or "no flags"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
