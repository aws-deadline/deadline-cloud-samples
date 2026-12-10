# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""Synthetic ``quest-capture`` takes of this example's trophy task, for a run without a headset.

    make_sample_sessions.py --task trophy --out DIR [--count 4] [--rate 60] [--seed 0]
        [--scene-dir ../trophy_scene]

Writes ``DIR/<take>/session.jsonl``, ``DIR/sessions.txt`` and ``DIR/scene.json`` (the task geometry
annotate_quest_phases.py reads). Each take picks the cube up with the right hand from one of six
spots around the trophy base and seats it corner-down in the base's socket; the left hand rests on
the table. Takes are named ``trial_NN_spotK`` (spot K = 1-6 in turn) and vary a little in timing and
cube position (seeded). The spots come from the scene dir's ``scene.json`` (``spots_base_m``), the
cube and its seated pose from ``rest_pose.json``. The session format is in quest_capture.py.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import quest_capture as qc  # noqa: E402

TASK = "pick up the cube and seat it corner-down in the trophy base"
SCENE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "trophy_scene")

# The take's choreography in the task frame: origin at the bottom center of the trophy base, +X right,
# +Y away from the person, +Z up, meters.
REST = (0.22, -0.16, 0.06)  # right pinch center at rest, in front and to the right
LEFT_REST = (-0.25, -0.16, 0.03)
HEAD = (0.04, -0.42, 0.50)
LOOK = (0.0, 0.0, 0.03)
TABLE_XR = (0.0, 0.74, -0.35)  # task frame origin in XR local-floor space
TOUCH_R = 0.008

#: The task frame's pose in XR space.
T_XR_WORLD = np.eye(4)
T_XR_WORLD[:3, :3], T_XR_WORLD[:3, 3] = qc.R_WORLD_XR.T, TABLE_XR
#: OpenXR joint axes for a palm-down hand pointing +Y (+Z toward the wrist, +Y out of the back):
#: +90 degrees about X, as [x, y, z, w].
Q_HAND_WORLD = [np.sqrt(0.5), 0.0, 0.0, np.sqrt(0.5)]


def scene(scene_dir):
    """scene.json for annotate_quest_phases.py, from the trophy scene's files."""
    with open(os.path.join(scene_dir, "scene.json"), encoding="utf-8") as fh:
        spots = json.load(fh)["spots_base_m"]
    with open(os.path.join(scene_dir, "rest_pose.json"), encoding="utf-8") as fh:
        rest = json.load(fh)
    return {
        "units": "m",
        "task": TASK,
        "hand": "right",
        "object": {"shape": "cube", "edge": rest["cube_edge_m"]},
        "object_start": {"clip_regex": r"spot(\d+)", "xy": spots},
        "target": {"center": rest["cube_center_in_base_m"], "quat_wxyz": rest["cube_quat_wxyz_in_base"]},
    }


def xr_point(p):
    return T_XR_WORLD[:3, :3] @ np.asarray(p, float) + T_XR_WORLD[:3, 3]


def smoothstep(x):
    x = min(1.0, max(0.0, x))
    return x * x * (3 - 2 * x)


def keyframes(t, keys):
    """Piecewise smooth interpolation of (time, value) keys."""
    if t <= keys[0][0]:
        return np.asarray(keys[0][1], float)
    for (t0, v0), (t1, v1) in zip(keys, keys[1:]):  # noqa: RUF007 - pairwise needs 3.10
        if t <= t1:
            w = smoothstep((t - t0) / (t1 - t0))
            return (1 - w) * np.asarray(v0, float) + w * np.asarray(v1, float)
    return np.asarray(keys[-1][1], float)


def hand_joints_world(c, ap, side):
    """The 26 openxr26 joint positions (palm, wrist, thumb 1-4, index..little metacarpal + 4) of a
    palm-down hand, fingers toward +Y, pinch center c, thumb-index aperture ap. Mirrored in x for
    the left hand."""
    m = 1.0 if side == "right" else -1.0
    c = np.asarray(c, float)

    def P(x, y, z):
        return c + (m * x, y, z)

    def lerp(a, b, w):
        return a + (b - a) * w

    thumb_tip, index_tip = P(-ap / 2, 0, 0), P(ap / 2, 0, 0)
    wrist = P(0.02, -0.09, 0.04)
    tm = P(-0.015, -0.065, 0.025)
    out = [wrist, tm, lerp(tm, thumb_tip, 0.4), lerp(tm, thumb_tip, 0.75), thumb_tip]
    for dx, tip in ((0.0, index_tip), (0.022, None), (0.04, None), (0.056, None)):
        knuckle = wrist + (m * (dx - 0.01), 0.085 - (0.01 if dx > 0.03 else 0), 0.0)
        tip = tip if tip is not None else knuckle + (0.0, 0.06, -0.03)
        out += [lerp(wrist, knuckle, 0.3), knuckle, lerp(knuckle, tip, 0.45), lerp(knuckle, tip, 0.75), tip]
    return np.array([lerp(out[0], out[11], 0.5)] + out)  # the palm first: wrist -> middle knuckle


