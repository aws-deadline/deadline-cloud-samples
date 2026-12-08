#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""annotate_quest step 1: import one recorded Quest session (format in annotate_quest_common.py).

    annotate_quest_import.py --clips-dir D --index N --output-dir OUT [--fps 30] [--max-gap-s 0.1]

Resamples the headset's head pose and hand joints onto the episode's frame clock (the video's frames when
the session has a video, else a uniform --fps grid), expresses them in the task (world) frame, and writes
the same intermediate files the video annotator's hand and camera steps write, so the phase rules run
unchanged:

OUT/annotations/hands/<clip>/{right,left}_results.npz   the video annotator's per-side layout: frame_names,
                                                         joints (m,25,3) camera frame, cam_t (zeros),
                                                         hand_poses (m,25,3,3) [:,0] = wrist rotation,
                                                         pred_kp2d_crop_presence (m,25) = confidence
OUT/annotations/hands/<clip>/{quality_control.json, annotator.json}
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

import numpy as np  # noqa: E402

UP_XR = np.array([0.0, 1.0, 0.0])
TOUCH_RADIUS_M = 0.008


# ------------------------------------------------------------- resampling --


def _slerp(q0, q1, w):
    """Row-wise slerp of unit quaternions [x, y, z, w] (n,4) by w (n,)."""
    q0 = q0 / np.linalg.norm(q0, axis=1, keepdims=True)
    q1 = q1 / np.linalg.norm(q1, axis=1, keepdims=True)
    d = np.einsum("ij,ij->i", q0, q1)
    q1 = np.where(d[:, None] < 0, -q1, q1)
    d = np.abs(d).clip(-1, 1)
    th = np.arccos(d)
    s = np.sin(th)
    small = s < 1e-6
    a = np.where(small, 1 - w, np.sin((1 - w) * th) / np.where(small, 1, s))
    b = np.where(small, w, np.sin(w * th) / np.where(small, 1, s))
    q = a[:, None] * q0 + b[:, None] * q1
    return q / np.linalg.norm(q, axis=1, keepdims=True)


def bracket(ts, valid, t, max_gap):
    """For target times t: (left, right, w, ok) indices into ts of the valid samples around each t."""
    vi = np.flatnonzero(valid)
    if len(vi) == 0:
        z = np.zeros(len(t), int)
        return z, z, np.zeros(len(t)), np.zeros(len(t), bool)
    vt = ts[vi]
    k = np.searchsorted(vt, t, side="right")
    left = np.clip(k - 1, 0, len(vt) - 1)
    right = np.clip(k, 0, len(vt) - 1)
    span = vt[right] - vt[left]
    w = np.where(span > 0, (t - vt[left]) / np.where(span > 0, span, 1), 0.0).clip(0, 1)
    ok = (t >= vt[0] - 1e-9) & (t <= vt[-1] + 1e-9) & (span <= max_gap + 1e-9)
    return vi[left], vi[right], w, ok


def resample_poses(ts, poses, valid, t, max_gap):
    """poses (m,7) xyz + quat xyzw sampled at ts -> (n,7) at t; rows outside the valid support are NaN."""
    lo, hi, w, ok = bracket(ts, valid, t, max_gap)
    out = np.full((len(t), 7), np.nan)
    if ok.any():
        a, b, ww = poses[lo[ok]], poses[hi[ok]], w[ok]
        out[ok, :3] = (1 - ww)[:, None] * a[:, :3] + ww[:, None] * b[:, :3]
        out[ok, 3:] = _slerp(a[:, 3:], b[:, 3:], ww)
    return out, ok


def resample_points(ts, pts, valid, t, max_gap):
    """pts (m,J,3) -> (n,J,3) by linear interpolation; NaN outside the valid support."""
    lo, hi, w, ok = bracket(ts, valid, t, max_gap)
    out = np.full((len(t),) + pts.shape[1:], np.nan)
    if ok.any():
        ww = w[ok][:, None, None]
        out[ok] = (1 - ww) * pts[lo[ok]] + ww * pts[hi[ok]]
    return out, ok


# ------------------------------------------------------------- the world --


