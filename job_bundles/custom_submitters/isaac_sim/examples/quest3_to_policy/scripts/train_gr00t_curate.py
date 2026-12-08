#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""train_gr00t step 1 (Curate): validate and convert 1-N LeRobot v3.0 datasets for Isaac-GR00T, then merge them.

  train_gr00t_curate.py --datasets-file LIST --out-dir OUT/prepared [--trim-still-keep N] [--trim-start N]
                        [--no-stats]

Each line of LIST is one dataset. Each goes through train_gr00t_prepare.py on its own (validation against the GR1
layout, frame-exact v2.1 conversion, adaptive still-frame trim, GR00T stats, an Isaac-GR00T loader check) into
OUT/prepared/dataset_NN_v2. The merge: every prepared dataset becomes one entry of a single
Isaac-GR00T dataset mixture (same embodiment, mix ratio 1.0, sampled by length), listed in
OUT/prepared/datasets.txt as names relative to OUT/prepared, because the Fine-tune step sees OutputDir under a
different session path. OUT/prepared/curate_report.json sums episodes and frames across the inputs.

Exit 2 when any dataset is invalid, so no GPU is spent on it.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))


def log(msg):
    print(f"[curate] {msg}", flush=True)


def read_list(path):
    with open(path, encoding="utf-8") as fh:
        return [ln.strip() for ln in fh if ln.strip()]


def metric(name, value, unit="None"):
    path = os.environ.get("PAI_METRICS_FILE")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{name} {value} {unit}\n")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--datasets-file", required=True, help="One LeRobot v3.0 dataset dir per line.")
    ap.add_argument("--out-dir", required=True, help="OutputDir/prepared (replaced entries only).")
    ap.add_argument("--trim-still-keep", type=int, default=1)
    ap.add_argument("--trim-start", type=int, default=0)
    ap.add_argument("--no-stats", action="store_true", help="Skip GR00T stats and the loader check (tests only).")
    a = ap.parse_args(argv)

    sources = read_list(a.datasets_file)
    if not sources:
        log("ERROR: no datasets given")
        return 2
    out = os.path.abspath(a.out_dir)
    os.makedirs(out, exist_ok=True)
    t0 = time.time()
    rows, names, failed = [], [], []
    for i, src in enumerate(sources, start=1):
        name = f"dataset_{i:02d}_v2"
        report = os.path.join(out, "reports", f"dataset_{i:02d}", "prepare_report.json")
        cmd = [sys.executable, os.path.join(HERE, "train_gr00t_prepare.py"), "--dataset-dir", src,
               "--out", os.path.join(out, name), "--report", report,
               "--trim-start", str(a.trim_start), "--trim-still-keep", str(a.trim_still_keep)]
        if a.no_stats:
            cmd.append("--no-stats")
        log(f"[{i}/{len(sources)}] {src} -> {name}")
        rc = subprocess.call(cmd)
        rep = {}
        if os.path.isfile(report):
            with open(report, encoding="utf-8") as fh:
                rep = json.load(fh)
        row = dict(index=i, source=src, prepared=name, status=rep.get("status", "failed"), exit_code=rc,
                   episodes=rep.get("episodes"), frames=rep.get("frames"),
                   frames_after_trim=rep.get("frames_after_trim"), tasks=rep.get("tasks"),
                   report=os.path.relpath(report, out), error=rep.get("error"))
        rows.append(row)
        if rc == 0 and row["status"] == "ok":
            names.append(name)
        else:
            failed.append(src)
            log(f"INVALID: {src}: {row['error'] or 'exit %d' % rc}")

    ok = not failed
    summary = dict(
        status="ok" if ok else "failed", datasets=rows, merged=names,
        merge="one Isaac-GR00T dataset mixture over every prepared dataset (mix ratio 1.0, sampled by length)",
        total_episodes=sum(r["episodes"] or 0 for r in rows),
        total_frames=sum(r["frames"] or 0 for r in rows),
        total_frames_after_trim=sum(r["frames_after_trim"] or 0 for r in rows),
        trim_still_keep=a.trim_still_keep, trim_start=a.trim_start, stats=not a.no_stats,
        wall_s=round(time.time() - t0, 1),
    )
    with open(os.path.join(out, "curate_report.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=1)
    if not ok:
        log(f"{len(failed)} of {len(sources)} datasets invalid: nothing merged")
        return 2
    with open(os.path.join(out, "datasets.txt"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(names) + "\n")
    metric("Datasets", len(names), "Count")
    metric("Episodes", summary["total_episodes"], "Count")
    metric("FramesAfterTrim", summary["total_frames_after_trim"], "Count")
    log(f"merged {len(names)} datasets: {summary['total_episodes']} episodes, "
        f"{summary['total_frames_after_trim']} frames after trim -> {out}/datasets.txt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
