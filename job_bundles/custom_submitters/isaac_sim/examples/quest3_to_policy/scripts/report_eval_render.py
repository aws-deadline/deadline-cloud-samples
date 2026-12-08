#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""report_eval: one self-contained HTML report from an eval_summary (the job's Report step).

  report_eval_render.py --summary PATH [--results DIR] [--dataset DIR] --out DIR [--title TEXT]

--summary   eval_summary.json, or a directory holding one.
--results   The evaluate stage's eval_results/ (eval_episodes.csv, eval_shards.json, videos/, frames/).
            Default: eval_results/ next to the summary, which is where evaluate_gr00t writes it. Absent = a
            summary-only report.
--dataset   Optional LeRobot v3 dataset (the training data): its size and meta/simulation.json, which is compared
            with the eval's sim settings.

Writes DIR/report.html (no external CSS/JS/fonts: opens from file:// after a download), DIR/report.json (the
breakdowns as data), and copies of eval_summary.json, eval_episodes.csv and the referenced videos and frames, so
DIR is complete on its own. Every rate is shown with its Wilson 95% interval (pai_artifacts.wilson_ci95).
Stdlib only, Python 3.9 compatible.
"""

from __future__ import annotations

import argparse
import csv
import datetime
import html
import json
import os
import shutil
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import pai_artifacts  # noqa: E402

LIFT_MM = 30.0
CATEGORY_TEXT = {
    "seated": "Seated: within 2 mm and 3 deg of a seat after the 1.5 s hold",
    "explosion": "Explosion: a joint over 50 rad/s or the robot root moved over 5 cm",
    "cube_lost": "Cube lost: left the table",
    "unseated_in_hold": "Seated during the episode, then lost it in the hold",
    "lifted_not_seated": "Lifted over 30 mm, never seated",
    "not_lifted": "Never lifted the cube over 30 mm",
    "success": "Success",
    "failure": "Failure",
}
MAX_FAILURE_FRAMES = 60


def esc(x):
    return html.escape("" if x is None else str(x))


def pct(x):
    return "%.1f%%" % (100.0 * x)


def rate_cell(s, n):
    lo, hi = pai_artifacts.wilson_ci95(s, n)
    return "%d/%d = %s <span class=ci>[%s, %s]</span>" % (s, n, pct(s / float(n)) if n else "n/a", pct(lo), pct(hi))


def read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def read_episodes(results):
    path = os.path.join(results, "eval_episodes.csv") if results else ""
    if not path or not os.path.isfile(path):
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    for r in rows:
        r["success"] = r.get("success") in ("1", "true", "True")
        for k in ("final_pos_mm", "best_pos_mm", "max_lift_mm", "steps"):
            try:
                r[k] = float(r[k])
            except (KeyError, TypeError, ValueError):
                r[k] = None
    return rows


def group(rows, key):
    out = {}
    for r in rows:
        out.setdefault(str(r.get(key)), []).append(r)
    return out


def group_stats(rows):
    n = len(rows)
    s = sum(1 for r in rows if r["success"])
    best = [r["best_pos_mm"] for r in rows if r.get("best_pos_mm") is not None]
    lifted = sum(1 for r in rows if (r.get("max_lift_mm") or 0.0) > LIFT_MM)
    lo, hi = pai_artifacts.wilson_ci95(s, n)
    return {"episodes": n, "successes": s, "success_rate": s / float(n) if n else 0.0, "ci95": [lo, hi],
            "lift_rate": lifted / float(n) if n else 0.0,
            "median_closest_approach_mm": statistics.median(best) if best else None,
            "closest_approach_mm": min(best) if best else None}


def dataset_info(path):
    if not path:
        return None
    v = pai_artifacts.validate_dataset(path)
    info = {"path": path, "ok": v.ok, "errors": v.errors, "summary": v.summary}
    sim = read_json(os.path.join(path, "meta", "simulation.json"))
    info["simulation"] = sim
    return info


def sim_compare(sim, eval_settings):
    """Training-data render/physics settings vs the eval's (same keys as evaluate_gr00t_parity.py)."""
    if not sim or not eval_settings:
        return []
    scene = sim.get("scene") or {}
    rows = []
    for key, want, got in (
        ("antialiasing", scene.get("antialiasing"), eval_settings.get("antialiasing")),
        ("base_friction", scene.get("base_friction"), eval_settings.get("base_friction")),
        ("mimic", (str(scene.get("mimic") or "").split() or [None])[0],
         (str(eval_settings.get("mimic") or "").split() or [None])[0]),
        ("friction", scene.get("friction"), eval_settings.get("friction")),
    ):
        state = "unknown" if want in (None, "") else ("match" if str(want) == str(got) else "mismatch")
        rows.append({"key": key, "dataset": want, "eval": got, "state": state})
    return rows


