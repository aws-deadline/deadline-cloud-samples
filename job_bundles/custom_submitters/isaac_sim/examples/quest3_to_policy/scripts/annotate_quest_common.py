#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""Shared loaders for the annotate_quest steps: sessions with video, the camera model, frame helpers.

The ``quest-capture`` session format, its frames and resampling live in quest_capture.py, an identical
copy of quest3_hand_ingest/scripts/quest_capture.py. This file adds what the trophy pipeline reads on
top of it.

Sessions folder (``SessionsDir``), beyond ``sessions.txt`` and ``<session>/session.jsonl``:

    scene.json                 optional: task geometry (see README.md), used when SceneFile is empty
    intrinsics.json            optional: video intrinsics shared by every session (see Camera)
    <session>/
      video.mp4                optional: video from the headset (passthrough camera) or any camera rigidly
                               mounted on it; .mp4/.mov/.mkv/.avi
      video_frames.csv         optional: per-frame capture time, column ``t`` (seconds, the session.jsonl clock)
      intrinsics.json          optional: this session's video intrinsics (overrides the shared one)

Optional header fields:

     "camera": {"T_head_camera": 4x4,                   # the video camera in the head (view) frame,
                "convention": "opencv"}                 #   OpenCV axes (x right, y down, z forward)
     "video_t0": 0.0,                                   # session time of video frame 0

Camera frame: OpenCV axes. The video camera when ``camera.T_head_camera`` is given; otherwise the head
itself with OpenCV axes (T_head_camera = diag(1, -1, -1)). Without calibration the world frame is
flagged ``world_frame_unanchored``: fine for hand-only learning, not for the pick-and-place rules.
"""

from __future__ import annotations

import csv
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import quest_capture  # noqa: E402
from quest_capture import JOINT_SETS, SESSION_FILE, THUMB_TIP, InputError, list_sessions  # noqa: E402,F401

INDEX_TIP = quest_capture.INDEX_TIP  # used by annotate_quest_phases.py

VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".avi")

#: 25 -> OpenXR/MANO-21: drop the four finger metacarpals (5, 10, 15, 20).
SOMA25_TO_21 = [0, 1, 2, 3, 4, 6, 7, 8, 9, 11, 12, 13, 14, 16, 17, 18, 19, 21, 22, 23, 24]
#: Composed: OpenXR XrHandJointEXT index of each MANO-21 keypoint.
OPENXR26_TO_21 = [JOINT_SETS["openxr26"][1][k] for k in SOMA25_TO_21]
SOMA_PARENT = [-1, 0, 1, 2, 3, 0, 5, 6, 7, 8, 0, 10, 11, 12, 13, 0, 15, 16, 17, 18, 0, 20, 21, 22, 23]
KP21_NAMES = ["wrist", "thumb1", "thumb2", "thumb3", "thumb4", "index1", "index2", "index3", "index4",
              "middle1", "middle2", "middle3", "middle4", "ring1", "ring2", "ring3", "ring4",
              "little1", "little2", "little3", "little4"]

#: OpenCV camera axes in the XR view frame (x right, y down, z forward).
T_HEAD_CVCAM = [[1.0, 0, 0, 0], [0, -1.0, 0, 0], [0, 0, -1.0, 0], [0, 0, 0, 1.0]]

ALL_ANNOTATORS = ("hands", "camera_pose", "phases", "quality")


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


def clip_for_index(sessions_dir: str, index: int) -> tuple:
    clips = list_sessions(sessions_dir)
    if not 1 <= index <= len(clips):
        raise InputError("task %d, but SessionsDir has %d sessions (lower NumClips)" % (index, len(clips)))
    return clips[index - 1]


def session_dir(sessions_dir: str, clip: str) -> str:
    for name, path in list_sessions(sessions_dir):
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


def load_hand(hand_dir: str, side: str, T_world_cam) -> dict:
    """One side's import (``<side>.npz``, world frame, on the timeline's n frames) in the camera frame of
    ``T_world_cam`` (n,4,4): j (n,25,3) joints, R0 (n,3,3) wrist rotation, present (n,), confidence (n,)."""
    import numpy as np

    n = len(T_world_cam)
    path = os.path.join(hand_dir, "%s.npz" % side)
    if not os.path.isfile(path):
        return dict(j=np.full((n, 25, 3), np.nan), R0=np.full((n, 3, 3), np.nan), present=np.zeros(n, bool),
                    confidence=np.zeros(n))
    with np.load(path) as z:
        jw, Rw = np.asarray(z["joints_world"], float), np.asarray(z["wrist_R_world"], float)
        present, conf = np.asarray(z["present"], bool), np.asarray(z["confidence"], float)
    if len(jw) != n:
        raise InputError("%s has %d frames, the timeline %d (re-run annotate_quest_import.py)" % (path, len(jw), n))
    return dict(j=to_cam(T_world_cam, jw), R0=np.einsum("nji,njk->nik", T_world_cam[:, :3, :3], Rw),
                present=present, confidence=conf)


def hands_model_info(hand_dir: str) -> dict:
    info = {"model": "Meta Quest hand tracking (OpenXR XR_EXT_hand_tracking / WebXR Hand Input)"}
    p = os.path.join(hand_dir, "annotator.json")
    if os.path.isfile(p):
        try:
            info.update(load_json(p))
        except ValueError:
            pass  # a malformed annotator.json only loses optional metadata; keep the base description
    return info
