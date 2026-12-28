# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""Constants the build, training and evaluation scripts must agree on. Stdlib only, so both Python environments and
the scripts that run before Kit can import it."""

import json

#: The 29-value state and action layout: groups in order, with their joints.
GROUPS = [
    ("left_arm", ["left_shoulder_pitch_joint", "left_shoulder_roll_joint", "left_shoulder_yaw_joint",
                  "left_elbow_pitch_joint", "left_wrist_yaw_joint", "left_wrist_roll_joint", "left_wrist_pitch_joint"]),
    ("right_arm", ["right_shoulder_pitch_joint", "right_shoulder_roll_joint", "right_shoulder_yaw_joint",
                   "right_elbow_pitch_joint", "right_wrist_yaw_joint", "right_wrist_roll_joint",
                   "right_wrist_pitch_joint"]),
    ("left_hand", ["L_index_proximal_joint", "L_middle_proximal_joint", "L_ring_proximal_joint",
                   "L_pinky_proximal_joint", "L_thumb_proximal_yaw_joint", "L_thumb_proximal_pitch_joint"]),
    ("right_hand", ["R_index_proximal_joint", "R_middle_proximal_joint", "R_ring_proximal_joint",
                    "R_pinky_proximal_joint", "R_thumb_proximal_yaw_joint", "R_thumb_proximal_pitch_joint"]),
    ("waist", ["waist_yaw_joint", "waist_pitch_joint", "waist_roll_joint"]),
]
NAMES = [n for _, g in GROUPS for n in g]

#: The scene's friction as text. The parity check compares it between the dataset and the evaluation.
FRICTION = "robot 1.0/0.9, cube 0.9/0.8, table 0.6/0.5"

#: The replay's default cube-base friction (static,dynamic,combine) and finger mimic joints. Evaluation always uses these.
DEFAULT_BASE_FRICTION = "0.3,0.3,min"
DEFAULT_MIMIC = "hard"


def base_friction_desc(spec):
    """Text for a --base-friction value ("static,dynamic,combine", or "usd" for the asset's material)."""
    if spec in ("", "usd"):
        return "asset PLA 0.6/0.5 (average)"
    static, dynamic, mode = spec.split(",")
    return f"{float(static)}/{float(dynamic)} combine {mode} (cube-base contact)"


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)
