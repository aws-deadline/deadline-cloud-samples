#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""evaluate_gr00t: compare this eval's sim settings with the training dataset's meta/simulation.json.

A policy trained on FXAA renders and evaluated under DLSS, or trained with one cube-base friction and scored with
another, measures the mismatch rather than the policy, so evaluation refuses or warns when the physics or render settings
differ from the dataset's. Runs before Kit starts, stdlib only.

  evaluate_gr00t_parity.py --checkpoint DIR [--reference FILE] --aa DLAA --policy refuse|warn|off --out FILE

Reference, first found: --reference; <checkpoint>/simulation.json; <checkpoint>/meta/simulation.json;
<checkpoint>/*/meta/simulation.json. None found is a warning, never a refusal.

Exit codes: 0 match, warn, off or no reference; 3 mismatch under --policy refuse.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys

#: The scene constants replay_gr1t2.py writes into simulation.json and the eval reuses unchanged.
EVAL_FRICTION = "robot 1.0/0.9, cube 0.9/0.8, table 0.6/0.5"
EVAL_ENGINE = "isaaclab"
#: The eval's fixed physics: the replay's default cube-base material and rigid finger mimic joints.
EVAL_BASE_FRICTION = "0.3,0.3,min"
EVAL_MIMIC = "hard"


def base_friction_desc(spec):
    """Same text as replay_gr1t2.base_friction_desc() for a --base-friction value."""
    if spec in ("", "usd"):
        return "asset PLA 0.6/0.5 (average)"
    sf, df, mode = spec.split(",")
    return f"{float(sf)}/{float(df)} combine {mode} (cube-base contact)"


def find_reference(reference, checkpoint):
    if reference:
        return reference if os.path.isfile(reference) else ""
    if not checkpoint:
        return ""
    for cand in (os.path.join(checkpoint, "simulation.json"), os.path.join(checkpoint, "meta", "simulation.json")):
        if os.path.isfile(cand):
            return cand
    hits = sorted(glob.glob(os.path.join(checkpoint, "*", "meta", "simulation.json")))
    return hits[0] if hits else ""


def eval_settings(aa):
    return {
        "engine": EVAL_ENGINE,
        "antialiasing": aa,
        "base_friction": base_friction_desc(EVAL_BASE_FRICTION),
        "mimic": EVAL_MIMIC,
        "friction": EVAL_FRICTION,
    }


def dataset_settings(sim):
    scene = sim.get("scene") or {}
    mimic = str(scene.get("mimic") or "")
    return {
        # "isaaclab (augment batch)": the qualifier names the producing job, not a different engine
        "engine": (str(sim.get("engine") or "").split() or [None])[0],
        "antialiasing": scene.get("antialiasing"),
        "base_friction": scene.get("base_friction"),
        "mimic": (mimic.split()[0] if mimic else None),
        "friction": scene.get("friction"),
    }


#: Keys whose mismatch refuses the eval under --policy refuse.
HARD_KEYS = ("engine", "antialiasing", "base_friction", "mimic", "friction")


def compare(ev, ds):
    rows, mismatched = [], []
    for key in HARD_KEYS:
        want, got = ds.get(key), ev.get(key)
        if want in (None, ""):
            state = "unknown"
        elif str(want) == str(got):
            state = "match"
        else:
            state = "mismatch"
            mismatched.append(key)
        rows.append({"key": key, "dataset": want, "eval": got, "state": state})
    return rows, mismatched


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--checkpoint", default="")
    ap.add_argument("--reference", default="")
    ap.add_argument("--aa", default="FXAA")
    ap.add_argument("--policy", choices=("refuse", "warn", "off"), default="refuse")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)

    ev = eval_settings(a.aa)
    result = {"policy": a.policy, "eval": ev, "reference": "", "rows": [], "mismatched": []}
    if a.policy == "off":
        result["status"] = "off"
    else:
        ref = find_reference(a.reference, a.checkpoint)
        if a.reference and not ref:
            print(f"[parity] ERROR: reference {a.reference} not found", file=sys.stderr)
            return 2
        if not ref:
            result["status"] = "no_reference"
            print("[parity] WARNING: no meta/simulation.json (SimSettingsFile, or one inside the checkpoint): "
                  "render and physics parity with the training data is unchecked", flush=True)
        else:
            with open(ref, encoding="utf-8") as fh:
                sim = json.load(fh)
            rows, mismatched = compare(ev, dataset_settings(sim))
            result.update(reference=ref, rows=rows, mismatched=mismatched, status="mismatch" if mismatched else "match")
            for r in rows:
                print(f"[parity] {r['state']:9s} {r['key']:14s} dataset={r['dataset']!r} eval={r['eval']!r}",
                      flush=True)
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, indent=1, sort_keys=True)
    if result.get("mismatched"):
        msg = "sim settings differ from the training dataset's: %s" % ", ".join(result["mismatched"])
        if a.policy == "refuse":
            print(f"[parity] ERROR: {msg}. Match them, or set SimParity=warn to evaluate anyway.", file=sys.stderr)
            return 3
        print(f"[parity] WARNING: {msg} (SimParity=warn: evaluating anyway)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
