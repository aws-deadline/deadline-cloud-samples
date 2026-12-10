# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""GR00T N1.7 policy over the trophy GR1 layout: 29-vector <-> Isaac-GR00T observation / action dicts.

The 29-vector is augment_mimicgen_build_dataset.py's order: left_arm 7 | right_arm 7 | left_hand 6 | right_hand 6 | waist 3.
"""

from __future__ import annotations

import time

import numpy as np

GROUPS = [("left_arm", 7), ("right_arm", 7), ("left_hand", 6), ("right_hand", 6), ("waist", 3)]
SLICES = {}
_i = 0
for _g, _n in GROUPS:
    SLICES[_g] = slice(_i, _i + _n)
    _i += _n
VIDEO_KEY = "ego_view_bg_crop_pad_res256_freq20"
EMBODIMENT_TAG = "ROBOCASA_GR1_TABLETOP"
CHUNK = 8


class TrophyPolicy:
    def __init__(self, ckpt_dir, base_dir, instruction, device="cuda:0", strict=True):
        import gr00t_offline

        t0 = time.time()
        self.policy = gr00t_offline.make_policy(ckpt_dir, base_dir, EMBODIMENT_TAG, device=device, strict=strict)
        self.instruction = instruction
        self.load_s = time.time() - t0
        mc = self.policy.get_modality_config()
        self.lang_key = mc["language"].modality_keys[0]
        self.video_key = mc["video"].modality_keys[0]
        self.horizon = len(mc["action"].delta_indices)
        self.infer_s = []

    def reset(self):
        self.policy.reset()

    def act(self, rgb256, state29):
        """rgb256 (256,256,3) uint8, state29 (29,) -> (horizon, 29) float32 absolute joint targets."""
        s = np.asarray(state29, np.float32)
        obs = {"video": {self.video_key: np.asarray(rgb256, np.uint8)[None, None]},
               "state": {g: s[None, None, SLICES[g]] for g, _ in GROUPS},
               "language": {self.lang_key: [[self.instruction]]}}
        t0 = time.time()
        action, _ = self.policy.get_action(obs)
        self.infer_s.append(time.time() - t0)
        return np.concatenate([np.asarray(action[g], np.float32)[0] for g, _ in GROUPS], axis=-1)
