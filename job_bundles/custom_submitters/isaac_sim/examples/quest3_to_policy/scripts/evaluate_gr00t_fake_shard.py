#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""evaluate_gr00t test double: writes a synthetic eval/shard_NN.json shaped like evaluate_gr00t_eval.py's, so a
local `openjd run` (EVALUATE_GR00T_FAKE_SHARDS=1) exercises parity, metrics, the summary and the report without
Isaac Sim or a GPU. Never used on a farm. Stdlib only.

Takes evaluate_gr00t_eval.py's arguments and ignores the ones it does not need.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--shard", type=int, required=True)
    ap.add_argument("--plan-shard", type=int, default=0)
    ap.add_argument("--policy-seed", type=int, default=-1)
    ap.add_argument("--episodes", type=int, default=3)
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--aa", default="FXAA")
    ap.add_argument("--physics", default="base")
    ap.add_argument("--video-episodes", type=int, default=0)
    ap.add_argument("--ensemble-decay", type=float, default=0.01)
    ap.add_argument("--action-steps", type=int, default=1)
    ap.add_argument("--start-poses", default="")
    a, _ = ap.parse_known_args()
    rng = random.Random(a.shard * 7919 + a.policy_seed)
    tag = "shard_%02d" % a.shard
    edir = os.path.join(a.output_dir, "eval", tag)
    os.makedirs(edir, exist_ok=True)
    outcomes = ["seated_early_stop", "max_steps", "cube_lost", "max_steps"]
    episodes = []
    for e in range(a.episodes):
        oc = outcomes[(a.shard + e) % len(outcomes)]
        success = oc == "seated_early_stop"
        rec = dict(episode=e, global_episode=((a.plan_shard or a.shard) - 1) * a.episodes + e,
                   spot="heldout:near%d" % (1 + e % 6), pose_id=e, start=dict(dx_mm=0.0, dy_mm=0.0, yaw_deg=0.0),
                   success=success, outcome=oc, steps=144 if success else 460,
                   seat_final=dict(pos_mm=0.4 if success else 40.0 + 10 * rng.random(), rot_deg=0.1, symmetry=1),
                   seat_best=dict(pos_mm=0.4 if success else 8.0 + 10 * rng.random(), rot_deg=0.1),
                   max_lift_mm=80.0 if success or e % 2 else 5.0, wall_s=1.0, video=e < a.video_episodes,
                   seat_video=None, explosion=({"step": 99, "max_qd": 60.0} if (not success and e == 3) else None))
        if success:
            rec["seat_video"] = "ep_%03d_spot%s_seated.mp4" % (e, rec["spot"].replace(":", "_"))
            with open(os.path.join(edir, rec["seat_video"]), "wb") as fh:
                fh.write(b"\x00\x00\x00\x18ftypmp42fake")
        with open(os.path.join(edir, "ep_%03d_spot%s_%s.png" % (e, rec["spot"], "seated" if success else "fail")),
                  "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\nfake")
        episodes.append(rec)
    if a.video_episodes > 0:
        with open(os.path.join(a.output_dir, "eval", tag + ".mp4"), "wb") as fh:
            fh.write(b"\x00\x00\x00\x18ftypmp42fake")
    succ = sum(e["success"] for e in episodes)
    out = dict(shard=a.shard, task="gr1t2_trophy_seat_gr00t_n1d7", condition="fake", seed=0, num_envs=1,
               contact_materials={"cube_base_effective": {"mode": "min", "static": [0.3], "dynamic": [0.3]}},
               episodes=episodes, successes=succ, success_rate=succ / float(len(episodes)) if episodes else 0.0,
               policy=dict(checkpoint="fake", policy_seed=a.policy_seed, antialiasing=a.aa, physics=a.physics,
                           ensemble_decay=a.ensemble_decay if a.ensemble_decay >= 0 else None,
                           action_steps=a.action_steps),
               sim_settings=dict(antialiasing=a.aa, base_friction="0.3/0.3 combine min (cube-base contact)",
                                 mimic="hard (10 joints)", friction="robot 1.0/0.9, cube 0.9/0.8, table 0.6/0.5",
                                 physics=a.physics, render_px=640),
               success_criterion="fake", video_status="written" if a.video_episodes > 0 else "disabled",
               rollout_seconds=1.0)
    with open(os.path.join(a.output_dir, "eval", tag + ".json"), "w") as fh:
        json.dump(out, fh, indent=1)
    print("[fake] %s: %d/%d seated" % (tag, succ, len(episodes)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
