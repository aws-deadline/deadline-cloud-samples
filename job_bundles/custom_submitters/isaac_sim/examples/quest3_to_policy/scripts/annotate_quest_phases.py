#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""annotate_quest step 2: rule-based phase labels and per-episode QC for one session.

Adapted from a video hand-pose annotator. Changes, all marked
"annotate_quest:": the frame clock comes from the importer's timeline (a session may have no video);
--depth-correction defaults to off (headset joints are metric, so the video ray rescale is a
diagnostic only); intrinsics are optional (overlays fall back to a virtual camera on a blank frame, object
yaw needs the video); the scene, hand and task may also come from the session header.

    annotate_quest_phases.py --clips-dir D --index N --output-dir OUT [--intrinsics F] [--scene F]
        [--annotators LIST] [--hand right] [--grasp-closure-mm 6] [--release-opening-mm 6]
        [--max-out-of-view 0.3] [--min-tracking-confidence 0.5] [--min-camera-coverage 0.7]
        [--min-quality 0.4] [--depth-correction off|anchors]

Reads step 1 (annotate_quest_import.py): OUT/annotations/{hands,camera,quest}/<clip>/.

Rule sets (chosen per clip, recorded as ``rules``):

``pick_place``
    A scene file (``scene.json``) gives the object and target, and the clip has a camera pose. The
    trophy pipeline's build_demos.py rules, with the geometry taken from the scene file: grasp = the
    lowest pinch point between thumb-index closure onset (10 %) and 80 % closure on the first pinch
    pass at the object; release = onset of the last opening before the hand leaves the target; depth
    corrected along camera rays at both anchors (monocular video depth runs short); object start yaw
    from the image (cubes); seat symmetry resolved from the in-hand rotation. Writes a demo.npz in
    the trophy demo.npz format the retarget step reads.
``aperture``
    No scene or no camera pose: grasp = 80 % of the first thumb-index closure deeper than
    --grasp-closure-mm, release = onset of the next opening wider than --release-opening-mm.
    Camera-frame only, no depth correction. No demo.npz (unusable.json says why).

Per frame: phase 0 approach / 1 hold / 2 retreat. Per episode: quality score = tracking confidence x
(1 - out-of-view fraction) x camera-pose coverage, over the active window, plus reject reasons.
Rejected clips are marked (annotation.json "rejected", demo/unusable.json), never dropped.

Writes OUT/annotations/clips/<clip>/{annotation.json, annotation.npz, overlay.jpg} and
OUT/annotations/clips/<clip>/demo/{demo.npz | unusable.json, build_summary.json}.
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import re
import shutil
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import annotate_quest_common as common  # noqa: E402

import numpy as np  # noqa: E402

PHASES = ["approach", "hold", "retreat"]
RULES_VERSION = "1"

# pick_place defaults (trophy build_demos.py); a scene file may override the first three.
NEAR_RAY_M = 0.030        # pinch ray must pass within this of the object / target centre
NEAR_3D_M = 0.100         # and the raw 3D pinch within this (gates out far passes along the same ray)
REST_M = 0.03             # wrist within this of its start/end rest position = not active
FINGER_HALF_M = 0.008     # fingertip joint height above the table when the hand lies flat
INVALID_FRAC_MAX = 0.30


# ------------------------------------------------------------------ helpers --


def cube_group():
    """The 24 proper rotations of a cube (signed permutation matrices, det +1)."""
    out = []
    for perm in itertools.permutations(range(3)):
        for signs in itertools.product((1, -1), repeat=3):
            M = np.zeros((3, 3))
            for r, (c, s) in enumerate(zip(perm, signs)):
                M[r, c] = s
            if np.linalg.det(M) > 0:
                out.append(M)
    return np.array(out)


