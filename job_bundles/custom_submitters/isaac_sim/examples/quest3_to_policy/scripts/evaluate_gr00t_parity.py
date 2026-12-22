#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""evaluate_gr00t: compare this eval's sim settings with the training dataset's meta/simulation.json.

A policy trained on FXAA renders and evaluated under DLSS, or trained with one cube-base friction and scored with
another, measures the mismatch rather than the policy, so evaluation refuses or warns when the physics or render settings
differ from the dataset's. Runs before Kit starts, stdlib only.

  evaluate_gr00t_parity.py --checkpoint DIR [--reference FILE] --aa DLAA --policy refuse|warn|off --out FILE

Reference, first found: --reference; <checkpoint>/simulation.json; <checkpoint>/meta/simulation.json;
<checkpoint>/*/meta/simulation.json. None found is a warning, never a refusal, and so is a reference that lacks some
of the settings. A checkpoint trained on several datasets lists each one's settings, and all of them must match.

Exit codes: 0 match, unknown, warn, off or no reference; 3 mismatch under --policy refuse.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gr1_common import DEFAULT_BASE_FRICTION, DEFAULT_MIMIC, FRICTION, base_friction_desc  # noqa: E402

EVAL_ENGINE = "isaaclab"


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
        "base_friction": base_friction_desc(DEFAULT_BASE_FRICTION),
        "mimic": DEFAULT_MIMIC,
        "friction": FRICTION,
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


def compare(ev, datasets):
    """One row per setting. It matches only when every training dataset records the eval's value."""
    rows, mismatched = [], []
    for key in HARD_KEYS:
        got = ev[key]
        wants = [ds[key] for ds in datasets]
        known = list(dict.fromkeys(str(w) for w in wants if w))
        if any(w != got for w in known):
            state = "mismatch"
            mismatched.append(key)
        elif known and all(wants):
            state = "match"
        else:
            state = "unknown"
        rows.append({"key": key, "dataset": " | ".join(known) or None, "eval": got, "state": state})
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
            # train_gr00t_train.py lists the datasets when their files differ
            sims = [d["simulation"] for d in sim["datasets"]] if sim.get("multiple") else [sim]
            rows, mismatched = compare(ev, [dataset_settings(s) for s in sims])
            unknown = [r["key"] for r in rows if r["state"] == "unknown"]
            result.update(reference=ref, rows=rows, mismatched=mismatched,
                          status="mismatch" if mismatched else "unknown" if unknown else "match")
            for r in rows:
                print(f"[parity] {r['state']:9s} {r['key']:14s} dataset={r['dataset']!r} eval={r['eval']!r}",
                      flush=True)
            if unknown:
                print(f"[parity] WARNING: {ref} does not record: {', '.join(unknown)}", flush=True)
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
