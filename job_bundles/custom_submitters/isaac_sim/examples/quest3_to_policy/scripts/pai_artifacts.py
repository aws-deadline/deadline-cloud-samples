#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""Typed workload artifacts: the minimal schemas, as code, in one place.

The step harness (``run_step.sh``) runs it on the worker to check every input and output
against these schemas. Stdlib only, Python
3.9 compatible: it must run on any image that has a ``python3``.

Types (``ARTIFACT_TYPES``):

``dataset``
    A LeRobot v3 dataset directory. ``meta/info.json`` must exist with
    ``codebase_version`` ``v3.*``, ``fps`` > 0, a non-empty ``features`` mapping
    (each feature a mapping with a ``dtype``), and integer ``total_episodes`` and
    ``total_frames`` >= 0.
``checkpoint``
    A directory holding ``checkpoint.json``:
    ``{kind, base_model_id, base_revision, created_by_job, files[]}``. ``kind`` is
    the policy family (``act``, ``gr00t``, ...); ``files`` are paths relative to the
    directory and must all exist.
``eval_summary``
    ``eval_summary.json`` (a file, or a directory holding one):
    ``{episodes, successes, success_rate, ci95: [lo, hi], seeds[], by_outcome{},
    policy{checkpoint, settings{}}, scenario_set}``.
``files``
    Free-form: a file, or a non-empty directory.

CLI (exit 0 valid / done, 1 invalid, 64 usage)::

    pai_artifacts.py validate TYPE PATH [--json]
    pai_artifacts.py checkpoint-manifest DIR --kind KIND [--base-model-id ID] [--base-revision REV]
    pai_artifacts.py eval-summary OUT --episodes N --successes N [--seed S ...]
        [--outcome NAME=COUNT ...] [--checkpoint C] [--setting K=V ...] [--scenario-set NAME]
    pai_artifacts.py dummy-dataset DIR [--episodes N] [--frames-per-episode N] [--fps N] [--task TEXT]
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys

ARTIFACT_TYPES = ("dataset", "checkpoint", "eval_summary", "files")

#: The file that marks an artifact's root, used to find artifacts in a job's
#: outputs without knowing their path. ``files`` has none.
MARKERS = {
    "dataset": "meta/info.json",
    "checkpoint": "checkpoint.json",
    "eval_summary": "eval_summary.json",
}

CHECKPOINT_MANIFEST = "checkpoint.json"
EVAL_SUMMARY = "eval_summary.json"
DATASET_INFO = os.path.join("meta", "info.json")


class Validation(object):
    """``errors`` make an artifact invalid; ``warnings`` do not. ``summary`` is a
    small dict worth showing (episode counts, success rate)."""

    def __init__(self, artifact_type, path):
        self.type = artifact_type
        self.path = path
        self.errors = []
        self.warnings = []
        self.summary = {}

    @property
    def ok(self):
        return not self.errors

    def to_dict(self):
        return {
            "type": self.type,
            "path": self.path,
            "ok": self.ok,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "summary": dict(self.summary),
        }


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _read_json(path, out):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except OSError as exc:
        out.errors.append("cannot read %s: %s" % (path, exc))
    except ValueError as exc:
        out.errors.append("%s is not valid JSON: %s" % (path, exc))
    return None


# ------------------------------------------------------------------ dataset --


def validate_dataset(path):
    out = Validation("dataset", path)
    info_path = os.path.join(path, DATASET_INFO)
    if not os.path.isdir(path):
        out.errors.append("dataset directory not found: %s" % path)
        return out
    if not os.path.isfile(info_path):
        out.errors.append("not a LeRobot dataset: %s has no meta/info.json" % path)
        return out
    info = _read_json(info_path, out)
    if info is None:
        return out
    if not isinstance(info, dict):
        out.errors.append("meta/info.json must be a JSON object")
        return out
    version = info.get("codebase_version")
    if not isinstance(version, str) or not version.startswith("v3"):
        out.errors.append(
            "meta/info.json codebase_version is %r; LeRobot v3 (v3.0) is required" % (version,)
        )
    fps = info.get("fps")
    if not _is_num(fps) or fps <= 0:
        out.errors.append("meta/info.json fps must be a positive number, not %r" % (fps,))
    features = info.get("features")
    if not isinstance(features, dict) or not features:
        out.errors.append("meta/info.json features must be a non-empty mapping")
    else:
        for name, spec in sorted(features.items()):
            if not isinstance(spec, dict) or not isinstance(spec.get("dtype"), str):
                out.errors.append("meta/info.json feature %r needs a dtype" % name)
    for key in ("total_episodes", "total_frames"):
        value = info.get(key)
        if not _is_int(value) or value < 0:
            out.errors.append("meta/info.json %s must be an integer >= 0, not %r" % (key, value))
    if out.ok:
        if info["total_episodes"] == 0:
            out.warnings.append("the dataset has no episodes")
        if not os.path.isdir(os.path.join(path, "data")):
            out.warnings.append("no data/ directory next to meta/")
        out.summary = {
            "codebase_version": version,
            "fps": fps,
            "total_episodes": info["total_episodes"],
            "total_frames": info["total_frames"],
            "features": sorted(features),
        }
    return out