def head_pose_xr(t):
    """The viewer pose (VIEW: +X right, +Y up, -Z forward) looking at the base, with a little sway."""
    e = xr_point(np.add(HEAD, (0.008 * np.sin(1.1 * t), 0.004 * np.sin(0.6 * t), 0.003 * np.sin(0.9 * t))))
    f = xr_point(np.add(LOOK, (0.02 * np.sin(0.4 * t), 0.0, 0.0))) - e
    f /= np.linalg.norm(f)
    r = np.cross(f, (0.0, 1.0, 0.0))
    r /= np.linalg.norm(r)
    T = np.eye(4)
    T[:3, :3], T[:3, 3] = np.stack([r, np.cross(r, f), -f], 1), e
    return qc.transform_poses(T, np.array([0.0, 0, 0, 0, 0, 0, 1]))  # the pose of T


def session_names(count):
    return [f"trial_{i:02d}_spot{(i - 1) % 6 + 1}" for i in range(1, count + 1)]


def keys(name, seed, sc):
    """Pinch-center and aperture keyframes for one take, with seeded variation."""
    rng = random.Random(f"{name}-{seed}")
    spot = sc["object_start"]["xy"][name.rsplit("spot", 1)[1]]
    half = sc["object"]["edge"] / 2
    cube = (spot[0] + rng.uniform(-0.002, 0.002), spot[1] + rng.uniform(-0.002, 0.002), half)
    seat = tuple(sc["target"]["center"])
    s = rng.uniform(0.9, 1.1)  # overall pace

    def T(t):
        return round(t * s, 3)

    pinch = [
        (0.0, REST),
        (T(1.5), REST),
        (T(3.2), (cube[0], cube[1], 0.10)),
        (T(4.0), cube),
        (T(4.8), cube),
        (T(5.8), (cube[0], cube[1], 0.16)),
        (T(7.4), (seat[0], seat[1], 0.16)),
        (T(8.4), seat),
        (T(9.2), seat),
        (T(10.4), (seat[0], seat[1], 0.16)),
        (T(11.8), REST),
        (T(13.0), REST),
    ]
    aperture = [
        (0.0, (0.085,)),
        (T(4.1), (0.085,)),
        (T(4.7), (0.044,)),
        (T(9.2), (0.044,)),
        (T(9.9), (0.085,)),
        (T(13.0), (0.085,)),
    ]
    return pinch, aperture, T(13.0)


def make_session(name, sc, rate=60.0, seed=0):
    rng = random.Random(f"{name}-{seed}-jitter")
    pinch, aperture, duration = keys(name, seed, sc)
    up = (0.0, 0.0, TOUCH_R)
    header = {
        "type": "header",
        "format": qc.FORMAT,
        "version": qc.FORMAT_VERSION,
        "source": "synthetic",
        "device": "synthetic Quest 3",
        "reference_space": "local-floor",
        "joint_set": "openxr26",
        "task": sc["task"],
        "hand": "right",
        "recorder": "make_sample_sessions.py --task trophy",
        "world": {
            "points": {k: xr_point(np.add(p, up)).tolist() for k, p in
                       (("origin", (0, 0, 0)), ("x", (0.2, 0, 0)), ("y", (0, 0.2, 0)))},
            "touch_radius_m": TOUCH_R,
        },
    }
    lines = [header]
    t, k = 0.0, 0
    while t <= duration + 1e-9:
        hands = {}
        for side, center, ap in (("right", keyframes(t, pinch), keyframes(t, aperture)[0]),
                                 ("left", LEFT_REST, 0.07)):
            js = hand_joints_world(center, ap, side)
            world = np.concatenate([js, np.tile(Q_HAND_WORLD, (len(js), 1))], 1)
            hands[side] = np.round(qc.transform_poses(T_XR_WORLD, world), 6).tolist()
        lines.append({"type": "frame", "t": round(10.0 + t, 6), "head": np.round(head_pose_xr(t), 6).tolist(),
                      "hands": hands, "conf": {"right": 1.0, "left": 1.0}})
        k += 1
        t = k / rate + rng.uniform(-0.002, 0.002)
    return lines


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True)
    ap.add_argument("--task", choices=["trophy"], default="trophy")
    ap.add_argument("--count", type=int, default=4, help="how many takes to write")
    ap.add_argument("--rate", type=float, default=60.0)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--scene-dir", default=SCENE_DIR, help="trophy scene (scene.json, rest_pose.json)")
    a = ap.parse_args(argv)
    if a.count < 1:
        print("ERROR: --count must be at least 1", file=sys.stderr)
        return 2
    sc = scene(a.scene_dir)
    names = session_names(a.count)
    os.makedirs(a.out, exist_ok=True)
    for name in names:
        os.makedirs(os.path.join(a.out, name), exist_ok=True)
        with open(os.path.join(a.out, name, qc.SESSION_FILE), "w", encoding="utf-8") as fh:
            fh.writelines(json.dumps(rec, separators=(",", ":")) + "\n" for rec in make_session(name, sc, a.rate, a.seed))
    with open(os.path.join(a.out, "sessions.txt"), "w", encoding="utf-8") as fh:
        fh.write("".join(n + "\n" for n in names))
    with open(os.path.join(a.out, "scene.json"), "w", encoding="utf-8") as fh:
        json.dump(sc, fh, indent=1)
    print(f"{len(names)} sample trophy sessions in {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
