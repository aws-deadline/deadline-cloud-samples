#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""evaluate_gr00t: per-shard metrics and the pooled eval_summary.json. Stdlib only, Python 3.9 compatible.

  evaluate_gr00t_results.py shard-metrics SHARD_JSON
      Appends the shard's seat rate, lift and closest approach to $PAI_METRICS_FILE (the harness's EMF record).

  evaluate_gr00t_results.py summarize --output-dir OUT --scenario-shards N --seeds M
      [--scenario-set NAME] [--checkpoint DIR] [--setting K=V ...]
      policy.checkpoint is labeled from eval/shard_NN_checkpoint.json (each Evaluate task's copy of the
      checkpoint's checkpoint.json), else --checkpoint.
      Reads OUT/eval/shard_NN.json for every (scenario shard, policy seed) pair and writes
        OUT/eval_summary.json            the eval summary schema (pai_artifacts.make_eval_summary: Wilson 95% CI)
        OUT/eval_results/eval_episodes.csv   one row per episode
        OUT/eval_results/eval_shards.json    per-shard policy, sim settings, parity, contact materials
        OUT/eval_results/videos/         every seated episode's MP4 and each shard's first-episodes MP4
        OUT/eval_results/frames/         every episode's final frame
      eval_results/ is copied, not linked: a report step that depends only on this step receives exactly
      what this step wrote (Deadline Cloud downloads direct dependencies' outputs only).

Shard N = (seed - 1) * scenario_shards + scenario. Exit 2 when a shard is missing: a rate over a subset would
look like a valid result.

Failure categories (by_outcome, mutually exclusive, in this order):
  seated             success (cube within 2 mm / 3 deg of a seat after the hold)
  explosion          the robot blew up (any joint > 50 rad/s, or the root moved > 5 cm)
  cube_lost          the cube left the table
  unseated_in_hold   seated for the early-stop window, then lost it during the hold
  lifted_not_seated  lifted > 30 mm, never seated
  not_lifted         never lifted the cube > 30 mm
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import shutil
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import pai_artifacts  # noqa: E402

LIFT_MM = 30.0
CATEGORIES = ("seated", "explosion", "cube_lost", "unseated_in_hold", "lifted_not_seated", "not_lifted")
RESULTS_DIR = "eval_results"
CSV_FIELDS = [
    "shard", "scenario", "seed", "episode", "global_episode", "spot", "pose_id", "clip", "success", "category",
    "outcome", "steps", "final_pos_mm", "final_rot_deg", "best_pos_mm", "best_rot_deg", "max_lift_mm",
    "explosion_step", "wall_s", "seat_video", "final_frame",
]


def category(ep):
    if ep.get("success"):
        return "seated"
    if ep.get("explosion"):
        return "explosion"
    if ep.get("outcome") == "cube_lost":
        return "cube_lost"
    if ep.get("outcome") == "seated_early_stop":
        return "unseated_in_hold"
    if float(ep.get("max_lift_mm") or 0.0) > LIFT_MM:
        return "lifted_not_seated"
    return "not_lifted"


def stats(episodes):
    """Seat rate, lift and closest approach over a list of episode records."""
    n = len(episodes)
    seated = sum(1 for e in episodes if e.get("success"))
    lifts = [float(e.get("max_lift_mm") or 0.0) for e in episodes]
    best = [float((e.get("seat_best") or {}).get("pos_mm", float("nan"))) for e in episodes]
    best = [b for b in best if not math.isnan(b) and b < 1e8]
    ci = pai_artifacts.wilson_ci95(seated, n)
    return {
        "Episodes": n,
        "Seated": seated,
        "SeatRate": (seated / float(n)) if n else 0.0,
        "SeatRateCI95Low": ci[0],
        "SeatRateCI95High": ci[1],
        "LiftRate": (sum(1 for x in lifts if x > LIFT_MM) / float(n)) if n else 0.0,
        "MaxLiftMm": max(lifts) if lifts else 0.0,
        "ClosestApproachMm": min(best) if best else -1.0,
        "MedianClosestApproachMm": statistics.median(best) if best else -1.0,
        "Explosions": sum(1 for e in episodes if e.get("explosion")),
        "CubeLost": sum(1 for e in episodes if e.get("outcome") == "cube_lost"),
    }


METRIC_UNITS = {"Episodes": "Count", "Seated": "Count", "Explosions": "Count", "CubeLost": "Count"}


def write_metrics(values, prefix=""):
    path = os.environ.get("PAI_METRICS_FILE")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        for name, value in values.items():
            fh.write("%s%s %s %s\n" % (prefix, name, repr(float(value)), METRIC_UNITS.get(name, "None")))


def shard_metrics(path):
    with open(path, encoding="utf-8") as fh:
        shard = json.load(fh)
    s = stats(shard.get("episodes") or [])
    write_metrics(s)
    print("[results] shard %s: seated %d/%d (%.1f%%, 95%% CI %.1f-%.1f%%), lift rate %.0f%%, closest approach "
          "%.1f mm, explosions %d, cube lost %d" % (
              shard.get("shard"), s["Seated"], s["Episodes"], 100 * s["SeatRate"], 100 * s["SeatRateCI95Low"],
              100 * s["SeatRateCI95High"], 100 * s["LiftRate"], s["ClosestApproachMm"], s["Explosions"],
              s["CubeLost"]), flush=True)
    return 0


def _safe(name):
    """A portable file name: the eval names frames after the spot, which can hold ':' (heldout:near1)."""
    return "".join(c if c.isalnum() or c in "._-" else "_" for c in name)


def _copy(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copyfile(src, dst)   # fresh mtime: a new output of this task, not a re-listed input
    return dst


def _checkpoint_label(path, manifest=""):
    """`<job>:checkpoint (<base> fine-tune)` from a checkpoint.json (or a copy of one), else the dir name."""
    if not path and not manifest:
        return ""
    manifest = manifest or os.path.join(path, pai_artifacts.CHECKPOINT_MANIFEST)
    try:
        with open(manifest, encoding="utf-8") as fh:
            m = json.load(fh)
        job = m.get("created_by_job") or ""
        base = m.get("base_model_id") or ""
        name = os.path.basename(os.path.normpath(path)) if path else "checkpoint"
        return ("%s:checkpoint" % job if job else name) + \
            (" (%s fine-tune)" % base if base else "")
    except (OSError, ValueError):
        return os.path.basename(os.path.normpath(path)) if path else ""


def summarize(a):
    out = os.path.abspath(a.output_dir)
    eval_dir = os.path.join(out, "eval")
    res_dir = os.path.join(out, RESULTS_DIR)
    if os.path.isdir(res_dir):
        shutil.rmtree(res_dir)   # a retried task starts clean
    rows, episodes, shards, missing = [], [], [], []
    for seed in range(1, a.seeds + 1):
        for scen in range(1, a.scenario_shards + 1):
            n = (seed - 1) * a.scenario_shards + scen
            tag = "shard_%02d" % n
            path = os.path.join(eval_dir, tag + ".json")
            if not os.path.isfile(path):
                missing.append(tag)
                continue
            try:
                with open(path, encoding="utf-8") as fh:
                    d = json.load(fh)
            except (OSError, ValueError) as exc:
                print("ERROR: %s: %s" % (path, exc), file=sys.stderr)
                return 4
            js = (d.get("policy") or {}).get("policy_seed")
            seed_used = js if isinstance(js, int) and js >= 0 else seed
            parity = None
            ppath = os.path.join(eval_dir, tag + "_parity.json")
            if os.path.isfile(ppath):
                with open(ppath, encoding="utf-8") as fh:
                    parity = json.load(fh)
            sdir = os.path.join(eval_dir, tag)
            shard_video = ""
            if os.path.isfile(os.path.join(eval_dir, tag + ".mp4")) and d.get("video_status") == "written":
                shard_video = os.path.relpath(_copy(os.path.join(eval_dir, tag + ".mp4"),
                                                    os.path.join(res_dir, "videos", tag + ".mp4")), res_dir)
            for e in d.get("episodes") or []:
                cat = category(e)
                video = ""
                if e.get("seat_video") and os.path.isfile(os.path.join(sdir, e["seat_video"])):
                    video = os.path.relpath(_copy(os.path.join(sdir, e["seat_video"]),
                                                  os.path.join(res_dir, "videos", _safe("%s_%s" % (tag, e["seat_video"])))),
                                            res_dir)
                frame = ""
                pngs = [f for f in (os.listdir(sdir) if os.path.isdir(sdir) else [])
                        if f.startswith("ep_%03d_" % e["episode"]) and f.endswith(".png")]
                if pngs:
                    frame = os.path.relpath(_copy(os.path.join(sdir, sorted(pngs)[0]),
                                                  os.path.join(res_dir, "frames", _safe("%s_%s" % (tag, sorted(pngs)[0])))),
                                            res_dir)
                sf, sb = e.get("seat_final") or {}, e.get("seat_best") or {}
                rows.append({
                    "shard": n, "scenario": scen, "seed": seed_used, "episode": e.get("episode"),
                    "global_episode": e.get("global_episode"), "spot": e.get("spot"), "pose_id": e.get("pose_id"),
                    "clip": e.get("clip", ""), "success": int(bool(e.get("success"))), "category": cat,
                    "outcome": e.get("outcome"), "steps": e.get("steps"),
                    "final_pos_mm": _r(sf.get("pos_mm")), "final_rot_deg": _r(sf.get("rot_deg")),
                    "best_pos_mm": _r(sb.get("pos_mm")), "best_rot_deg": _r(sb.get("rot_deg")),
                    "max_lift_mm": e.get("max_lift_mm"),
                    "explosion_step": (e.get("explosion") or {}).get("step", ""),
                    "wall_s": e.get("wall_s"), "seat_video": video, "final_frame": frame,
                })
                episodes.append(e)
            shards.append({
                "shard": n, "scenario": scen, "seed": seed_used, "condition": d.get("condition"),
                "episodes": len(d.get("episodes") or []), "successes": d.get("successes"),
                "policy": d.get("policy"), "sim_settings": d.get("sim_settings"), "parity": parity,
                "contact_materials": d.get("contact_materials"), "randomization": d.get("randomization"),
                "success_criterion": d.get("success_criterion"), "scene": d.get("scene"),
                "rollout_seconds": d.get("rollout_seconds"), "video_status": d.get("video_status"),
                "video": shard_video, "stats": stats(d.get("episodes") or []),
            })
    if missing:
        print("ERROR: %d of %d shards wrote no JSON: %s" % (len(missing), a.seeds * a.scenario_shards,
                                                           ", ".join(missing)), file=sys.stderr)
        return 2

    os.makedirs(res_dir, exist_ok=True)
    with open(os.path.join(res_dir, "eval_episodes.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    with open(os.path.join(res_dir, "eval_shards.json"), "w", encoding="utf-8") as fh:
        json.dump({"scenario_shards": a.scenario_shards, "seeds": a.seeds, "shards": shards}, fh, indent=1)

    by_outcome = {c: 0 for c in CATEGORIES}
    for r in rows:
        by_outcome[r["category"]] += 1
    by_outcome = {k: v for k, v in by_outcome.items() if v}
    s = stats(episodes)
    first = shards[0] if shards else {}
    pol = first.get("policy") or {}
    sim = first.get("sim_settings") or {}
    parity = sorted({(sh.get("parity") or {}).get("status", "unchecked") for sh in shards})
    settings = {
        "policy": "GR00T N1.7 (GR1T2 trophy)",
        "ensemble_decay": pol.get("ensemble_decay"),
        "action_steps": pol.get("action_steps"),
        "antialiasing": pol.get("antialiasing"),
        "physics": pol.get("physics"),
        "base_friction": sim.get("base_friction"),
        "mimic": sim.get("mimic"),
        "sim_parity": ",".join(parity),
        "scenario_shards": a.scenario_shards,
        "policy_seeds": a.seeds,
        "lift_rate": round(s["LiftRate"], 4),
        "closest_approach_mm": round(s["ClosestApproachMm"], 2),
        "median_closest_approach_mm": round(s["MedianClosestApproachMm"], 2),
        "explosions": s["Explosions"],
    }
    for item in a.setting or []:
        k, _, v = item.partition("=")
        settings[k] = v
    summary = pai_artifacts.make_eval_summary(
        s["Episodes"], s["Seated"], seeds=sorted({sh["seed"] for sh in shards}), by_outcome=by_outcome,
        checkpoint=_checkpoint_label(a.checkpoint, _first_manifest(eval_dir, shards)), settings=settings, scenario_set=a.scenario_set,
    )
    path = os.path.join(out, pai_artifacts.EVAL_SUMMARY)
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2, sort_keys=True)
    os.replace(path + ".tmp", path)
    write_metrics(s)
    print("[results] seated %d/%d = %.1f%% (Wilson 95%% %.1f-%.1f%%); lift rate %.0f%%; closest approach %.1f mm "
          "(median %.1f); outcomes %s; parity %s" % (
              s["Seated"], s["Episodes"], 100 * s["SeatRate"], 100 * s["SeatRateCI95Low"],
              100 * s["SeatRateCI95High"], 100 * s["LiftRate"], s["ClosestApproachMm"],
              s["MedianClosestApproachMm"], by_outcome, settings["sim_parity"]), flush=True)
    v = pai_artifacts.validate_eval_summary(path)
    if not v.ok:
        print("ERROR: eval_summary.json: %s" % "; ".join(v.errors), file=sys.stderr)
        return 1
    return 0


def _first_manifest(eval_dir, shards):
    for sh in shards:
        path = os.path.join(eval_dir, "shard_%02d_checkpoint.json" % sh["shard"])
        if os.path.isfile(path):
            return path
    return ""


def _r(x, nd=2):
    try:
        return round(float(x), nd)
    except (TypeError, ValueError):
        return ""


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("shard-metrics")
    p.add_argument("shard_json")
    p = sub.add_parser("summarize")
    p.add_argument("--output-dir", required=True)
    p.add_argument("--scenario-shards", type=int, required=True)
    p.add_argument("--seeds", type=int, required=True)
    p.add_argument("--scenario-set", default="")
    p.add_argument("--checkpoint", default="")
    p.add_argument("--setting", action="append")
    a = ap.parse_args(argv)
    if a.cmd == "shard-metrics":
        return shard_metrics(a.shard_json)
    return summarize(a)


if __name__ == "__main__":
    sys.exit(main())
