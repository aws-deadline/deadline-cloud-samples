#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""Join the per-kind DART datasets (datasets/reach, datasets/carry) into the typed `dataset` output.

Each kind is built in its own task (recovery_dart_build_dataset.py), so a timeout in one kind does not lose the
other. This merge copies frames and videos without re-encoding (lerobot.datasets.aggregate, LeRobot 0.4.3), then
writes meta/modality.json, meta/simulation.json (kinds and per-kind episode counts added) and
meta/episode_sources.json (re-indexed, with each episode's kind). A kind with no kept episode is left out; no
kept episode at all is an error (exit 5).

Usage: python recovery_dart_merge.py --kind-dir reach=OUT/datasets/reach --kind-dir carry=OUT/datasets/carry \
           --out OUT/dataset --repo-id local/gr1t2_trophy_dart --summary OUT/recovery_summary.json
"""

import argparse
import json
import os
import shutil
import sys
from pathlib import Path


def read_json(path):
    with open(path) as f:
        return json.load(f)


def write_json(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f, indent=1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--kind-dir", action="append", default=[], metavar="KIND=DIR")
    ap.add_argument("--out", required=True)
    ap.add_argument("--repo-id", required=True)
    ap.add_argument("--summary", required=True)
    a = ap.parse_args()
    parts = []
    for spec in a.kind_dir:
        kind, d = spec.split("=", 1)
        if os.path.isfile(os.path.join(d, "meta", "info.json")):
            parts.append((kind, os.path.abspath(d), read_json(os.path.join(d, "meta", "info.json"))))
        else:
            print(f"[merge] {kind}: no dataset (kind off, or no kept episode)")
    out = os.path.abspath(a.out)
    shutil.rmtree(out, ignore_errors=True)
    if not parts:
        print("[merge] ERROR: no DART episode kept in any kind", file=sys.stderr)
        write_json(a.summary, dict(episodes=0, kinds={}))
        return 5
    if len(parts) == 1:
        shutil.copytree(parts[0][1], out)
    else:
        from lerobot.datasets.aggregate import aggregate_datasets
        aggregate_datasets(repo_ids=[f"local/dart_{k}" for k, _d, _i in parts], aggr_repo_id=a.repo_id,
                           roots=[Path(d) for _k, d, _i in parts], aggr_root=Path(out))
    meta = os.path.join(out, "meta")
    first = os.path.join(parts[0][1], "meta")
    shutil.copy2(os.path.join(first, "modality.json"), os.path.join(meta, "modality.json"))
    sim = read_json(os.path.join(first, "simulation.json"))
    episodes, counts = [], {}
    for kind, d, info in parts:
        counts[kind] = dict(episodes=int(info["total_episodes"]), frames=int(info["total_frames"]))
        for ep in read_json(os.path.join(d, "meta", "episode_sources.json")):
            episodes.append(dict(ep, kind=kind, kind_episode_index=ep["episode_index"], episode_index=len(episodes)))
    sim["dart_kinds"] = counts
    write_json(os.path.join(meta, "simulation.json"), sim)
    write_json(os.path.join(meta, "episode_sources.json"), episodes)
    info = read_json(os.path.join(meta, "info.json"))
    if int(info["total_episodes"]) != len(episodes):
        print(f"[merge] ERROR: {info['total_episodes']} episodes in info.json, {len(episodes)} in the sources",
              file=sys.stderr)
        return 4
    summ = dict(repo_id=a.repo_id, root=out, episodes=len(episodes), frames=int(info["total_frames"]), kinds=counts)
    write_json(a.summary, summ)
    with open(os.environ.get("PAI_METRICS_FILE", os.devnull), "a") as f:
        f.write(f"Episodes {len(episodes)} Count\n")
        for kind, c in counts.items():
            f.write(f"Episodes_{kind} {c['episodes']} Count\n")
    print(f"[merge] {json.dumps(summ)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