def smooth(x, k=5):
    pad = np.pad(x, [(k // 2, k // 2)] + [(0, 0)] * (x.ndim - 1), mode="edge")
    return np.apply_along_axis(lambda v: np.convolve(v, np.ones(k) / k, mode="valid"), 0, pad)


def fill_nan(x):
    """Linear interpolation over NaNs (edges held); all-NaN stays NaN."""
    x = np.asarray(x, float).copy()
    good = np.isfinite(x)
    if good.sum() == 0:
        return x
    idx = np.arange(len(x))
    x[~good] = np.interp(idx[~good], idx[good], x[good])
    return x


def fill_nan_rows(a):
    """fill_nan over the first axis of (n, ...) arrays."""
    flat = a.reshape(len(a), -1)
    return np.stack([fill_nan(flat[:, k]) for k in range(flat.shape[1])], 1).reshape(a.shape)


def ray_miss(p_cam, c_cam):
    d = p_cam / np.linalg.norm(p_cam, axis=-1, keepdims=True)
    return np.linalg.norm(c_cam - np.einsum("ij,ij->i", d, c_cam)[:, None] * d, axis=-1)


def segments(mask, gap=3, min_len=4):
    idx = np.flatnonzero(mask)
    if not len(idx):
        return []
    cuts = np.flatnonzero(np.diff(idx) > gap + 1)
    segs = np.split(idx, cuts + 1)
    return [(int(s[0]), int(s[-1])) for s in segs if s[-1] - s[0] + 1 >= min_len]


def wrist_frame(kp21):
    """Anatomical wrist frame (n,3,3) from MANO-21 keypoints, same definition for both hands:
    x = wrist -> middle knuckle (kp 9), y = little knuckle (17) -> index knuckle (5) orthogonalized,
    z = x cross y."""
    x = kp21[:, 9] - kp21[:, 0]
    x = x / np.linalg.norm(x, axis=1, keepdims=True)
    y = kp21[:, 5] - kp21[:, 17]
    y = y - np.einsum("ij,ij->i", y, x)[:, None] * x
    y = y / np.linalg.norm(y, axis=1, keepdims=True)
    return np.stack([x, y, np.cross(x, y)], -1)


def fill_bad_frames(R):
    """Replace non-finite (n,3,3) rotations with the nearest finite frame (a degenerate keypoint frame, see
    root_consistency). All-bad input is returned unchanged."""
    ok = np.isfinite(R).all((1, 2))
    if ok.all() or not ok.any():
        return R
    idx = np.flatnonzero(ok)
    near = idx[np.clip(np.searchsorted(idx, np.arange(len(R))), 0, len(idx) - 1)]
    prev = idx[np.clip(np.searchsorted(idx, np.arange(len(R))) - 1, 0, len(idx) - 1)]
    pick = np.where(np.abs(near - np.arange(len(R))) <= np.abs(prev - np.arange(len(R))), near, prev)
    out = R.copy()
    out[~ok] = R[pick[~ok]]
    return out


def root_consistency(kp21_cam, R0, valid):
    from scipy.spatial.transform import Rotation as Rot

    good = valid & np.isfinite(R0).all((1, 2)) & np.isfinite(kp21_cam).all((1, 2))
    # A frame whose knuckle and wrist keypoints coincide (a tracking glitch) has no wrist direction: wrist_frame
    # divides by a zero length there and returns NaN, which made the rotation fit raise "SVD did not converge".
    W = np.full((len(R0), 3, 3), np.nan)
    with np.errstate(invalid="ignore", divide="ignore"):
        W[good] = wrist_frame(kp21_cam[good])
    good &= np.isfinite(W).all((1, 2))
    if good.sum() < 2:
        return np.full(len(R0), np.nan)
    off = Rot.from_matrix(np.einsum("nji,njk->nik", W[good], R0[good]))
    C = off.mean()
    out = np.full(len(R0), np.nan)
    out[good] = (C.inv() * off).magnitude() * 180 / np.pi
    return out


def find_grasp(ap, near, z, closure_min):
    """trophy build_demos.find_grasp: first near-object pass with a thumb-index closure."""
    why = {"reason": "pinch never passes the object"}
    for a, b in segments(near):
        lo, hi = max(0, a - 5), min(len(ap), b + 9)
        k = lo + int(np.argmax(ap[lo:b + 1]))
        peak = float(ap[k])
        low = float(ap[k:hi + 15].min())
        if peak - low < closure_min:
            why = {"reason": "no thumb-index closure at the object", "peak": peak, "low": low}
            continue
        closed = np.flatnonzero(ap[k:hi] <= peak - 0.8 * (peak - low))
        if not len(closed):
            why = {"reason": "closure completes after leaving the object"}
            continue
        g80 = k + int(closed[0])
        onset = k + int(np.flatnonzero(ap[k:g80 + 1] <= peak - 0.1 * (peak - low))[0])
        g = onset + int(np.argmin(z[onset:g80 + 1]))
        return g, {"onset": int(onset), "closed80": int(g80), "peakAperture": peak, "heldAperture": low,
                   "nearSegment": [a, b]}
    return None, why


def find_release(ap, near, g, fps, opening_min):
    """trophy build_demos.find_release: onset of the last opening before the hand departs the target."""
    segs = [s for s in segments(near, gap=4, min_len=5) if s[1] > g + fps // 2]
    if not segs:
        return None, {"reason": "pinch never dwells at the target after the grasp"}
    a, b = max(segs, key=lambda s: s[1] - s[0])
    a = max(a, g + fps // 2)
    D = min(len(ap) - 1, b + 1)
    lo, hi = max(a, D - 20), min(len(ap), D + 6)
    k = lo + int(np.argmax(ap[lo:hi]))
    i = k
    while i > a + 2 and (ap[i] - ap[i - 3]) / 3 > 0.0003:
        i -= 1
    i = max(a, i - 2 + int(np.argmin(ap[i - 2:i + 1]))) if i - 2 >= a else i
    rise = float(ap[k] - ap[i])
    held = float(np.median(ap[a:i + 1])) if i > a else float(ap[i])
    out = {"dwell": [int(a), int(b)], "departure": int(D), "openPeak": int(k), "riseMm": round(rise * 1000, 1),
           "held": held}
    if rise < opening_min:
        out["weak"] = "aperture rise at release < %.0f mm" % (opening_min * 1000)
    return int(i), out


def aperture_events(ap, fps, closure_min, opening_min):
    """Object-free rules: (onset, grasp, release, detail). grasp = 80 % of the first closure deeper than
    closure_min; release = onset of the next opening wider than opening_min."""
    n = len(ap)
    if not np.isfinite(ap).any():
        return None, None, None, {"reason": "no hand"}
    runmax = np.maximum.accumulate(ap)
    drop = np.flatnonzero(runmax - ap >= closure_min)
    if not len(drop):
        return None, None, None, {"reason": "no thumb-index closure deeper than %.0f mm" % (closure_min * 1000)}
    first = int(drop[0])
    k = int(np.argmax(ap[:first + 1]))
    peak = float(ap[k])
    low_end = min(n, first + max(15, fps // 2))
    low = float(ap[first:low_end].min())
    g = k + int(np.flatnonzero(ap[k:] <= peak - 0.8 * (peak - low))[0])
    onset = k + int(np.flatnonzero(ap[k:g + 1] <= peak - 0.1 * (peak - low))[0])
    detail = {"onset": onset, "closed80": g, "peakAperture": peak, "heldAperture": low}
    start = min(n - 1, g + fps // 2)
    runmin = np.minimum.accumulate(ap[start:])
    rise = np.flatnonzero(ap[start:] - runmin >= opening_min)
    if not len(rise):
        detail["reason"] = "no opening wider than %.0f mm after the grasp" % (opening_min * 1000)
        return onset, g, None, detail
    top = start + int(rise[0])
    i = top
    while i > start and ap[i] - ap[i - 1] > 0.0001:   # walk back to where the opening starts (> 0.1 mm/frame)
        i -= 1
    detail["openPeak"] = top
    return onset, g, int(i), detail


def scale_to(p, c):
    """Scale s along the camera ray of p that brings s*p closest to c."""
    return float(p @ c / (p @ p))


# --------------------------------------------------------------- the scene --


def load_scene(path):
    raw = common.load_json(path)
    scale = {"m": 1.0, "mm": 1e-3, "cm": 1e-2}.get(str(raw.get("units", "m")).lower())
    if scale is None:
        raise common.InputError("scene units %r: use m, cm or mm" % raw.get("units"))
    obj = raw.get("object") or {}
    target = raw.get("target") or {}
    if "center" not in target and "center_m" not in target:
        raise common.InputError("%s: target.center is required" % path)
    edge = float(obj.get("edge", obj.get("edge_m", 0.0))) * scale
    start = raw.get("object_start") or {}
    return {
        "path": path,
        "task": raw.get("task", ""),
        "hand": raw.get("hand", ""),
        "shape": str(obj.get("shape", "point")).lower(),
        "edge": edge,
        "half_height": float(obj["half_height"]) * scale if "half_height" in obj else edge / 2,
        "start_regex": start.get("clip_regex", ""),
        "start_xy": {str(k): np.array(v, float) * scale for k, v in (start.get("xy") or start.get("xy_m") or {}).items()},
        "start_by_clip": {str(k): np.array(v, float) * scale for k, v in (start.get("by_clip") or {}).items()},
        "target_center": np.array(target.get("center", target.get("center_m")), float) * scale,
        "target_quat": np.array(target.get("quat_wxyz", [1, 0, 0, 0]), float),
        "near_ray": float(raw.get("near_ray_m", NEAR_RAY_M)),
        "near_3d": float(raw.get("near_3d_m", NEAR_3D_M)),
    }


def object_start(scene, clip):
    """Object centre in the world frame at the start, from the scene file (by clip name or regex key)."""
    xy = scene["start_by_clip"].get(clip)
    if xy is None and scene["start_regex"]:
        m = re.search(scene["start_regex"], clip)
        if m:
            xy = scene["start_xy"].get(m.group(1))
    if xy is None:
        return None
    if len(xy) == 3:
        return xy
    return np.array([xy[0], xy[1], scene["half_height"]])


# ------------------------------------------------------- cube yaw (trophy) --


def rectify_plane(img, T_wc, cam, center_xy, z, half_m=0.06, px_per_mm=4):
    import cv2

    n = int(2 * half_m * 1000 * px_per_mm)
    s = (np.arange(n) + 0.5) / px_per_mm / 1000 - half_m
    X, Y = np.meshgrid(center_xy[0] + s, center_xy[1] - s)
    P = np.stack([X, Y, np.full_like(X, z)], -1).reshape(1, -1, 3)
    uv = cam.project(common.to_cam(T_wc[None], P)[0]).reshape(n, n, 2).astype(np.float32)
    return cv2.remap(img, uv[..., 0], uv[..., 1], cv2.INTER_LINEAR)


def fit_top_square(rect, px_per_mm, edge_mm, search_mm=8.0):
    """Yaw (deg, [-45,45)) of a square top face in a rectified top-down view (trophy demo_common)."""
    import cv2

    g = cv2.GaussianBlur(cv2.cvtColor(rect, cv2.COLOR_BGR2GRAY).astype(np.float32), (0, 0), 1.0)
    gx, gy = cv2.Sobel(g, cv2.CV_32F, 1, 0), cv2.Sobel(g, cv2.CV_32F, 0, 1)
    n = rect.shape[0]
    c0 = (n - 1) / 2
    a = edge_mm / 2
    t = np.linspace(-a * 0.85, a * 0.85, 60)
    sides = [(np.stack([t, np.full_like(t, a)], 1), (0, 1)), (np.stack([t, np.full_like(t, -a)], 1), (0, -1)),
             (np.stack([np.full_like(t, a), t], 1), (1, 0)), (np.stack([np.full_like(t, -a), t], 1), (-1, 0))]
    P = np.concatenate([s for s, _ in sides])
    N = np.concatenate([np.tile(nrm, (len(t), 1)) for _, nrm in sides])

    def score(yaw, dx, dy):
        c, s = np.cos(np.radians(yaw)), np.sin(np.radians(yaw))
        Rm = np.array([[c, -s], [s, c]])
        q = P @ Rm.T + [dx, dy]
        nn = N @ Rm.T
        u = c0 + q[:, 0] * px_per_mm
        v = c0 - q[:, 1] * px_per_mm
        ok = (u >= 0) & (u < n - 1) & (v >= 0) & (v < n - 1)
        ui, vi = u[ok].astype(int), v[ok].astype(int)
        proj = gx[vi, ui] * nn[ok, 0] - gy[vi, ui] * nn[ok, 1]
        return float(np.abs(proj).mean()) if ok.any() else 0.0

    best = (-1, 0, 0, 0)
    for yaw in np.arange(-45, 45, 1.5):
        for dx in np.arange(-search_mm, search_mm + 0.1, 1.0):
            for dy in np.arange(-search_mm, search_mm + 0.1, 1.0):
                sc = score(yaw, dx, dy)
                if sc > best[0]:
                    best = (sc, yaw, dx, dy)
    sc, yaw, dx, dy = best
    for step in (1.0, 0.5, 0.25):
        for _ in range(5):
            cands = [(score(yaw + a1 * step * 2, dx + a2 * step, dy + a3 * step), yaw + a1 * step * 2,
                      dx + a2 * step, dy + a3 * step) for a1 in (-1, 0, 1) for a2 in (-1, 0, 1) for a3 in (-1, 0, 1)]
            sc, yaw, dx, dy = max(cands)
    yaw = (yaw + 45) % 90 - 45
    ref = score(yaw + 45, dx, dy)
    return yaw, dx, dy, sc, sc / max(ref, 1e-6)


def estimate_yaw(video, T, cam, start, edge, frames=(0, 5, 10)):
    res = []
    for i in frames:
        f = common.read_frame(video, i)
        if f is None or i >= len(T):
            continue
        res.append(fit_top_square(rectify_plane(f, T[i], cam, start[:2], edge, 0.04, 4), 4, edge * 1000))
    if not res:
        return 0.0, 99.0, 0.0
    res = np.array(res)
    return float(np.median(res[:, 0])), float(np.ptp(res[:, 0])), float(np.median(res[:, 4]))


# ------------------------------------------------------------ the rule sets --


def pick_place(ctx):
    """trophy build_demos.process with the geometry from the scene file. Returns (info, demo data or None)."""
    from scipy.spatial.transform import Rotation as Rot

    clip, t, n, fps, T, cam_ok, scene = ctx["clip"], ctx["t"], ctx["n"], ctx["fps"], ctx["T"], ctx["cam_ok"], ctx["scene"]
    act, other = ctx["hand"], ctx["other"]
    hands = ctx["hands"]
    flags = []
    jr = fill_nan_rows(hands[act]["j"])
    pinch_c = smooth(0.5 * (jr[:, common.THUMB_TIP] + jr[:, common.INDEX_TIP]))
    ap = smooth(np.linalg.norm(jr[:, common.THUMB_TIP] - jr[:, common.INDEX_TIP], axis=1))
    cube_c_s = ctx["start"]
    seat_center = scene["target_center"]
    R_rest = Rot.from_quat(scene["target_quat"], scalar_first=True).as_matrix()
    cube_c = common.to_cam(T, np.tile(cube_c_s, (n, 1)))
    seat_c = common.to_cam(T, np.tile(seat_center, (n, 1)))
    pinch_s = common.to_world(T, pinch_c)
    miss_s, miss_b = ray_miss(pinch_c, cube_c), ray_miss(pinch_c, seat_c)
    d_s = np.linalg.norm(pinch_s - cube_c_s, axis=1)
    d_b = np.linalg.norm(pinch_s - seat_center, axis=1)
    near_r, near_3 = scene["near_ray"], scene["near_3d"]
    info = {"clip": clip, "rules": "pick_place", "frames": n, "fpsMeasured": round(fps, 2), "hand": act}

    g, gi = find_grasp(ap, (miss_s < near_r) & (d_s < near_3), pinch_s[:, 2], ctx["closure_min"])
    rel, ri = (None, {}) if g is None else find_release(ap, (miss_b < near_r) & (d_b < near_3), g, int(round(fps)),
                                                        ctx["opening_min"])
    if ri.get("weak"):
        flags.append("release_opening_weak")
    info["graspDetail"], info["releaseDetail"] = gi, ri
    info["aperture"] = ap
    if g is None or rel is None:
        flags.append("no_grasp" if g is None else "no_release")
        info.update(usable=False, reasons=list(flags), flags=flags,
                    closureOnsetFrame=gi.get("onset"), graspFrame=g, releaseFrame=rel)
        return info, None

    s_g = scale_to(pinch_c[g], cube_c[g])
    s_r = scale_to(pinch_c[rel], seat_c[rel])
    w = np.clip((np.arange(n) - g) / max(1, rel - g), 0, 1)
    s_act = (1 - w) * s_g + w * s_r
    jl = fill_nan_rows(hands[other]["j"])
    vl = hands[other]["valid"]
    tips = [4, 9, 14, 19, 24]

    def tipz(jc, s):
        return common.to_world(T, jc * s[:, None, None])[:, tips, 2].min(1)

    depth_on = ctx.get("depth_correction", "anchors") == "anchors"  # annotate_quest: metric joints, off by default
    info["anchorRayScale"] = {"grasp": round(s_g, 3), "release": round(s_r, 3)}
    if not depth_on:
        s_act = np.ones(n)
        s_other_c, other_src = 1.0, "none (depth correction off)"
    elif vl.sum() >= 10:
        cz = T[:, 2, 3]
        dz = np.einsum("nj,ntj->nt", T[:, 2, :3], jl[:, tips])
        lowest = np.argmin(cz[:, None] + dz, axis=1)
        s_frame = (FINGER_HALF_M - cz) / dz[np.arange(n), lowest]
        s_other_c = float(np.median(s_frame[vl]))
        other_src = "table_contact"
    else:
        s_other_c = 0.5 * (s_g + s_r)
        other_src = "mean_of_%s_anchors" % act
    s_other = np.full(n, s_other_c)
    rest_tip = float(np.median(tipz(jr, s_act)[:max(5, gi.get("onset", g) - 20)]))

    kp = {}
    for side, s, jj in ((act, s_act, jr), (other, s_other, jl)):
        h = hands[side]
        js = common.to_world(T, jj * s[:, None, None])
        dev = root_consistency(jj[:, common.SOMA25_TO_21], h["R0"], h["valid"])
        Wt = np.tile(np.eye(4), (n, 1, 1))
        with np.errstate(invalid="ignore", divide="ignore"):
            Wt[:, :3, :3] = fill_bad_frames(wrist_frame(js[:, common.SOMA25_TO_21]))
        Wt[:, :3, 3] = js[:, 0]
        kp[side] = dict(js=js, kp21=js[:, common.SOMA25_TO_21], wrist=Wt)
        good = dev[np.isfinite(dev)]
        info["%sRootRotVsKeypointsDeg" % side] = [round(float(x), 1) for x in np.percentile(good, [50, 95])] if len(good) else None

    wr = kp[act]["js"][:, 0]
    k0 = max(5, int(0.5 * fps))
    rest0 = np.median(wr[:k0], 0)
    rest1 = np.median(wr[-k0:], 0)
    near0 = np.flatnonzero(np.linalg.norm(wr[:g] - rest0, axis=1) < REST_M)
    a0 = int(near0[-1] + 1) if len(near0) else 0
    near1 = np.flatnonzero(np.linalg.norm(wr[rel:] - rest1, axis=1) < REST_M)
    a1 = int(rel + near1[0]) if len(near1) else n - 1
    a0, a1 = min(a0, g), max(a1, rel)
    act_sl = slice(a0, a1 + 1)
    inv_a = float(1 - hands[act]["valid"][act_sl].mean())
    inv_o = float(1 - hands[other]["valid"][act_sl].mean())
    inv_contact = float(1 - hands[act]["valid"][max(0, g - 10):rel + 11].mean())
    if inv_a > INVALID_FRAC_MAX:
        flags.append("wrist_off_frame_active>30%")
    if inv_o > INVALID_FRAC_MAX:
        flags.append("%s_off_frame_active>30%%" % other)
    if inv_contact > 0:
        flags.append("%s_invalid_near_contact_%.0f%%" % (act, inv_contact * 100))
    for name, s in (("grasp", s_g), ("release", s_r)):
        if depth_on and not 0.75 <= s <= 1.35:
            flags.append("depth_scale_%s_out_of_range" % name)
    if not depth_on:
        s_g = s_r = 1.0
    tipsz = kp[act]["js"][:, [common.THUMB_TIP, common.INDEX_TIP], 2].mean(1)
    lift = np.flatnonzero(tipsz[g:] > tipsz[g] + 0.03)
    lift_f = int(g + lift[0]) if len(lift) else None
    if lift_f is None or lift_f > rel:
        flags.append("no_lift_after_grasp")

    yaw, spread, contrast = 0.0, 0.0, 0.0
    yaw_ok = False
    # annotate_quest: object yaw needs real video frames and real intrinsics.
    if scene["shape"] == "cube" and scene["edge"] > 0 and ctx["video"] and not ctx["cam"].virtual:
        yaw, spread, contrast = estimate_yaw(ctx["video"], T, ctx["cam"], cube_c_s, scene["edge"])
        yaw_ok = contrast >= 3.0 and spread <= 3.0
    if not yaw_ok:
        flags.append("cube_yaw_low_confidence" if scene["shape"] == "cube" else "object_yaw_not_estimated")
    cube_start = np.eye(4)
    cube_start[:3, :3] = Rot.from_euler("z", yaw if yaw_ok else 0.0, degrees=True).as_matrix()
    cube_start[:3, 3] = cube_c_s
    Rw = kp[act]["wrist"][:, :3, :3]
    Rg = Rot.from_matrix(Rw[g:g + 4]).mean().as_matrix()
    Rr = Rot.from_matrix(Rw[max(g + 1, rel - 4):rel]).mean().as_matrix()
    R_inhand = Rr @ Rg.T @ cube_start[:3, :3]
    sym = cube_group() if scene["shape"] == "cube" else np.eye(3)[None]
    cands = np.einsum("ij,sjk->sik", R_rest, sym)
    ang = np.array([Rot.from_matrix(c.T @ R_inhand).magnitude() * 180 / np.pi for c in cands])
    order = np.argsort(ang)
    best = int(order[0])
    cube_seated = np.eye(4)
    cube_seated[:3, :3] = cands[best]
    cube_seated[:3, 3] = seat_center
    second = float(ang[order[1]]) if len(order) > 1 else None
    if second is not None and second - ang[order[0]] < 5:
        flags.append("seat_symmetry_ambiguous")
    if ang[best] > 30:
        flags.append("seat_inhand_residual>30deg")

    hard = ("wrist_off_frame_active", "depth_scale_", "no_")
    reasons = [f for f in flags if f.startswith(hard)]
    diags = np.array([[sx, sy, 1] for sx in (1, -1) for sy in (1, -1)]) / np.sqrt(3)
    up_body = R_inhand.T @ [0, 0, 1]
    info.update(
        usable=not reasons, reasons=reasons, flags=flags,
        activeWindow={"frames": [a0, a1], "s": [round(float(t[a0]), 3), round(float(t[a1]), 3)]},
        graspFrame=int(g), releaseFrame=int(rel), graspS=round(float(t[g]), 3), releaseS=round(float(t[rel]), 3),
        closureOnsetFrame=gi["onset"], liftFrame=lift_f,
        depthScale={"grasp": round(s_g, 3), "release": round(s_r, 3), other: round(s_other_c, 3),
                    "%sSource" % other: other_src, "%sRestFingertipZmm" % act: round(rest_tip * 1000, 1),
                    "mode": ctx.get("depth_correction", "anchors")},
        rawAnchorErrorMm={"grasp": round(float(d_s[g]) * 1000, 1), "release": round(float(d_b[rel]) * 1000, 1),
                          "graspRayMiss": round(float(miss_s[g]) * 1000, 1),
                          "releaseRayMiss": round(float(miss_b[rel]) * 1000, 1)},
        invalidFracActive={act: round(inv_a, 3), other: round(inv_o, 3)},
        cubeYawDeg={"value": round(yaw, 1), "used": bool(yaw_ok), "spreadDeg": round(spread, 1),
                    "edgeContrast": round(contrast, 2)},
        seat={"symmetryIndex": best, "residualDeg": round(float(ang[best]), 1),
              "secondBestDeg": round(second, 1) if second is not None else None,
              "inHandDiagonalTiltDeg": round(float(np.degrees(np.arccos(np.max(np.abs(diags @ up_body))))), 1)},
        heldApertureMm=round(gi["heldAperture"] * 1000, 1),
    )
    s_right = s_act if act == "right" else s_other
    s_left = s_act if act == "left" else s_other
    data = dict(
        t=t - t[0], fps_nominal=float(ctx["fps_nominal"]), fps_measured=info["fpsMeasured"], T_sheet_camera=T,
        right_kp=kp["right"]["kp21"].astype(np.float32), left_kp=kp["left"]["kp21"].astype(np.float32),
        right_wrist=kp["right"]["wrist"], left_wrist=kp["left"]["wrist"],
        right_valid=hands["right"]["valid"], left_valid=hands["left"]["valid"],
        grasp_frame=np.int64(g), release_frame=np.int64(rel),
        cube_start=cube_start, cube_seated=cube_seated,
        depth_scale=s_right, depth_scale_left=s_left,
        depth_factors=np.array([s_g, s_r]),
        flags=np.array(flags, dtype=str),
        active_window=np.array([a0, a1]), right_aperture=ap,
        cube_yaw_deg=np.float64(yaw if yaw_ok else 0.0), seat_symmetry=sym[best],
        kp_order=np.array(common.KP21_NAMES),
    )
    return info, data


def aperture_rules(ctx):
    clip, n, fps, t = ctx["clip"], ctx["n"], ctx["fps"], ctx["t"]
    j = fill_nan_rows(ctx["hands"][ctx["hand"]]["j"])
    ap = smooth(np.linalg.norm(j[:, common.THUMB_TIP] - j[:, common.INDEX_TIP], axis=1))
    onset, g, rel, detail = aperture_events(ap, int(round(fps)), ctx["closure_min"], ctx["opening_min"])
    flags = []
    if g is None:
        flags.append("no_grasp")
    elif rel is None:
        flags.append("no_release")
    pad = int(round(fps))
    if g is not None and rel is not None:
        a0, a1 = max(0, onset - pad), min(n - 1, rel + pad)
    else:
        a0, a1 = 0, n - 1
    info = {
        "clip": clip, "rules": "aperture", "frames": n, "fpsMeasured": round(fps, 2), "hand": ctx["hand"],
        "usable": not flags, "reasons": list(flags), "flags": flags, "aperture": ap, "graspDetail": detail,
        "closureOnsetFrame": onset, "graspFrame": g, "releaseFrame": rel,
        "graspS": round(float(t[g]), 3) if g is not None else None,
        "releaseS": round(float(t[rel]), 3) if rel is not None else None,
        "activeWindow": {"frames": [a0, a1], "s": [round(float(t[a0]), 3), round(float(t[a1]), 3)]},
    }
    return info, None


# ---------------------------------------------------------------------- QC --


def quality(ctx, info, args):
    """Per-episode score and reject reasons over the active window."""
    n = ctx["n"]
    a0, a1 = (info.get("activeWindow") or {}).get("frames", [0, n - 1])
    sl = slice(a0, a1 + 1)
    h = ctx["hands"][ctx["hand"]]
    present = h["present"][sl]
    in_view = present & ~h["qc_bad"][sl]
    oov = float(1 - in_view.mean()) if in_view.size else 1.0
    conf = float(h["confidence"][sl][present].mean()) if present.any() else 0.0
    cam_cov = float(ctx["cam_ok"][sl].mean()) if ctx["camera_used"] else None
    score = conf * (1 - oov) * (cam_cov if cam_cov is not None else 1.0)
    reasons = list(info.get("reasons") or [])
    if not h["present"].any():
        reasons.append("no hand annotations for the %s hand" % ctx["hand"])
    if oov > args.max_out_of_view:
        reasons.append("out_of_view %.0f%% > %.0f%%" % (100 * oov, 100 * args.max_out_of_view))
    if conf < args.min_tracking_confidence:
        reasons.append("tracking_confidence %.2f < %.2f" % (conf, args.min_tracking_confidence))
    if cam_cov is not None and cam_cov < args.min_camera_coverage:
        reasons.append("camera_pose_coverage %.0f%% < %.0f%%" % (100 * cam_cov, 100 * args.min_camera_coverage))
    if score < args.min_quality:
        reasons.append("quality_score %.2f < %.2f" % (score, args.min_quality))
    seen = set()
    reasons = [r for r in reasons if not (r in seen or seen.add(r))]
    return {
        "score": round(score, 4),
        "tracking_confidence": round(conf, 4),
        "out_of_view_fraction": round(oov, 4),
        "camera_pose_coverage": round(cam_cov, 4) if cam_cov is not None else None,
        "hand_qc_flags": h["qc_counts"],
        "window": [int(a0), int(a1)],
        "rejected": bool(reasons),
        "reject_reasons": reasons,
        "thresholds": {"max_out_of_view": args.max_out_of_view, "min_tracking_confidence": args.min_tracking_confidence,
                       "min_camera_coverage": args.min_camera_coverage, "min_quality": args.min_quality},
    }


def phase_labels(n, onset, rel):
    ph = np.zeros(n, np.int8)
    if onset is not None:
        ph[onset:] = 1
    if onset is not None and rel is not None:
        ph[rel:] = 2
    return ph


# ------------------------------------------------------------------ overlay --


def overlay(ctx, info, data, path):
    """Contact sheet: six key frames with both hands' skeletons (and the object, pick_place)."""
    import cv2

    n, cam, video = ctx["n"], ctx["cam"], ctx["video"]
    g, rel, onset = info.get("graspFrame"), info.get("releaseFrame"), info.get("closureOnsetFrame")
    picks = [("start", 0)]
    if onset is not None:
        picks.append(("onset", onset))
    if g is not None:
        picks.append(("GRASP", g))
    if rel is not None:
        picks += [("pre-release", max(0, rel - 6)), ("RELEASE", rel)]
    picks.append(("end", n - 1))
    while len(picks) < 6:
        picks.insert(-1, ("mid", int(len(picks) * n / 6)))
    picks = picks[:6]
    tiles = []
    ap = info.get("aperture")
    for label, i in picks:
        R = _aim(cam, data, i)
        f = common.read_frame(video, i)
        if f is None:
            f = np.zeros((max(cam.height, 360), max(cam.width, 640), 3), np.uint8)
        if data is not None:
            T = data["T_sheet_camera"]
            for M, col in ((data["cube_start"], (0, 200, 255)), (data["cube_seated"], (255, 0, 255))):
                _draw_box(f, cam, T[i], M, ctx["scene"]["edge"] or 0.02, col, R)
        for side, col in (("right", (0, 0, 255)), ("left", (255, 0, 0))):
            h = ctx["hands"][side]
            if not h["present"][i]:
                continue
            uv = cam.project(np.asarray(h["j"][i], float) @ R.T)
            c = col if h["valid"][i] else tuple(x // 2 for x in col)
            for jj, p in enumerate(common.SOMA_PARENT):
                if p >= 0 and np.isfinite(uv[[jj, p]]).all():
                    cv2.line(f, tuple(map(int, uv[jj])), tuple(map(int, uv[p])), c, 3)
            for jj in (common.THUMB_TIP, common.INDEX_TIP):
                if np.isfinite(uv[jj]).all():
                    cv2.circle(f, tuple(map(int, uv[jj])), 7, (0, 255, 0), -1)
        f = cv2.resize(f, (640, 360))
        txt = "%s f%d" % (label, i)
        if ap is not None and np.isfinite(ap[i]):
            txt += "  ap %.0f mm" % (ap[i] * 1000)
        cv2.rectangle(f, (0, 0), (640, 30), (0, 0, 0), -1)
        cv2.putText(f, txt, (6, 21), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1, cv2.LINE_AA)
        tiles.append(f)
    img = np.vstack([np.hstack(tiles[:3]), np.hstack(tiles[3:6])])
    cv2.imwrite(path, img, [cv2.IMWRITE_JPEG_QUALITY, 85])


def _aim(cam, data, i):
    """Rotation applied to camera-frame points before projecting. A virtual camera (no video) sits at the head
    but looks straight ahead, which leaves the table at the bottom edge; turn it to look at the midpoint of the
    cube's start and seated poses. Real video keeps the identity, so the skeleton stays registered to the pixels."""
    if not cam.virtual or data is None:
        return np.eye(3)
    target = (np.asarray(data["cube_start"])[:3, 3] + np.asarray(data["cube_seated"])[:3, 3]) / 2
    z = common.to_cam(np.asarray(data["T_sheet_camera"])[i][None], target[None, None])[0, 0]
    if not np.isfinite(z).all() or np.linalg.norm(z) < 1e-6:
        return np.eye(3)
    z = z / np.linalg.norm(z)
    x = np.cross([0.0, 1.0, 0.0], z)
    if np.linalg.norm(x) < 1e-6:
        return np.eye(3)
    x /= np.linalg.norm(x)
    return np.stack([x, np.cross(z, x), z])


def _draw_box(img, cam, T_wc, M, edge, col, R=None):
    import cv2

    a = edge / 2
    V = np.array([[x, y, z] for x in (-a, a) for y in (-a, a) for z in (-a, a)])
    E = [(i, j) for i in range(8) for j in range(i + 1, 8) if np.sum(V[i] != V[j]) == 1]
    W = V @ M[:3, :3].T + M[:3, 3]
    pc = common.to_cam(T_wc[None], W[None])[0]
    uv = cam.project(pc if R is None else pc @ R.T)
    for i, j in E:
        if np.isfinite(uv[[i, j]]).all():
            cv2.line(img, tuple(map(int, uv[i])), tuple(map(int, uv[j])), col, 2)


# --------------------------------------------------------------------- main --


def _jsonable(x):
    if isinstance(x, dict):
        return {k: _jsonable(v) for k, v in x.items() if k != "aperture"}
    if isinstance(x, (list, tuple)):
        return [_jsonable(v) for v in x]
    if isinstance(x, np.generic):
        return x.item()
    if isinstance(x, np.ndarray):
        return x.tolist()
    return x


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--clips-dir", required=True)
    ap.add_argument("--index", type=int)
    ap.add_argument("--clip")
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--intrinsics", default="")
    ap.add_argument("--scene", default="")
    ap.add_argument("--annotators", default="")
    ap.add_argument("--hand", default="", choices=["", "right", "left"])
    ap.add_argument("--grasp-closure-mm", type=float, default=6.0)
    ap.add_argument("--release-opening-mm", type=float, default=6.0)
    ap.add_argument("--max-out-of-view", type=float, default=0.3)
    ap.add_argument("--min-tracking-confidence", type=float, default=0.5)
    ap.add_argument("--min-camera-coverage", type=float, default=0.7)
    ap.add_argument("--min-quality", type=float, default=0.4)
    ap.add_argument("--depth-correction", default="off", choices=["off", "anchors"])
    a = ap.parse_args(argv)
    try:
        annotators = common.parse_annotators(a.annotators)
        clip = a.clip or common.clip_for_index(a.clips_dir, a.index)[0]
        video = common.video_for(a.clips_dir, clip)
        # annotate_quest: intrinsics are optional (a virtual camera draws the overlay on blank frames).
        intr = common.intrinsics_for(a.intrinsics, a.clips_dir, clip) if video else ""
        cam = common.Camera(intr) if intr else common.Camera(common.virtual_intrinsics())
        scene_path = common.resolve_file(a.scene, a.clips_dir, "scene.json")
        scene = load_scene(scene_path) if scene_path else None
        tl_dir = os.path.join(a.output_dir, "annotations", "quest", clip)
        if not os.path.isfile(os.path.join(tl_dir, "timeline.json")):
            raise common.InputError("no import for %s (annotate_quest_import.py writes %s)" % (clip, tl_dir))
        timeline = common.load_json(os.path.join(tl_dir, "timeline.json"))
    except common.InputError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 2
    # annotate_quest: the frame clock is the importer's timeline (video frames, or a resampled grid).
    vi = timeline["video_info"]
    n = int(timeline["frames"])
    t = np.load(os.path.join(tl_dir, "timeline.npz"))["t"]
    t_src = timeline["time_source"]
    fps = 1 / float(np.median(np.diff(t))) if n > 1 else (vi["fps"] or 30.0)
    import_flags = list(timeline.get("flags") or [])
    unanchored = "world_frame_unanchored" in import_flags
    out = os.path.join(a.output_dir, "annotations", "clips", clip)
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(os.path.join(out, "demo"), exist_ok=True)

    hand_dir = os.path.join(a.output_dir, "annotations", "hands", clip)
    cam_dir = os.path.join(a.output_dir, "annotations", "camera", clip)
    T = np.tile(np.eye(4), (n, 1, 1))
    cam_ok = np.zeros(n, bool)
    camera_used = False
    cam_npz = os.path.join(cam_dir, "camera.npz")
    if "camera_pose" in annotators and os.path.isfile(cam_npz):
        z = np.load(cam_npz)
        m = min(n, len(z["valid"]))
        T[:m] = z["T_world_camera"][:m]
        cam_ok[:m] = z["valid"][:m]
        camera_used = True
    hands = {}
    for side in ("right", "left"):
        h = common.load_hand(hand_dir, side, n)
        h["valid"] = h["present"] & ~h["qc_bad"] & (cam_ok if camera_used else True)
        hands[side] = h
    act = a.hand or (scene or {}).get("hand") or timeline.get("hand") or "right"
    ctx = dict(clip=clip, video=video, cam=cam, n=n, t=t, fps=fps, fps_nominal=vi["fps"] or round(fps), T=T,
               cam_ok=cam_ok, camera_used=camera_used, hands=hands, hand=act,
               other="left" if act == "right" else "right", scene=scene,
               closure_min=a.grasp_closure_mm / 1000, opening_min=a.release_opening_mm / 1000,
               depth_correction=a.depth_correction)

    data = None
    start = object_start(scene, clip) if scene else None
    if "phases" not in annotators:
        info = {"clip": clip, "rules": "none", "usable": False, "reasons": ["phases not in Annotators"], "flags": [],
                "frames": n, "activeWindow": {"frames": [0, n - 1]}}
    elif not hands[act]["present"].any():
        info = {"clip": clip, "rules": "none", "usable": False, "reasons": ["no_hand_annotations"], "flags": [],
                "frames": n, "activeWindow": {"frames": [0, n - 1]}}
    elif scene is not None and camera_used and start is not None and not unanchored:
        ctx["start"] = start
        info, data = pick_place(ctx)
    else:
        info, data = aperture_rules(ctx)
        why = ("no scene file" if scene is None else "no camera pose" if not camera_used
               else "world frame not anchored to the task (no calibration in the session)" if unanchored
               else "the scene file gives no object start for this clip")
        info["rulesReason"] = why
    # annotate_quest: the importer's flags (calibration, video sync) travel with the episode.
    info["flags"] = import_flags + [f for f in info.get("flags", []) if f not in import_flags]
    if data is not None:
        data["flags"] = np.array(info["flags"], dtype=str)
    if "quality" in annotators:
        qc = quality(ctx, info, a)
    else:
        reasons = list(info.get("reasons") or [])
        qc = {"score": None, "rejected": bool(reasons), "reject_reasons": reasons}
    onset, g, rel = info.get("closureOnsetFrame"), info.get("graspFrame"), info.get("releaseFrame")
    ph = phase_labels(n, onset, rel)
    bounds = {}
    for k, name in enumerate(PHASES):
        idx = np.flatnonzero(ph == k)
        if len(idx):
            bounds[name] = [int(idx[0]), int(idx[-1])]
    success = bool(g is not None and rel is not None and "no_lift_after_grasp" not in info.get("flags", []))

    # Per-frame arrays for the dataset (world = marker sheet frame; NaN where unknown).
    arrays = {"t": t.astype(np.float64), "phase": ph, "camera_valid": cam_ok,
              "T_world_camera": T if camera_used else np.full((n, 4, 4), np.nan),
              "aperture": np.asarray(info.get("aperture", np.full(n, np.nan)), np.float32)}
    # annotate_quest: the head (view) pose, separate from the camera pose when the video camera is offset.
    tl = np.load(os.path.join(tl_dir, "timeline.npz"))
    arrays["T_world_head"] = tl["T_world_head"] if camera_used else np.full((n, 4, 4), np.nan)
    for side in ("right", "left"):
        h = hands[side]
        arrays["%s_kp_cam" % side] = h["j"][:, common.SOMA25_TO_21].astype(np.float32)
        arrays["%s_valid" % side] = h["valid"]
        arrays["%s_confidence" % side] = h["confidence"].astype(np.float32)
        if data is not None:
            arrays["%s_kp_world" % side] = data["%s_kp" % side]
            arrays["%s_wrist_world" % side] = data["%s_wrist" % side]
        elif camera_used:
            kw = common.to_world(T, h["j"])[:, common.SOMA25_TO_21]
            Wt = np.tile(np.eye(4), (n, 1, 1))
            with np.errstate(invalid="ignore", divide="ignore"):
                Wt[:, :3, :3] = wrist_frame(kw)
            Wt[:, :3, 3] = kw[:, 0]
            arrays["%s_kp_world" % side] = kw.astype(np.float32)
            arrays["%s_wrist_world" % side] = Wt
        else:
            arrays["%s_kp_world" % side] = np.full((n, 21, 3), np.nan, np.float32)
            arrays["%s_wrist_world" % side] = np.full((n, 4, 4), np.nan)
    np.savez_compressed(os.path.join(out, "annotation.npz"), **arrays)

    overlay_ok = True
    try:
        overlay(ctx, info, data, os.path.join(out, "overlay.jpg"))
    except Exception as exc:  # the report is best effort; the labels are not
        overlay_ok = False
        print("WARNING: overlay failed: %s" % exc, file=sys.stderr)

    annotators_meta = {}
    if "hands" in annotators:
        annotators_meta["hands"] = common.hands_model_info(hand_dir)
    if camera_used:
        annotators_meta["camera_pose"] = {k: v for k, v in common.load_json(os.path.join(cam_dir, "camera.json")).items()
                                          if k in ("method", "source", "sheet", "median_reproj_px", "valid_fraction")}
    if "phases" in annotators:
        annotators_meta["phases"] = {"model": "rule-based (annotate_quest_phases.py)", "version": RULES_VERSION,
                                     "rules": info.get("rules"), "scene": os.path.basename(scene_path) if scene_path else None}
    if "quality" in annotators:
        annotators_meta["quality"] = {"model": "rule-based QC", "version": RULES_VERSION}

    summary = {
        "clip": clip, "video": os.path.basename(video), "frames": n, "fps": round(fps, 3), "time_source": t_src,
        "video_info": vi, "rules": info.get("rules"), "rules_reason": info.get("rulesReason"), "hand": act,
        "grasp_frame": g, "release_frame": rel, "closure_onset_frame": onset,
        "phase_boundaries": bounds, "phase_names": PHASES, "success": success,
        "quality": qc, "rejected": qc["rejected"], "reject_reasons": qc["reject_reasons"],
        "flags": info.get("flags", []), "camera_pose_used": camera_used, "annotators": annotators_meta,
        "overlay": "overlay.jpg" if overlay_ok else None, "detail": _jsonable(info),
        "task": timeline.get("task"), "import": timeline,
    }
    Path(os.path.join(out, "annotation.json")).write_text(json.dumps(summary, indent=1, default=str), encoding="utf-8")

    # The trophy demo.npz (consumed by the augment / recovery stages).
    demo_dir = os.path.join(out, "demo")
    build = dict(_jsonable(info), quality=qc)
    Path(os.path.join(demo_dir, "build_summary.json")).write_text(
        json.dumps(build, indent=1, default=str),
        encoding="utf-8",
    )
    if data is not None and not qc["rejected"]:
        np.savez_compressed(os.path.join(demo_dir, "demo.npz"), **data)
        demo_state = "demo.npz"
    else:
        reasons = qc["reject_reasons"] or ["no demo: %s" % (info.get("rulesReason") or "pick_place rules did not run")]
        Path(os.path.join(demo_dir, "unusable.json")).write_text(
            json.dumps({"clip": clip, "usable": False, "reasons": reasons}, indent=1),
            encoding="utf-8",
        )
        demo_state = "unusable.json"
    print("[phases] %s: rules=%s grasp=%s release=%s success=%s score=%s rejected=%s %s -> %s" % (
        clip, info.get("rules"), g, rel, success, qc.get("score"), qc["rejected"], qc["reject_reasons"], demo_state))
    with open(os.environ.get("PAI_METRICS_FILE", os.devnull), "a") as fh:
        if qc.get("score") is not None:
            fh.write("QualityScore %.4f None\n" % qc["score"])
        fh.write("Rejected %d Count\n" % int(qc["rejected"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
