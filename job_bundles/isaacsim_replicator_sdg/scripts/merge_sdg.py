"""Merge every shard's frames into one flat dataset, and verify the result.

Each Generate task writes into its own ``sdg/sdgNN/`` directory, because
BasicWriter restarts its frame counter at 0 for every writer instance and all N
shards would otherwise write ``rgb_0000.png`` into the same place. This step
renumbers them.

``collate()`` groups BasicWriter's flat output by the trailing ``_NNNN`` index,
copies every annotator's file for a frame under one new global index, and writes
the result to ``sdg/dataset/``. It emits no COCO ``instances.json``; the
per-frame boxes stay as BasicWriter wrote them, as ``.npy`` plus a label JSON.

The job fails here when a shard is missing, when a shard reported fewer frames
than it was asked for, when fewer frames were collated than expected, or when
any two frames have byte-identical rgb images or 2D boxes. An incomplete dataset that reports success is worse than no dataset.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
from pathlib import Path


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output-dir", required=True)
    p.add_argument("--expected-frames", type=int, required=True)
    p.add_argument("--expected-shards", type=int, required=True)
    return p.parse_args()


def load_shards(sdg_dir: Path, expected_shards: int):
    found, missing = [], []
    for i in range(1, expected_shards + 1):
        path = sdg_dir / "sdg{:02d}.json".format(i)
        if path.is_file():
            try:
                found.append(json.loads(path.read_text()))
            except json.JSONDecodeError as exc:
                missing.append("sdg{:02d} (corrupt: {})".format(i, exc))
        else:
            missing.append("sdg{:02d} (absent)".format(i))
    return found, missing


FRAME_SUFFIX = re.compile(r"^(?P<prefix>.+?)_(?P<index>\d+)$")


def collate(sdg_dir: Path, shards):
    """Renumber each shard's BasicWriter output into one flat dataset.

    BasicWriter writes FLAT into its output_dir and restarts its frame counter at
    0 per writer instance, e.g.

        sdg/sdg01/rgb_0000.png
        sdg/sdg01/bounding_box_2d_tight_0000.npy
        sdg/sdg01/bounding_box_2d_tight_labels_0000.json
        sdg/sdg01/semantic_segmentation_0000.png

    There are no per-annotator subdirectories. So each shard gets its own
    directory and this step renumbers every file into `sdg/dataset/` with a
    single global index, keeping each annotator's prefix intact.
    """
    dataset = sdg_dir / "dataset"
    # Cleared first: OutputDir is INOUT, so a previous run's downloaded dataset
    # can be uploaded with this job, and its extra frames would survive here.
    shutil.rmtree(dataset, ignore_errors=True)
    dataset.mkdir(parents=True)
    global_index = 0
    per_prefix = {}

    for shard in sorted(shards, key=lambda x: str(x.get("shard"))):
        shard_dir = sdg_dir / str(shard.get("shard_dir") or shard.get("shard"))
        if not shard_dir.is_dir():
            print("WARNING: shard dir missing: {}".format(shard_dir), file=sys.stderr)
            continue

        # Group every file by the frame index in its trailing _NNNN suffix.
        frames = {}
        for src in sorted(shard_dir.rglob("*")):
            if not src.is_file():
                continue
            m = FRAME_SUFFIX.match(src.stem)
            if not m:
                continue
            frames.setdefault(int(m.group("index")), []).append((m.group("prefix"), src))

        for local_index in sorted(frames):
            for prefix, src in sorted(frames[local_index]):
                dst = dataset / "{}_{:06d}{}".format(prefix, global_index, src.suffix)
                shutil.copy2(src, dst)
                per_prefix[prefix] = per_prefix.get(prefix, 0) + 1
            global_index += 1

    return global_index, per_prefix


def duplicate_images(dataset: Path):
    """Name every frame whose rgb image or 2D boxes repeat an earlier frame's.

    Every frame is a fresh randomization, so a repeat means captures wrote the
    same scene state, which is what a capture racing the first render produces.
    Boxes are the stronger check, because temporal anti-aliasing can make two
    renders of one scene differ by a few pixels.
    """
    distinct, duplicates = {}, []
    for pattern in ("rgb_*.png", "bounding_box_2d_tight_[0-9]*.npy"):
        seen = {}
        for path in sorted(dataset.glob(pattern)):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest in seen:
                duplicates.append("{} == {}".format(path.name, seen[digest]))
            else:
                seen[digest] = path.name
        if pattern.startswith("rgb"):
            distinct = seen
    return distinct, duplicates


def main() -> int:
    args = parse_args()
    out_root = Path(args.output_dir)
    sdg_dir = out_root / "sdg"
    if not sdg_dir.is_dir():
        print("FAIL: {} does not exist - did any Generate task run?".format(sdg_dir),
              file=sys.stderr)
        return 1

    shards, missing = load_shards(sdg_dir, args.expected_shards)
    total = sum(int(s.get("frames", 0)) for s in shards)

    print("")
    print("  shard   frames   seed      boot(s)  warm-up(s)  capture(s)  cache")
    print("  " + "-" * 62)
    for s in sorted(shards, key=lambda x: str(x.get("shard"))):
        print("  {:<7} {:>6}   {:<9} {:>7}  {:>10}  {:>6}  {}".format(
            s.get("shard", "?"), s.get("frames", 0), s.get("seed", "?"),
            s.get("kit_boot_seconds", "?"), s.get("warm_up_seconds", "?"),
            s.get("capture_seconds", "?"), s.get("shader_cache", "?")))
    print("  " + "-" * 62)
    print("  {:<7} {:>6}".format("TOTAL", total))
    print("")

    frames_written, per_annotator = collate(sdg_dir, shards)
    print("collated {} frames into sdg/dataset".format(frames_written))
    for prefix, n in sorted(per_annotator.items()):
        print("   {:<34} {} files".format(prefix, n))
    print("")

    distinct, duplicates = duplicate_images(sdg_dir / "dataset")
    summary = {
        "expected_frames": args.expected_frames,
        "expected_shards": args.expected_shards,
        "shards_reported": len(shards),
        "shards_missing": missing,
        "frames_reported": total,
        "frames_collated": frames_written,
        "files_per_prefix": per_annotator,
        "distinct_rgb_frames": len(distinct),
        "duplicate_frames": duplicates,
        "cold_shards": sum(1 for s_ in shards if s_.get("shader_cache") == "cold"),
        "warm_shards": sum(1 for s_ in shards if s_.get("shader_cache") == "warm"),
    }
    (out_root / "sdg_summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print("wrote {}".format(out_root / "sdg_summary.json"))

    # Fail loudly. An earlier version guarded this with `if rgb_count and ...`,
    # which short-circuited at zero: the job went green having produced no images
    # at all. Never make a count check conditional on the count being non-zero.
    problems = []
    if missing:
        problems.append("missing shards: {}".format(missing))
    if total != args.expected_frames:
        problems.append("frames reported {} != expected {}".format(total, args.expected_frames))
    if frames_written == 0:
        problems.append("NO image files were produced - the writer wrote nothing")
    elif frames_written != args.expected_frames:
        problems.append("collated {} frames != expected {}".format(
            frames_written, args.expected_frames))
    if duplicates:
        problems.append("{} frame(s) repeat an earlier frame: {}".format(
            len(duplicates), duplicates[:10]))
    if problems:
        for prob in problems:
            print("FAIL: {}".format(prob), file=sys.stderr)
        return 1

    print("MERGE OK: {} distinct frames across {} shards".format(frames_written, len(shards)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