def write_dummy_dataset(path, episodes=1, frames_per_episode=10, fps=30, task="dummy task", extra_info=None):
    """A LeRobot v3 ``meta/info.json`` plus a JSON-lines frame table.

    Passes :func:`validate_dataset`, but the frames are JSON, not parquet: this is
    for reference bundles and tests, not for training.
    """
    os.makedirs(os.path.join(path, "meta"), exist_ok=True)
    os.makedirs(os.path.join(path, "data", "chunk-000"), exist_ok=True)
    frames = episodes * frames_per_episode
    info = {
        "codebase_version": "v3.0",
        "robot_type": "dummy",
        "fps": fps,
        "total_episodes": episodes,
        "total_frames": frames,
        "total_tasks": 1,
        "chunks_size": 1000,
        "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.jsonl",
        "features": {
            "observation.state": {"dtype": "float32", "shape": [1], "names": ["x"]},
            "action": {"dtype": "float32", "shape": [1], "names": ["x"]},
            "timestamp": {"dtype": "float32", "shape": [1], "names": None},
            "episode_index": {"dtype": "int64", "shape": [1], "names": None},
            "frame_index": {"dtype": "int64", "shape": [1], "names": None},
        },
    }
    info.update(extra_info or {})
    with open(os.path.join(path, DATASET_INFO), "w", encoding="utf-8") as handle:
        json.dump(info, handle, indent=2, sort_keys=True)
    with open(os.path.join(path, "meta", "tasks.jsonl"), "w", encoding="utf-8") as handle:
        handle.write(json.dumps({"task_index": 0, "task": task}) + "\n")
    with open(os.path.join(path, "data", "chunk-000", "file-000.jsonl"), "w", encoding="utf-8") as handle:
        for ep in range(episodes):
            for i in range(frames_per_episode):
                row = {
                    "episode_index": ep,
                    "frame_index": i,
                    "timestamp": i / float(fps),
                    "observation.state": [float(i)],
                    "action": [float(i + 1)],
                }
                handle.write(json.dumps(row) + "\n")
    return path


# --------------------------------------------------------------- checkpoint --


def validate_checkpoint(path):
    out = Validation("checkpoint", path)
    if not os.path.isdir(path):
        out.errors.append("checkpoint directory not found: %s" % path)
        return out
    manifest_path = os.path.join(path, CHECKPOINT_MANIFEST)
    if not os.path.isfile(manifest_path):
        out.errors.append("not a checkpoint: %s has no %s" % (path, CHECKPOINT_MANIFEST))
        return out
    data = _read_json(manifest_path, out)
    if data is None:
        return out
    if not isinstance(data, dict):
        out.errors.append("%s must be a JSON object" % CHECKPOINT_MANIFEST)
        return out
    if not isinstance(data.get("kind"), str) or not data.get("kind"):
        out.errors.append("%s kind must be a non-empty string (the policy family)" % CHECKPOINT_MANIFEST)
    for key in ("base_model_id", "base_revision", "created_by_job"):
        if key not in data:
            out.errors.append("%s needs %s (null when not applicable)" % (CHECKPOINT_MANIFEST, key))
        elif data[key] is not None and not isinstance(data[key], str):
            out.errors.append("%s %s must be a string or null" % (CHECKPOINT_MANIFEST, key))
    files = data.get("files")
    if not isinstance(files, list) or not files or not all(isinstance(f, str) for f in files):
        out.errors.append("%s files must be a non-empty list of relative paths" % CHECKPOINT_MANIFEST)
    else:
        for rel in files:
            if os.path.isabs(rel) or rel.startswith(".."):
                out.errors.append("%s files entry %r must be relative to the checkpoint" % (CHECKPOINT_MANIFEST, rel))
            elif not os.path.exists(os.path.join(path, rel)):
                out.errors.append("%s lists %r, which does not exist" % (CHECKPOINT_MANIFEST, rel))
    if out.ok:
        out.summary = {
            "kind": data["kind"],
            "base_model_id": data.get("base_model_id"),
            "files": len(files),
        }
    return out