def copy_into(results, rel, out_dir):
    """Copy results/<rel> to out_dir/<rel>; returns rel when it exists."""
    if not rel or not results:
        return ""
    src = os.path.join(results, rel)
    if not os.path.isfile(src):
        return ""
    dst = os.path.join(out_dir, rel)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copyfile(src, dst)
    return rel


def table(headers, rows, cls=""):
    h = "".join("<th>%s</th>" % esc(x) for x in headers)
    body = "".join("<tr>%s</tr>" % "".join("<td>%s</td>" % c for c in r) for r in rows)
    return "<table class='%s'><thead><tr>%s</tr></thead><tbody>%s</tbody></table>" % (cls, h, body)


CSS = """
body{font:14px/1.45 -apple-system,Segoe UI,Helvetica,Arial,sans-serif;margin:24px auto;max-width:1180px;color:#16191f;padding:0 16px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:28px 0 8px;border-bottom:1px solid #e9ebed;padding-bottom:4px}
.sub{color:#5f6b7a}.big{font-size:30px;font-weight:600;margin:10px 0 2px}.ci{color:#5f6b7a;white-space:nowrap}
table{border-collapse:collapse;margin:6px 0 10px}th,td{border:1px solid #e9ebed;padding:4px 8px;text-align:left;vertical-align:top}
th{background:#f4f4f4}.match{color:#037f0c}.mismatch{color:#d91515;font-weight:600}.unknown{color:#5f6b7a}
.grid{display:flex;flex-wrap:wrap;gap:12px}.card{width:272px}.card video,.card img{width:272px;background:#000}
.card .cap{font-size:12px;color:#414d5c}.warn{background:#fff7e6;border:1px solid #f2c15c;padding:8px 10px;margin:8px 0}
.bar{display:inline-block;height:10px;background:#0972d3;vertical-align:middle}
"""


