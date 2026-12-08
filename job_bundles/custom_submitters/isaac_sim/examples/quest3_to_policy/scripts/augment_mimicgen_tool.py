#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""augment_mimicgen helpers (stdlib only, no Kit). Ported from the trophy job's aug_tool.py, select_variant.py and
an earlier aggregate_replay.py.

  clip CLIPS_TXT INDEX NUMCLIPS          print line INDEX of clips.txt (exit 2 on a short file or a bad name)
  variants REPLAY_CLIP_DIR               the clip's seated release variants, comma-separated (empty if none)
  summary AUG_CLIP_DIR CLIP              AUG_CLIP_DIR/summary.json: samples planned / replayed / seated
  select-variant --variants-dir D --order a,b --dest DEST
                                         copy the first seated-and-staying variant (else the first) to DEST and
                                         record every variant's result in its verify.json
  mark-skipped --output-dir D --clip C --reason-file F
                                         verify.json for a clip that is not replayed (unusable demo, no plan)
  resume-batch BATCH_FILE OUT_DIR NEW_BATCH
                                         a batch without the entries already verified in OUT_DIR, and without
                                         later profiles of a sample that already seated (in-task GPU-crash retry)
"""

import argparse
import json
import os
import shutil
import sys

PROFILES = ("slow", "blend", "twostage")


def read_json(path):
    with open(path) as f:
        return json.load(f)


def write_json(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f, indent=1, default=str)


def clip(clips_txt, index, num):
    if not os.path.isfile(clips_txt):
        print(f"ERROR: no clips.txt at '{clips_txt}' (the input dataset needs demos/clips.txt)", file=sys.stderr)
        return 2
    with open(clips_txt) as f:
        lines = [ln.strip() for ln in f]
    lines = [ln for ln in lines if ln]
    if index < 1:
        print(f"ERROR: clip index {index} is below 1", file=sys.stderr)
        return 2
    if index > len(lines):  # clip-skip: NumClips is larger than the input: the task skips (prints no name)
        print(f"clips.txt has {len(lines)} clips; NumClips={num} asks for clip {index}: skipping", file=sys.stderr)
        return 0
    name = lines[index - 1]
    if "/" in name or name.startswith(".") or " " in name:
        print(f"ERROR: bad clip name '{name}' on line {index}", file=sys.stderr)
        return 2
    print(name)
    return 0


def variants(replay_dir):
    vj = os.path.join(replay_dir, "verify.json")
    if not os.path.isfile(vj):
        return ""
    r = read_json(vj)
    seated = r.get("seated_variants")
    if seated is None:   # a single-profile replay
        seated = [r.get("release_variant") or "slow"] if (r.get("seated") and r.get("seated_stays")) else []
    return ",".join(v for v in seated if v in PROFILES)


def summary(aug_dir, clip_name):
    os.makedirs(aug_dir, exist_ok=True)
    s = {"source_clip": clip_name}
    sj = os.path.join(aug_dir, "samples.json")
    if os.path.isfile(sj):
        smp = read_json(sj)
        s.update(samples=len(smp["samples"]), planned=smp["planned"], variants=smp["variants"],
                 plan_wall_s=smp["plan_wall_s"])
    rdir = os.path.join(aug_dir, "replay")
    if os.path.isdir(rdir):
        # Count from the per-entry verify.json files: a resumed batch rewrites batch_summary.json.
        seated_samples, n = set(), 0
        for e in sorted(os.listdir(rdir)):
            vj = os.path.join(rdir, e, "verify.json")
            if os.path.isfile(vj):
                n += 1
                r = read_json(vj)
                if r.get("seated") and r.get("seated_stays"):
                    seated_samples.add(e.rsplit("__", 1)[0])
        s.update(episodes_replayed=n, seated_samples=len(seated_samples))
    if s.get("samples"):
        s["yield_seated_per_sample"] = s.get("seated_samples", 0) / s["samples"]
    write_json(os.path.join(aug_dir, "summary.json"), s)
    print(f"[augment] {clip_name}: {json.dumps(s)}")
    return 0


def select_variant(variants_dir, order, dest):
    order = [v for v in order.split(",") if v]
    results = {}
    for v in order:
        f = os.path.join(variants_dir, v, "verify.json")
        if os.path.isfile(f):
            r = read_json(f)
            sf = r.get("seat_final") or {}
            results[v] = dict(seated=bool(r.get("seated")), seated_stays=bool(r.get("seated_stays")),
                              pos_mm=sf.get("pos_mm"), rot_deg=sf.get("rot_deg"), held=r.get("grasp_held_fraction"))
    if not results:
        print(f"select-variant: no verify.json under {variants_dir}", file=sys.stderr)
        return 1
    good = [v for v in order if results.get(v, {}).get("seated") and results[v]["seated_stays"]]
    pick = good[0] if good else next(v for v in order if v in results)
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    shutil.copytree(os.path.join(variants_dir, pick), dest, ignore=shutil.ignore_patterns("_usd"))
    vj = os.path.join(dest, "verify.json")
    r = read_json(vj)
    r.update(release_variant=pick, variants=results, seated_variants=good)
    write_json(vj, r)
    print(f"select-variant: {os.path.basename(dest)} -> {pick}; seated variants {good}; {results}")
    return 0


def mark_skipped(out_dir, clip_name, reason_file):
    reason = ""
    if reason_file and os.path.isfile(reason_file):
        r = read_json(reason_file)
        reason = r.get("reason") or r.get("reasons") or ""
    os.makedirs(os.path.join(out_dir, clip_name), exist_ok=True)
    write_json(os.path.join(out_dir, clip_name, "verify.json"),
               dict(clip=clip_name, seated=False, skipped=True, reason=reason, seat_final=None,
                    grasp_held_fraction=None, max_penetration_mm=None, video_status="disabled"))
    print(f"[replay] {clip_name}: skipped ({reason})")
    return 0


def resume_batch(batch_file, out_dir, new_batch):
    with open(batch_file) as f:
        entries = [ln.strip() for ln in f if ln.strip()]
    done, seated = set(), set()
    for e in entries:
        name = os.path.basename(os.path.normpath(e))
        vj = os.path.join(out_dir, name, "verify.json")
        if os.path.isfile(vj):
            done.add(name)
            r = read_json(vj)
            if r.get("seated") and r.get("seated_stays"):
                seated.add(name.rsplit("__", 1)[0])
    left = [e for e in entries if os.path.basename(os.path.normpath(e)) not in done
            and os.path.basename(os.path.normpath(e)).rsplit("__", 1)[0] not in seated]
    with open(new_batch, "w") as f:
        f.write("".join(e + "\n" for e in left))
    print(f"[resume] {len(done)} of {len(entries)} entries already verified; {len(left)} left")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("clip")
    p.add_argument("clips_txt")
    p.add_argument("index", type=int)
    p.add_argument("num", type=int)
    p = sub.add_parser("variants")
    p.add_argument("replay_dir")
    p = sub.add_parser("summary")
    p.add_argument("aug_dir")
    p.add_argument("clip")
    p = sub.add_parser("select-variant")
    p.add_argument("--variants-dir", required=True)
    p.add_argument("--order", required=True)
    p.add_argument("--dest", required=True)
    p = sub.add_parser("mark-skipped")
    p.add_argument("--output-dir", required=True)
    p.add_argument("--clip", required=True)
    p.add_argument("--reason-file", default="")
    p = sub.add_parser("resume-batch")
    p.add_argument("batch_file")
    p.add_argument("out_dir")
    p.add_argument("new_batch")
    a = ap.parse_args(argv)
    if a.cmd == "clip":
        return clip(a.clips_txt, a.index, a.num)
    if a.cmd == "variants":
        print(variants(a.replay_dir))
        return 0
    if a.cmd == "summary":
        return summary(a.aug_dir, a.clip)
    if a.cmd == "select-variant":
        return select_variant(a.variants_dir, a.order, a.dest)
    if a.cmd == "mark-skipped":
        return mark_skipped(a.output_dir, a.clip, a.reason_file)
    return resume_batch(a.batch_file, a.out_dir, a.new_batch)


if __name__ == "__main__":
    sys.exit(main())