def write_checkpoint_manifest(path, kind, base_model_id=None, base_revision=None, created_by_job=None, files=None):
    """Write ``checkpoint.json`` for the files already in ``path``.

    ``files`` defaults to every file under ``path`` except the manifest itself;
    ``created_by_job`` defaults to the worker's ``DEADLINE_JOB_ID``.
    """
    if files is None:
        files = []
        for root, _dirs, names in os.walk(path):
            for name in names:
                rel = os.path.relpath(os.path.join(root, name), path).replace(os.sep, "/")
                if rel != CHECKPOINT_MANIFEST:
                    files.append(rel)
        files.sort()
    data = {
        "kind": kind,
        "base_model_id": base_model_id or None,
        "base_revision": base_revision or None,
        "created_by_job": created_by_job or os.environ.get("DEADLINE_JOB_ID") or None,
        "files": list(files),
    }
    with open(os.path.join(path, CHECKPOINT_MANIFEST), "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
    return data


# -------------------------------------------------------------- eval summary --


def wilson_ci95(successes, episodes):
    """The 95% Wilson score interval for ``successes`` of ``episodes``."""
    if episodes <= 0:
        return [0.0, 1.0]
    z = 1.959963984540054
    p = successes / float(episodes)
    denom = 1 + z * z / episodes
    centre = (p + z * z / (2 * episodes)) / denom
    half = z * math.sqrt(p * (1 - p) / episodes + z * z / (4 * episodes * episodes)) / denom
    return [max(0.0, centre - half), min(1.0, centre + half)]


def make_eval_summary(episodes, successes, seeds=(), by_outcome=None, checkpoint="", settings=None, scenario_set=""):
    return {
        "episodes": int(episodes),
        "successes": int(successes),
        "success_rate": (successes / float(episodes)) if episodes else 0.0,
        "ci95": wilson_ci95(successes, episodes),
        "seeds": [int(s) for s in seeds],
        "by_outcome": dict(by_outcome or {}),
        "policy": {"checkpoint": checkpoint or "", "settings": dict(settings or {})},
        "scenario_set": scenario_set or "",
    }


def validate_eval_summary(path):
    out = Validation("eval_summary", path)
    if os.path.isdir(path):
        path = os.path.join(path, EVAL_SUMMARY)
        out.path = path
    if not os.path.isfile(path):
        out.errors.append("eval summary not found: %s" % path)
        return out
    data = _read_json(path, out)
    if data is None:
        return out
    if not isinstance(data, dict):
        out.errors.append("eval summary must be a JSON object")
        return out
    episodes, successes = data.get("episodes"), data.get("successes")
    if not _is_int(episodes) or episodes < 0:
        out.errors.append("episodes must be an integer >= 0, not %r" % (episodes,))
    if not _is_int(successes) or successes < 0:
        out.errors.append("successes must be an integer >= 0, not %r" % (successes,))
    elif _is_int(episodes) and successes > episodes:
        out.errors.append("successes (%d) exceed episodes (%d)" % (successes, episodes))
    rate = data.get("success_rate")
    if not _is_num(rate) or not 0.0 <= rate <= 1.0:
        out.errors.append("success_rate must be a number in [0, 1], not %r" % (rate,))
    elif out.ok and episodes and abs(rate - successes / float(episodes)) > 1e-6:
        out.errors.append("success_rate %r is not successes / episodes" % (rate,))
    ci = data.get("ci95")
    if not (isinstance(ci, list) and len(ci) == 2 and all(_is_num(x) for x in ci)):
        out.errors.append("ci95 must be [lo, hi]")
    elif not 0.0 <= ci[0] <= ci[1] <= 1.0:
        out.errors.append("ci95 must satisfy 0 <= lo <= hi <= 1, not %r" % (ci,))
    elif _is_num(rate) and not ci[0] - 1e-9 <= rate <= ci[1] + 1e-9:
        out.errors.append("ci95 %r does not contain success_rate %r" % (ci, rate))
    seeds = data.get("seeds")
    if not isinstance(seeds, list) or not all(_is_int(s) for s in seeds):
        out.errors.append("seeds must be a list of integers")
    by_outcome = data.get("by_outcome")
    if not isinstance(by_outcome, dict) or not all(_is_int(v) and v >= 0 for v in by_outcome.values()):
        out.errors.append("by_outcome must map outcome names to counts")
    elif _is_int(episodes) and by_outcome and sum(by_outcome.values()) != episodes:
        out.warnings.append(
            "by_outcome counts sum to %d, not episodes (%d)" % (sum(by_outcome.values()), episodes)
        )
    policy = data.get("policy")
    if not isinstance(policy, dict) or not isinstance(policy.get("checkpoint"), str) \
            or not isinstance(policy.get("settings"), dict):
        out.errors.append("policy must be {checkpoint: str, settings: {}}")
    if not isinstance(data.get("scenario_set"), str):
        out.errors.append("scenario_set must be a string")
    if out.ok:
        out.summary = {"episodes": episodes, "successes": successes, "success_rate": rate, "ci95": ci}
    return out


# -------------------------------------------------------------------- files --


def validate_files(path):
    out = Validation("files", path)
    if os.path.isfile(path):
        return out
    if not os.path.isdir(path):
        out.errors.append("not found: %s" % path)
    elif not any(files for _root, _dirs, files in os.walk(path)):
        out.errors.append("directory holds no files: %s" % path)
    return out


VALIDATORS = {
    "dataset": validate_dataset,
    "checkpoint": validate_checkpoint,
    "eval_summary": validate_eval_summary,
    "files": validate_files,
}


def validate(artifact_type, path):
    if artifact_type not in VALIDATORS:
        raise ValueError(
            "unknown artifact type %r; expected one of %s" % (artifact_type, ", ".join(ARTIFACT_TYPES))
        )
    return VALIDATORS[artifact_type](path)


# ---------------------------------------------------------------------- CLI --


def _pairs(items, what):
    out = {}
    for item in items or ():
        if "=" not in item:
            raise SystemExit("pai_artifacts: %s must be NAME=VALUE, got %r" % (what, item))
        key, value = item.split("=", 1)
        out[key] = value
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(prog="pai_artifacts.py", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("validate", help="Validate an artifact.")
    p.add_argument("type", choices=ARTIFACT_TYPES)
    p.add_argument("path")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("checkpoint-manifest", help="Write checkpoint.json for a directory.")
    p.add_argument("path")
    p.add_argument("--kind", required=True)
    p.add_argument("--base-model-id", default="")
    p.add_argument("--base-revision", default="")

    p = sub.add_parser("eval-summary", help="Write eval_summary.json (Wilson 95% CI).")
    p.add_argument("out")
    p.add_argument("--episodes", type=int, required=True)
    p.add_argument("--successes", type=int, required=True)
    p.add_argument("--seed", type=int, action="append", default=[])
    p.add_argument("--outcome", action="append", default=[])
    p.add_argument("--checkpoint", default="")
    p.add_argument("--setting", action="append", default=[])
    p.add_argument("--scenario-set", default="")

    p = sub.add_parser("dummy-dataset", help="Write a tiny LeRobot v3 dataset (JSON frames).")
    p.add_argument("path")
    p.add_argument("--episodes", type=int, default=1)
    p.add_argument("--frames-per-episode", type=int, default=10)
    p.add_argument("--fps", type=int, default=30)
    p.add_argument("--task", default="dummy task")

    args = parser.parse_args(argv)
    if args.command == "validate":
        result = validate(args.type, args.path)
        if args.json:
            print(json.dumps(result.to_dict(), sort_keys=True))
        else:
            for err in result.errors:
                print("ERROR: %s" % err, file=sys.stderr)
            for warn in result.warnings:
                print("WARNING: %s" % warn, file=sys.stderr)
            if result.ok:
                print("valid %s: %s %s" % (args.type, result.path, json.dumps(result.summary, sort_keys=True)))
        return 0 if result.ok else 1
    if args.command == "checkpoint-manifest":
        write_checkpoint_manifest(args.path, args.kind, args.base_model_id, args.base_revision)
        return 0 if validate_checkpoint(args.path).ok else 1
    if args.command == "eval-summary":
        outcomes = dict((k, int(v)) for k, v in _pairs(args.outcome, "--outcome").items())
        summary = make_eval_summary(
            args.episodes,
            args.successes,
            args.seed,
            outcomes,
            args.checkpoint,
            _pairs(args.setting, "--setting"),
            args.scenario_set,
        )
        out = os.path.join(args.out, EVAL_SUMMARY) if os.path.isdir(args.out) else args.out
        with open(out, "w", encoding="utf-8") as handle:
            json.dump(summary, handle, indent=2, sort_keys=True)
        return 0 if validate_eval_summary(out).ok else 1
    if args.command == "dummy-dataset":
        write_dummy_dataset(args.path, args.episodes, args.frames_per_episode, args.fps, args.task)
        return 0 if validate_dataset(args.path).ok else 1
    parser.print_help()
    return 64


if __name__ == "__main__":
    sys.exit(main())
