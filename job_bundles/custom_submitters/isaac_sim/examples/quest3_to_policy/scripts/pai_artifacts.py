#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""Typed workload artifacts: the minimal schemas, as code, in one place.

The step harness (``run_step.sh``) runs it on the worker to check every input and output
against these schemas. Stdlib only, Python 3.9 compatible.

Types (``ARTIFACT_TYPES``):

``dataset``
    A LeRobot v3 dataset directory. ``meta/info.json`` must exist with
    ``codebase_version`` ``v3.*``, ``fps`` > 0, a non-empty ``features`` mapping
    (each feature a mapping with a ``dtype``), and integer ``total_episodes`` and
    ``total_frames`` >= 0.
``checkpoint``
    A directory holding ``checkpoint.json``:
    ``{kind, base_model_id, base_revision, created_by_job, files[]}``. ``kind`` is
    the policy family (for example ``gr00t``); ``files`` are paths relative to the
    directory and must all exist.
``eval_summary``
    ``eval_summary.json`` (a file, or a directory holding one):
    ``{episodes, successes, success_rate, ci95: [lo, hi], seeds[], by_outcome{},
    policy{checkpoint, settings{}}, scenario_set}``.
``files``
    Free-form: a file, or a non-empty directory.

CLI (exit 0 valid, 1 invalid, 64 usage)::

    pai_artifacts.py validate TYPE PATH
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys

ARTIFACT_TYPES = ("dataset", "checkpoint", "eval_summary", "files")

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


def main(argv=None):
    parser = argparse.ArgumentParser(prog="pai_artifacts.py", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("validate", help="Validate an artifact.")
    p.add_argument("type", choices=ARTIFACT_TYPES)
    p.add_argument("path")

    args = parser.parse_args(argv)
    if args.command == "validate":
        result = validate(args.type, args.path)
        for err in result.errors:
            print("ERROR: %s" % err, file=sys.stderr)
        for warn in result.warnings:
            print("WARNING: %s" % warn, file=sys.stderr)
        if result.ok:
            print("valid %s: %s %s" % (args.type, result.path, json.dumps(result.summary, sort_keys=True)))
        return 0 if result.ok else 1
    parser.print_help()
    return 64


if __name__ == "__main__":
    sys.exit(main())