def render(summary, rows, shards_doc, ds, title, out_dir, results):
    n, s = summary["episodes"], summary["successes"]
    lo, hi = summary["ci95"]
    pol = summary.get("policy") or {}
    settings = pol.get("settings") or {}
    shards = (shards_doc or {}).get("shards") or []
    eval_sim = (shards[0].get("sim_settings") if shards else None) or {}
    parts = ["<!doctype html><html><head><meta charset='utf-8'><title>%s</title><style>%s</style></head><body>"
             % (esc(title), CSS)]
    parts.append("<h1>%s</h1><div class=sub>Scenario set: %s &middot; checkpoint: %s &middot; generated %s</div>" % (
        esc(title), esc(summary.get("scenario_set") or "n/a"), esc(pol.get("checkpoint") or "n/a"),
        esc(datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))))
    parts.append("<div class=big>%s seated <span class=ci>95%% CI %s to %s</span></div>" % (
        pct(summary["success_rate"]), pct(lo), pct(hi)))
    parts.append("<div class=sub>%d of %d episodes; policy seeds %s; 95%% Wilson score interval.</div>" % (
        s, n, esc(", ".join(str(x) for x in summary.get("seeds") or []) or "n/a")))

    warnings = []
    parity_states = sorted({(sh.get("parity") or {}).get("status", "unchecked") for sh in shards})
    if any(st in ("mismatch", "warn") for st in parity_states):
        warnings.append("The eval's sim settings differ from the training dataset's (see Sim settings).")
    if "no_reference" in parity_states:
        warnings.append("No training meta/simulation.json reached the eval: render and physics parity is unchecked.")
    if not rows:
        warnings.append("No eval_results/ next to the summary: per-episode tables and videos are omitted.")
    for w in warnings:
        parts.append("<div class=warn>%s</div>" % esc(w))

    # failure breakdown
    parts.append("<h2>Outcomes</h2>")
    bo = summary.get("by_outcome") or {}
    trs = []
    for k, v in sorted(bo.items(), key=lambda kv: (kv[0] != "seated", -kv[1])):
        trs.append([esc(k), esc(CATEGORY_TEXT.get(k, "")), rate_cell(v, n),
                    "<span class=bar style='width:%dpx'></span>" % int(200 * v / float(n or 1))])
    parts.append(table(["outcome", "meaning", "episodes (95% CI)", ""], trs))
    if rows:
        lifted = [r for r in rows if not r["success"] and (r.get("max_lift_mm") or 0.0) > LIFT_MM]
        best = [r["best_pos_mm"] for r in rows if not r["success"] and r.get("best_pos_mm") is not None]
        parts.append("<div class=sub>Failures: %d lifted the cube over 30 mm; closest approach to a seat "
                     "median %s mm, best %s mm.</div>" % (
                         len(lifted), "%.1f" % statistics.median(best) if best else "n/a",
                         "%.1f" % min(best) if best else "n/a"))

    report = {"summary": summary, "by_scenario": {}, "by_seed": {}, "sim_compare": [], "dataset": None}
    if rows:
        for key, label, name in (("spot", "scenario", "by_scenario"), ("seed", "policy seed", "by_seed")):
            parts.append("<h2>By %s</h2>" % label)
            trs = []
            for k, rs in sorted(group(rows, key).items()):
                g = group_stats(rs)
                report[name][k] = g
                trs.append([esc(k), rate_cell(g["successes"], g["episodes"]), pct(g["lift_rate"]),
                            "%.1f" % g["median_closest_approach_mm"] if g["median_closest_approach_mm"] is not None
                            else "n/a"])
            parts.append(table([label, "seated (95% CI)", "lifted > 30 mm", "median closest approach (mm)"], trs))

    # success videos
    parts.append("<h2>Seated episodes</h2>")
    vids = [r for r in rows if r["success"] and r.get("seat_video")]
    cards = []
    for r in vids:
        rel = copy_into(results, r["seat_video"], out_dir)
        if rel:
            cards.append("<div class=card><video controls preload=metadata src='%s'></video><div class=cap>shard %s, "
                         "seed %s, %s, %s steps, final %.1f mm</div></div>" % (
                             esc(rel), esc(r["shard"]), esc(r["seed"]), esc(r["spot"]),
                             esc(int(r["steps"] or 0)), r.get("final_pos_mm") or 0.0))
    parts.append("<div class=grid>%s</div>" % "".join(cards) if cards else "<div class=sub>No seated-episode videos."
                 "</div>")
    shard_vids = []
    for sh in shards:
        rel = copy_into(results, sh.get("video"), out_dir)
        if rel:
            shard_vids.append("<div class=card><video controls preload=metadata src='%s'></video><div class=cap>"
                              "shard %s (scenario %s, seed %s): first episodes</div></div>" % (
                                  esc(rel), esc(sh["shard"]), esc(sh["scenario"]), esc(sh["seed"])))
    if shard_vids:
        parts.append("<h2>Shard videos</h2><div class=grid>%s</div>" % "".join(shard_vids))

    # failure gallery
    fails = [r for r in rows if not r["success"] and r.get("final_frame")]
    if fails:
        parts.append("<h2>Failures (final frames)</h2>")
        for cat, rs in sorted(group(fails, "category").items()):
            imgs = []
            for r in rs[:MAX_FAILURE_FRAMES]:
                rel = copy_into(results, r["final_frame"], out_dir)
                if rel:
                    imgs.append("<div class=card><img loading=lazy src='%s'><div class=cap>shard %s ep %s, %s, "
                                "closest %s mm, lift %s mm</div></div>" % (
                                    esc(rel), esc(r["shard"]), esc(r["episode"]), esc(r["spot"]),
                                    esc(r.get("best_pos_mm")), esc(r.get("max_lift_mm"))))
            parts.append("<h3>%s (%d)</h3><div class=grid>%s</div>" % (esc(cat), len(rs), "".join(imgs)))

    # sim settings
    parts.append("<h2>Sim settings</h2>")
    prow = next(((sh.get("parity") or {}).get("rows") for sh in shards if (sh.get("parity") or {}).get("rows")), None)
    if prow:
        parts.append("<div class=sub>Checked by the eval against %s</div>" % esc(
            next((sh["parity"].get("reference") for sh in shards if sh.get("parity")), "")))
        parts.append(table(["setting", "training data", "eval", ""], [
            [esc(r["key"]), esc(r["dataset"]), esc(r["eval"]), "<span class=%s>%s</span>" % (r["state"], r["state"])]
            for r in prow]))
    if ds and ds.get("simulation"):
        cmp_rows = sim_compare(ds["simulation"], eval_sim)
        report["sim_compare"] = cmp_rows
        parts.append("<div class=sub>Report dataset %s</div>" % esc(ds["path"]))
        parts.append(table(["setting", "dataset", "eval", ""], [
            [esc(r["key"]), esc(r["dataset"]), esc(r["eval"]), "<span class=%s>%s</span>" % (r["state"], r["state"])]
            for r in cmp_rows]))
    elif eval_sim:
        parts.append(table(["setting", "eval"], [[esc(k), esc(v)] for k, v in sorted(eval_sim.items())]))
    cm = shards[0].get("contact_materials") if shards else None
    if cm:
        eff = cm.get("cube_base_effective") or {}
        parts.append("<div class=sub>Contact materials as PhysX uses them (cube-base effective: %s %s/%s)</div>" % (
            esc(eff.get("mode")), esc(eff.get("static")), esc(eff.get("dynamic"))))
        trs = [[esc(k), esc(v.get("static")), esc(v.get("dynamic")), esc(v.get("combine_modes", v.get("mode")))]
               for k, v in sorted(cm.items()) if isinstance(v, dict)]
        parts.append(table(["body", "static", "dynamic", "combine"], trs))

    if ds:
        report["dataset"] = {k: ds[k] for k in ("path", "ok", "errors", "summary")}
        parts.append("<h2>Training dataset</h2>")
        parts.append(table(["key", "value"], [[esc(k), esc(v)] for k, v in sorted((ds.get("summary") or {}).items())]
                           + [["path", esc(ds["path"])]]))

    parts.append("<h2>Policy settings</h2>")
    parts.append(table(["setting", "value"], [[esc(k), esc(v)] for k, v in sorted(settings.items())]))
    if rows:
        cols = ["shard", "scenario", "seed", "episode", "spot", "category", "steps", "final_pos_mm", "best_pos_mm",
                "max_lift_mm", "explosion_step"]
        parts.append("<h2>Episodes</h2><details><summary>%d episodes</summary>%s</details>" % (
            len(rows), table(cols, [[esc(r.get(c)) for c in cols] for r in rows])))
    parts.append("</body></html>")
    return "".join(parts), report


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--summary", required=True)
    ap.add_argument("--results", default="")
    ap.add_argument("--dataset", default="")
    ap.add_argument("--out", required=True)
    ap.add_argument("--title", default="Policy evaluation")
    a = ap.parse_args(argv)

    spath = a.summary
    if os.path.isdir(spath):
        spath = os.path.join(spath, pai_artifacts.EVAL_SUMMARY)
    v = pai_artifacts.validate_eval_summary(spath)
    if not v.ok:
        print("ERROR: %s" % "; ".join(v.errors), file=sys.stderr)
        return 1
    summary = read_json(spath)
    results = a.results or os.path.join(os.path.dirname(os.path.abspath(spath)), "eval_results")
    if not os.path.isdir(results):
        print("[report] no eval_results at %s: summary-only report" % results, flush=True)
        results = ""
    rows = read_episodes(results)
    shards_doc = read_json(os.path.join(results, "eval_shards.json")) if results else None
    ds = dataset_info(a.dataset)
    if ds and not ds["ok"]:
        print("[report] WARNING: dataset %s: %s" % (a.dataset, "; ".join(ds["errors"])), flush=True)

    os.makedirs(a.out, exist_ok=True)
    page, report = render(summary, rows, shards_doc, ds, a.title, a.out, results)
    with open(os.path.join(a.out, "report.html"), "w", encoding="utf-8") as fh:
        fh.write(page)
    with open(os.path.join(a.out, "report.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1, sort_keys=True, default=str)
    shutil.copyfile(spath, os.path.join(a.out, pai_artifacts.EVAL_SUMMARY))
    if results and os.path.isfile(os.path.join(results, "eval_episodes.csv")):
        shutil.copyfile(os.path.join(results, "eval_episodes.csv"), os.path.join(a.out, "eval_episodes.csv"))
    n_vid = len([r for r in rows if r["success"] and r.get("seat_video")])
    print("[report] %s: %d/%d seated (%s, 95%% CI %s-%s); %d seated videos; outcomes %s" % (
        os.path.join(a.out, "report.html"), summary["successes"], summary["episodes"], pct(summary["success_rate"]),
        pct(summary["ci95"][0]), pct(summary["ci95"][1]), n_vid, summary.get("by_outcome")), flush=True)
    path = os.environ.get("PAI_METRICS_FILE")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("SeatRate %r None\nEpisodes %d Count\nSeatedVideos %d Count\n" % (
                float(summary["success_rate"]), summary["episodes"], n_vid))
    return 0


if __name__ == "__main__":
    sys.exit(main())