def world_from_header(header, events, head0):
    """(T_world_xr (4,4), info dict, flags)."""
    flags = []
    world = header.get("world") or {}
    pts = dict((world.get("points") or {}))
    for ev in events:
        name = str(ev.get("name", ""))
        if name.startswith("calib_") and ev.get("p") is not None:
            pts[name[len("calib_"):]] = ev["p"]
    if "T_xr_world" in world:
        T_xr_world = np.array(world["T_xr_world"], float).reshape(4, 4)
        R = T_xr_world[:3, :3]
        if abs(np.linalg.det(R) - 1) > 1e-3:
            raise common.InputError("world.T_xr_world is not a rigid transform (det %.4f)" % np.linalg.det(R))
        info = {"method": "T_xr_world", "source": world.get("source", "header")}
    elif "origin" in pts and "x" in pts:
        o, px = np.array(pts["origin"], float), np.array(pts["x"], float)
        r = float(world.get("touch_radius_m", TOUCH_RADIUS_M))
        x = px - o
        x = x - (x @ UP_XR) * UP_XR          # level: +Z is gravity up (Quest spaces are gravity aligned)
        if np.linalg.norm(x) < 0.03:
            raise common.InputError("calibration points origin and x are %.0f mm apart horizontally; need >= 30 mm"
                                    % (1000 * np.linalg.norm(x)))
        x /= np.linalg.norm(x)
        y = np.cross(UP_XR, x)              # up x right = away from the person (-Z_xr when x = +X_xr)
        R = np.stack([x, y, UP_XR], 1)
        T_xr_world = np.eye(4)
        T_xr_world[:3, :3] = R
        T_xr_world[:3, 3] = o - r * UP_XR
        raw_x = (px - o) / np.linalg.norm(px - o)
        info = {"method": "touch_points", "touch_radius_m": r,
                "x_tilt_deg": round(float(np.degrees(np.arcsin(abs(raw_x @ UP_XR)))), 2)}
        if "y" in pts:
            py = np.array(pts["y"], float) - o
            py = py - (py @ UP_XR) * UP_XR
            ang = float(np.degrees(np.arccos(np.clip(py @ y / max(np.linalg.norm(py), 1e-9), -1, 1))))
            info["y_point_angle_deg"] = round(ang, 1)
            if ang > 30:
                flags.append("calibration_y_point_disagrees")
            dz = (np.array(pts["y"], float) - o) @ UP_XR
            info["table_dz_mm"] = round(1000 * float(dz), 1)
        if info["x_tilt_deg"] > 5:
            flags.append("calibration_table_tilt>5deg")
    else:
        T_world_xr = np.eye(4)
        T_world_xr[:3, :3] = common.R_WORLD_XR
        origin = np.array([head0[0], 0.0, head0[2]]) if head0 is not None else np.zeros(3)
        T_world_xr[:3, 3] = -np.array(common.R_WORLD_XR) @ origin
        flags.append("world_frame_unanchored")
        return T_world_xr, {"method": "unanchored", "note": "XR space turned Z-up, origin on the floor under the "
                                                            "start head pose"}, flags
    return np.linalg.inv(T_xr_world), info, flags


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
        header, frames, events = common.read_session(os.path.join(sdir, common.SESSION_FILE))
        video = common.video_for(a.clips_dir, clip)
    except common.InputError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 2
    js = header["joint_set"]
    to25 = common.TO_25[js]
    m = len(frames)
    ts = np.array([f["t"] for f in frames], float)
    head = np.array([f["head"] if f.get("head") is not None else [np.nan] * 7 for f in frames], float)
    head_ok = np.isfinite(head).all(1)
    hands, conf = {}, {}
    for side in ("right", "left"):
        arr = np.full((m, 25, 7), np.nan)
        c = np.zeros(m)
        for i, f in enumerate(frames):
            j = (f.get("hands") or {}).get(side)
            if j is not None:
                arr[i] = np.asarray(j, float)[to25]
                c[i] = float((f.get("conf") or {}).get(side, 1.0))
        hands[side], conf[side] = arr, c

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

    head_n, head_v = resample_poses(ts, head, head_ok, t, a.max_gap_s)
    T_xr_head = common.pose_to_T(head_n)
    h0 = head[head_ok][0, :3] if head_ok.any() else None
    try:
        T_world_xr, world_info, wflags = world_from_header(header, events, h0)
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
    T_cam_xr = np.full((n, 4, 4), np.nan)
    T_cam_xr[head_v] = np.linalg.inv(T_world_cam[head_v]) @ T_world_xr

    hand_root = os.path.join(a.output_dir, "annotations", "hands", clip)
    cam_root = os.path.join(a.output_dir, "annotations", "camera", clip)
    tl_root = os.path.join(a.output_dir, "annotations", "quest", clip)
    for d in (hand_root, cam_root, tl_root):
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d)

    hand_stats = {}
    for side in ("right", "left"):
        arr = hands[side]
        ok_s = np.isfinite(arr).all((1, 2))
        pts, ok_p = resample_points(ts, arr[:, :, :3], ok_s, t, a.max_gap_s)
        wq, ok_w = resample_poses(ts, arr[:, 0], ok_s, t, a.max_gap_s)
        cf, _ = resample_points(ts, conf[side][:, None, None], ok_s, t, a.max_gap_s)
        ok = ok_p & ok_w & head_v
        idx = np.flatnonzero(ok)
        Rc = T_cam_xr[idx, :3, :3]
        j_cam = np.einsum("nij,nkj->nki", Rc, pts[idx]) + T_cam_xr[idx, None, :3, 3]
        R_wrist = np.einsum("nij,njk->nik", Rc, common.pose_to_T(wq[idx])[:, :3, :3])
        np.savez_compressed(
            os.path.join(hand_root, "%s_results.npz" % side),
            frame_names=np.array(["%06d" % i for i in idx]), joints=j_cam.astype(np.float32),
            cam_t=np.zeros((len(idx), 3), np.float32),
            hand_poses=np.repeat(R_wrist[:, None], 25, 1).astype(np.float32),
            pred_kp2d_crop_presence=np.repeat(cf[idx, 0, 0][:, None], 25, 1).astype(np.float32))
        hand_stats[side] = {"tracked_fraction": round(float(ok.mean()), 4), "samples": int(ok_s.sum())}
    Path(os.path.join(hand_root, "quality_control.json")).write_text(
        json.dumps({"frames": {"right": {}, "left": {}}, "note": "no per-frame QC from the headset"}),
        encoding="utf-8",
    )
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
