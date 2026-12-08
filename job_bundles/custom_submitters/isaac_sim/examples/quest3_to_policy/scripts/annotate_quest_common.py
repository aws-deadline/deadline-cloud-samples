#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""annotate_quest: the Quest capture session format, coordinate frames and shared loaders.

Adapted from a video hand-pose annotator (camera model, frame helpers, hand loader are the same code), with
clips replaced by recorded sessions.

Sessions folder (``SessionsDir``)
---------------------------------

    sessions.txt               optional: session order, one name per line (default: sorted names)
    scene.json                 optional: task geometry (the video annotator's scene format), used when SceneFile is empty
    intrinsics.json            optional: video intrinsics shared by every session (JSON, see annotate_quest_common.py)
    <session>/                 one recorded demonstration = one episode
      session.jsonl            required (below)
      video.mp4                optional: video from the headset (passthrough camera) or any camera rigidly
                               mounted on it; .mp4/.mov/.mkv/.avi
      video_frames.csv         optional: per-frame capture time, column ``t`` (seconds, the session.jsonl clock)
      intrinsics.json          optional: this session's video intrinsics (overrides the shared one)

``session.jsonl`` (format ``quest-capture``, version 1): UTF-8 JSON Lines. Line 1 is the header; every other
line is a frame or an event, in time order. Units: meters, seconds. Quaternions: [x, y, z, w] (the OpenXR
``XrQuaternionf`` and WebXR ``DOMPointReadOnly`` order). Poses: [px, py, pz, qx, qy, qz, qw] in the XR
reference space named by the header.

    {"type": "header", "format": "quest-capture", "version": 1,
     "source": "webxr" | "openxr" | "unity",           # recorder
     "device": "Meta Quest 3",                          # free text
     "reference_space": "local-floor",                  # XR space of every pose (y up, -z forward at start)
     "joint_set": "openxr26" | "webxr25",               # hand joint order, see OPENXR26_NAMES / WEBXR25_NAMES
     "world": {...},                                    # optional, how the task (world) frame sits in XR space:
         {"T_xr_world": 4x4 row-major}                  #   the task frame's pose, e.g. a spatial anchor
         {"points": {"origin": p, "x": p, "y": p},      #   or three touched points on the table: the origin,
          "touch_radius_m": 0.008}                      #   a point along +X, a point toward +Y (index tip, XR space)
     "camera": {"T_head_camera": 4x4,                   # optional: the video camera in the head (view) frame,
                "convention": "opencv"}                 #   OpenCV axes (x right, y down, z forward)
     "video_t0": 0.0,                                   # optional: session time of video frame 0
     "task": "...", "hand": "right"}                    # optional: instruction text, the grasping hand
    {"type": "frame", "t": 0.011,                       # seconds, monotonic (any origin)
     "head": [px, py, pz, qx, qy, qz, qw] | null,       # viewer (VIEW space) pose; null = not tracked
     "hands": {"right": [[px, py, pz, qx, qy, qz, qw] x J] | null, "left": ... | null},
     "conf": {"right": 1.0, "left": 0.5}}               # optional per-hand confidence in [0, 1] (default 1)
    {"type": "event", "t": 1.2, "name": "calib_origin" | "calib_x" | "calib_y", "p": [x, y, z]}
                                                        # optional: world points (same meaning as world.points;
                                                        # the last event of each name wins over the header)

J = 26 (openxr26) or 25 (webxr25). A hand is null when it is not tracked in that frame.

Frames
------

* XR space (OpenXR/WebXR): +X right, +Y up, -Z forward. VIEW/viewer space: the same axes on the head.
* World (task) frame, the one every ``*_world`` annotation uses: +X right, +Y away from the person, +Z up
  (the video annotator's marker-sheet convention). From ``world`` / ``calib_*`` when given; otherwise the XR
  space turned Z-up (x, y, z = x_xr, -z_xr, y_xr), origin on the floor under the start pose, flagged
  ``world_frame_unanchored`` (fine for hand-only learning, not for the pick-and-place rules).
* Camera frame: OpenCV axes. The video camera when ``camera.T_head_camera`` is given; otherwise the head
  itself with OpenCV axes (T_head_camera = diag(1, -1, -1)).
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from pathlib import Path

VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".avi")
SESSION_FILE = "session.jsonl"
FORMAT = "quest-capture"
FORMAT_VERSION = 1
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")

#: XR_EXT_hand_tracking XrHandJointEXT order (26).
OPENXR26_NAMES = [
    "palm", "wrist",
    "thumb_metacarpal", "thumb_proximal", "thumb_distal", "thumb_tip",
    "index_metacarpal", "index_proximal", "index_intermediate", "index_distal", "index_tip",
    "middle_metacarpal", "middle_proximal", "middle_intermediate", "middle_distal", "middle_tip",
    "ring_metacarpal", "ring_proximal", "ring_intermediate", "ring_distal", "ring_tip",
    "little_metacarpal", "little_proximal", "little_intermediate", "little_distal", "little_tip",
]
#: WebXR Hand Input XRHandJoint order (25): OpenXR's without the palm.
WEBXR25_NAMES = [
    "wrist",
    "thumb-metacarpal", "thumb-phalanx-proximal", "thumb-phalanx-distal", "thumb-tip",
    "index-finger-metacarpal", "index-finger-phalanx-proximal", "index-finger-phalanx-intermediate",
    "index-finger-phalanx-distal", "index-finger-tip",
    "middle-finger-metacarpal", "middle-finger-phalanx-proximal", "middle-finger-phalanx-intermediate",
    "middle-finger-phalanx-distal", "middle-finger-tip",
    "ring-finger-metacarpal", "ring-finger-phalanx-proximal", "ring-finger-phalanx-intermediate",
    "ring-finger-phalanx-distal", "ring-finger-tip",
    "pinky-finger-metacarpal", "pinky-finger-phalanx-proximal", "pinky-finger-phalanx-intermediate",
    "pinky-finger-phalanx-distal", "pinky-finger-tip",
]
#: Both sets -> the 25-joint layout the phase rules use (SOMA-25 order: wrist, thumb 1-4, then index, middle,
#: ring, little with metacarpal + 4 each). OpenXR drops the palm; WebXR is already in this order.
TO_25 = {"openxr26": list(range(1, 26)), "webxr25": list(range(25))}
JOINT_COUNT = {"openxr26": 26, "webxr25": 25}

#: 25 -> OpenXR/MANO-21: drop the four finger metacarpals (5, 10, 15, 20); same map as the video annotator.
SOMA25_TO_21 = [0, 1, 2, 3, 4, 6, 7, 8, 9, 11, 12, 13, 14, 16, 17, 18, 19, 21, 22, 23, 24]
#: Composed: OpenXR XrHandJointEXT index of each MANO-21 keypoint.
OPENXR26_TO_21 = [TO_25["openxr26"][k] for k in SOMA25_TO_21]
SOMA_PARENT = [-1, 0, 1, 2, 3, 0, 5, 6, 7, 8, 0, 10, 11, 12, 13, 0, 15, 16, 17, 18, 0, 20, 21, 22, 23]
THUMB_TIP, INDEX_TIP = 4, 9  # 25-joint indices
KP21_NAMES = ["wrist", "thumb1", "thumb2", "thumb3", "thumb4", "index1", "index2", "index3", "index4",
              "middle1", "middle2", "middle3", "middle4", "ring1", "ring2", "ring3", "ring4",
              "little1", "little2", "little3", "little4"]

#: World (Z up, +Y away) from XR (Y up, -Z forward): x_w = x_xr, y_w = -z_xr, z_w = y_xr.
R_WORLD_XR = [[1.0, 0.0, 0.0], [0.0, 0.0, -1.0], [0.0, 1.0, 0.0]]
#: OpenCV camera axes in the XR view frame (x right, y down, z forward).
T_HEAD_CVCAM = [[1.0, 0, 0, 0], [0, -1.0, 0, 0], [0, 0, -1.0, 0], [0, 0, 0, 1.0]]

ALL_ANNOTATORS = ("hands", "camera_pose", "phases", "quality")


class InputError(Exception):
    """A session folder or input file that cannot be used; the message says why."""


# ------------------------------------------------------------------- inputs --


def parse_annotators(text: str) -> list:
    """``"hands, camera_pose"`` -> ["hands", "camera_pose"]; empty = all."""
    names = [t.strip().lower() for t in re.split(r"[,\s]+", text or "") if t.strip()]
    if not names or names == ["all"]:
        return list(ALL_ANNOTATORS)
    bad = [n for n in names if n not in ALL_ANNOTATORS]
    if bad:
        raise InputError("unknown annotator(s) %s; choose from %s" % (bad, ", ".join(ALL_ANNOTATORS)))
    return [n for n in ALL_ANNOTATORS if n in names]


def read_text_file(path: str, default: str = "") -> str:
    if not path or not os.path.isfile(path):
        return default
    with open(path, encoding="utf-8") as fh:
        return fh.read().strip()


def _check_name(name: str, where: str) -> str:
    if not _NAME_RE.match(name) or ".." in name:
        raise InputError("bad session name %r in %s: use letters, digits, '_', '-', '.' only" % (name, where))
    return name


def list_clips(sessions_dir: str) -> list:
    """[(name, session_dir)] in task order. A session is a subfolder holding session.jsonl."""
    if not os.path.isdir(sessions_dir):
        raise InputError("SessionsDir %r is not a directory" % sessions_dir)
    found = {d: os.path.join(sessions_dir, d) for d in os.listdir(sessions_dir)
             if not d.startswith(".") and os.path.isfile(os.path.join(sessions_dir, d, SESSION_FILE))}
    order_file = os.path.join(sessions_dir, "sessions.txt")
    if os.path.isfile(order_file):
        names = [ln.strip() for ln in Path(order_file).read_text(encoding="utf-8").splitlines()]
        names = [n for n in names if n and not n.startswith("#")]
        missing = [n for n in names if n not in found]
        if missing:
            raise InputError("sessions.txt names sessions with no %s in SessionsDir: %s" % (SESSION_FILE, missing[:5]))
    else:
        names = sorted(found)
    if not names:
        raise InputError("no session folders (<name>/%s) in %s" % (SESSION_FILE, sessions_dir))
    return [(_check_name(n, sessions_dir), found[n]) for n in names]


def clip_for_index(sessions_dir: str, index: int) -> tuple:
    clips = list_clips(sessions_dir)
    if not 1 <= index <= len(clips):
        raise InputError("task %d, but SessionsDir has %d sessions (lower NumClips)" % (index, len(clips)))
    return clips[index - 1]


def session_dir(sessions_dir: str, clip: str) -> str:
    for name, path in list_clips(sessions_dir):
        if name == clip:
            return path
    raise InputError("no session %r in %s" % (clip, sessions_dir))


def video_for(sessions_dir: str, clip: str) -> str:
    """The session's video, "" if it has none."""
    d = session_dir(sessions_dir, clip)
    vids = sorted(f for f in os.listdir(d) if os.path.splitext(f)[1].lower() in VIDEO_EXTS and not f.startswith("."))
    if len(vids) > 1:
        raise InputError("session %s has %d videos (%s); keep one" % (clip, len(vids), ", ".join(vids)))
    return os.path.join(d, vids[0]) if vids else ""


def intrinsics_for(explicit: str, sessions_dir: str, clip: str) -> str:
    """IntrinsicsFile, else <session>/intrinsics.json, else SessionsDir/intrinsics.json; "" if none."""
    if (explicit or "").strip():
        return resolve_file(explicit, sessions_dir, "intrinsics.json")
    p = os.path.join(session_dir(sessions_dir, clip), "intrinsics.json")
    return p if os.path.isfile(p) else resolve_file("", sessions_dir, "intrinsics.json")


def resolve_file(explicit: str, base_dir: str, default_name: str) -> str:
    """The explicit file parameter, else base_dir/<default_name>; "" if neither exists."""
    explicit = (explicit or "").strip()
    if explicit:
        if not os.path.isfile(explicit):
            raise InputError("%s does not exist" % explicit)
        return explicit
    p = os.path.join(base_dir, default_name)
    return p if os.path.isfile(p) else ""


def load_json(path: str):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def read_session(path: str) -> tuple:
    """(header, frames, events) from a session.jsonl, validated. Raises InputError with the line number."""
    header, frames, events = None, [], []
    with open(path, encoding="utf-8") as fh:
        for ln, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError as exc:
                raise InputError("%s:%d: not JSON (%s)" % (path, ln, exc))
            kind = rec.get("type")
            if header is None:
                if kind != "header" or rec.get("format") != FORMAT:
                    raise InputError("%s:%d: the first line must be the header (type header, format %s)" % (
                        path, ln, FORMAT))
                if int(rec.get("version", 0)) != FORMAT_VERSION:
                    raise InputError("%s: format version %r, this importer reads %d" % (
                        path, rec.get("version"), FORMAT_VERSION))
                js = rec.get("joint_set", "openxr26")
                if js not in JOINT_COUNT:
                    raise InputError("%s: joint_set %r; use %s" % (path, js, " or ".join(JOINT_COUNT)))
                rec["joint_set"] = js
                header = rec
            elif kind == "frame":
                if not isinstance(rec.get("t"), (int, float)):
                    raise InputError("%s:%d: frame without a numeric t" % (path, ln))
                for side, j in (rec.get("hands") or {}).items():
                    if side not in ("right", "left"):
                        raise InputError("%s:%d: hand %r (use right/left)" % (path, ln, side))
                    if j is not None and (len(j) != JOINT_COUNT[header["joint_set"]] or any(len(p) != 7 for p in j)):
                        raise InputError("%s:%d: %s hand needs %d joints of 7 numbers" % (
                            path, ln, side, JOINT_COUNT[header["joint_set"]]))
                h = rec.get("head")
                if h is not None and len(h) != 7:
                    raise InputError("%s:%d: head needs 7 numbers" % (path, ln))
                frames.append(rec)
            elif kind == "event":
                events.append(rec)
            # unknown record types are ignored (forward compatible)
    if header is None:
        raise InputError("%s is empty" % path)
    if len(frames) < 2:
        raise InputError("%s has %d frames; need at least 2" % (path, len(frames)))
    ts = [f["t"] for f in frames]
    if any(b < a for a, b in zip(ts, ts[1:])):
        raise InputError("%s: frame times go backwards" % path)
    return header, frames, events


# -------------------------------------------------------------- camera model --


def virtual_intrinsics(width=640, height=360, f=420.0) -> dict:
    """A pinhole for skeleton overlays when a session has no video intrinsics."""
    return {"model": "PINHOLE", "image_width": width, "image_height": height,
            "camera_matrix": {"matrix_3x3": [[f, 0, width / 2], [0, f, height / 2], [0, 0, 1]]},
            "distortion_coefficients": [0.0] * 8, "virtual": True}


class Camera:
    """Pinhole + OpenCV distortion (RATIONAL_POLYNOMIAL: k1 k2 p1 p2 k3 k4 k5 k6), from the video hand-pose model's
    intrinsics JSON ({camera_matrix: {matrix_3x3}, distortion_coefficients, image_width, image_height}).
    ``source`` is a path or an already loaded dict."""

    def __init__(self, source):
        import numpy as np

        raw = source if isinstance(source, dict) else load_json(source)
        km = raw.get("camera_matrix", raw.get("K"))
        if isinstance(km, dict):
            km = km.get("matrix_3x3")
        if km is None:
            raise InputError("%s has no camera_matrix.matrix_3x3" % source)
        self.K = np.array(km, float).reshape(3, 3)
        d = list(raw.get("distortion_coefficients") or [])[:8]
        self.dist = np.array(d + [0.0] * (8 - len(d)), float)
        self.width = int(raw.get("image_width") or 0)
        self.height = int(raw.get("image_height") or 0)
        self.virtual = bool(raw.get("virtual"))
        self.path = source if isinstance(source, str) else "<virtual>"

    def project(self, pc):
        """Camera-frame points (...,3) -> distorted pixels (...,2). Points behind the camera -> NaN."""
        import cv2
        import numpy as np

        pc = np.asarray(pc, float)
        flat = pc.reshape(-1, 3)
        bad = ~np.isfinite(flat).all(1) | (flat[:, 2] <= 1e-6)
        safe = np.where(bad[:, None], [0.0, 0.0, 1.0], flat)
        uv, _ = cv2.projectPoints(safe.reshape(-1, 1, 3), np.zeros(3), np.zeros(3), self.K, self.dist)
        uv = uv.reshape(-1, 2)
        uv[bad] = np.nan
        return uv.reshape(pc.shape[:-1] + (2,))


def to_world(T, p):
    """p (n,...,3) camera frame -> world frame with per-frame T_world_camera (n,4,4)."""
    import numpy as np

    return np.einsum("nij,n...j->n...i", T[:, :3, :3], p) + T[:, :3, 3].reshape((-1,) + (1,) * (p.ndim - 2) + (3,))


def to_cam(T, p):
    """p (n,...,3) world frame -> camera frame."""
    import numpy as np

    q = p - T[:, :3, 3].reshape((-1,) + (1,) * (p.ndim - 2) + (3,))
    return np.einsum("nji,n...j->n...i", T[:, :3, :3], q)


def pose_to_T(pose):
    """[px, py, pz, qx, qy, qz, qw] (..., 7) -> (..., 4, 4)."""
    import numpy as np
    from scipy.spatial.transform import Rotation as Rot

    pose = np.asarray(pose, float)
    flat = pose.reshape(-1, 7)
    T = np.tile(np.eye(4), (len(flat), 1, 1))
    good = np.isfinite(flat).all(1)
    if good.any():
        T[good, :3, :3] = Rot.from_quat(flat[good, 3:]).as_matrix()
    T[:, :3, 3] = flat[:, :3]
    T[~good] = np.nan
    return T.reshape(pose.shape[:-1] + (4, 4))


# ------------------------------------------------------------------- frames --


def video_info(path: str) -> dict:
    import cv2

    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        raise InputError("cannot open video %s" % path)
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
    w, h = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fourcc = int(cap.get(cv2.CAP_PROP_FOURCC))
    cap.release()
    codec = "".join(chr((fourcc >> (8 * i)) & 0xFF) for i in range(4)).strip("\x00 ").lower() or "unknown"
    return {"frames": n, "fps": fps, "width": w, "height": h, "codec": codec}


def read_frame(path: str, i: int):
    import cv2

    if not path:
        return None
    cap = cv2.VideoCapture(path)
    cap.set(cv2.CAP_PROP_POS_FRAMES, int(i))
    ok, f = cap.read()
    cap.release()
    return f if ok else None


def video_times(session: str, n: int, fps: float, t0: float):
    """(t (n,) session-clock seconds of each video frame, source)."""
    import numpy as np

    path = os.path.join(session, "video_frames.csv")
    if os.path.isfile(path):
        with open(path, newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        col = next((c for c in ("t", "monotonic_s", "timestamp", "time_s") if rows and c in rows[0]), None)
        if col and len(rows) >= n:
            return np.array([float(r[col]) for r in rows[:n]]), "video_frames_csv"
    fps = fps if fps > 0 else 30.0
    return t0 + np.arange(n) / fps, "video_t0_plus_fps"


# -------------------------------------------------------------------- hands --


def load_hand(hand_dir: str, side: str, n: int) -> dict:
    """Hand results for one side in the video annotator's per-side npz layout (the importer writes it),
    re-indexed to n frames.

    j (n,25,3) camera-frame joints (joints + cam_t), R0 (n,3,3) root rotation, present (n,),
    confidence (n,), qc_bad (n,) frames QC flagged, qc_counts {rule: n}.
    """
    import numpy as np

    j = np.full((n, 25, 3), np.nan)
    R0 = np.full((n, 3, 3), np.nan)
    present = np.zeros(n, bool)
    conf = np.zeros(n)
    path = os.path.join(hand_dir, "%s_results.npz" % side)
    if os.path.isfile(path):
        z = np.load(path)
        idx = np.array([int(s) for s in z["frame_names"]])
        keep = (idx >= 0) & (idx < n)
        j[idx[keep]] = np.asarray(z["joints"], float)[keep] + np.asarray(z["cam_t"], float)[keep, None]
        R0[idx[keep]] = np.asarray(z["hand_poses"], float)[keep, 0]
        present[idx[keep]] = True
        if "pred_kp2d_crop_presence" in z.files:
            conf[idx[keep]] = np.asarray(z["pred_kp2d_crop_presence"], float)[keep].mean(axis=1)
        else:
            conf[idx[keep]] = 1.0
    bad = np.zeros(n, bool)
    counts = {}
    qc_path = os.path.join(hand_dir, "quality_control.json")
    if os.path.isfile(qc_path):
        qc = load_json(qc_path)
        for rule, frames in (qc.get("frames", {}).get(side, {}) or {}).items():
            f = np.asarray(frames, int)
            f = f[(f >= 0) & (f < n)]
            bad[f] = True
            counts[rule] = int(len(f))
    return dict(j=j, R0=R0, present=present, confidence=conf, qc_bad=bad, qc_counts=counts)


def hands_model_info(hand_dir: str) -> dict:
    info = {"model": "Meta Quest hand tracking (OpenXR XR_EXT_hand_tracking / WebXR Hand Input)"}
    p = os.path.join(hand_dir, "annotator.json")
    if os.path.isfile(p):
        try:
            info.update(load_json(p))
        except ValueError:
            pass  # a malformed annotator.json only loses optional metadata; keep the base description
    return info


# ---------------------------------------------------------------------- CLI --


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("clip", help="print the session name of task INDEX")
    c.add_argument("--clips-dir", required=True)
    c.add_argument("--index", type=int, required=True)
    v = sub.add_parser("validate", help="check every session.jsonl in a folder")
    v.add_argument("--clips-dir", required=True)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "clip":
            print(clip_for_index(a.clips_dir, a.index)[0])
        else:
            for name, d in list_clips(a.clips_dir):
                h, fr, ev = read_session(os.path.join(d, SESSION_FILE))
                print("%s: %d frames, %.2f s, %s, joint_set %s, video %s" % (
                    name, len(fr), fr[-1]["t"] - fr[0]["t"], h.get("source"), h["joint_set"],
                    os.path.basename(video_for(a.clips_dir, name)) or "none"))
    except InputError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
