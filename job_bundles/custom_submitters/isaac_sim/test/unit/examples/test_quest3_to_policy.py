# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""examples/quest3_to_policy: template structure, quick-run defaults, the license gates (they must
fail closed), the Hugging Face token environment, the synthetic sample takes through the annotate
rules, and a scan for identifiers that don't belong in a public sample."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

EXAMPLES = Path(__file__).resolve().parents[3] / "examples"
BUNDLE = EXAMPLES / "quest3_to_policy"
SCRIPTS = BUNDLE / "scripts"

yaml = pytest.importorskip("yaml")

OMNI_PARAM = "AcceptNvidiaOmniverseLicense"
GR00T_PARAM = "AcceptNvidiaGr00tModelLicense"
#: Commands that start Isaac Sim (Omniverse Kit) on the worker.
KIT_COMMANDS = ("kit_run.sh", "evaluate_gr00t_task.sh")
#: Commands that download or load the GR00T weights.
GR00T_COMMANDS = ("gr00t_fetch_model ", "train_gr00t_train.py", "evaluate_gr00t_task.sh")
GATE = 'bash "$PAI_SCRIPT_DIR/require_license.sh" '


@pytest.fixture(scope="module")
def template() -> dict:
    with open(BUNDLE / "template.yaml", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _params(template: dict) -> dict:
    return {p["name"]: p for p in template["parameterDefinitions"]}


def _run_script(step: dict) -> str:
    return next(f["data"] for f in step["script"]["embeddedFiles"] if f["name"] == "Run")


def _steps(template: dict) -> dict:
    return {s["name"]: s for s in template["steps"]}


def test_template_is_valid_openjd(template: dict) -> None:
    model = pytest.importorskip("openjd.model")
    job = model.decode_job_template(
        template=template, supported_extensions=["FEATURE_BUNDLE_1", "REDACTED_ENV_VARS"]
    )
    assert job.name == "Quest 3 capture to evaluated GR00T policy"
    assert len(job.steps) == 16


@pytest.mark.parametrize("name", [OMNI_PARAM, GR00T_PARAM])
def test_licenses_default_to_not_accepted(template: dict, name: str) -> None:
    p = _params(template)[name]
    assert p["type"] == "STRING" and p["default"] == "false"
    assert p["allowedValues"] == ["false", "true"]
    # Nothing in the bundle accepts a license for the user: no preset values, and the license
    # variables come only from the parameter.
    assert not (BUNDLE / "parameter_values.yaml").exists()
    preset = re.compile(
        r"PAI_ACCEPT_NVIDIA_OMNIVERSE_LICENSE[=:]\s*['\"]?true|ACCEPT_EULA=Y\b(?!ES)"
    )
    for path in SCRIPTS.rglob("*"):
        if path.suffix in (".sh", ".py"):
            for line in path.read_text(encoding="utf-8").splitlines():
                if preset.search(line):
                    assert "pai_nvidia_license" in path.read_text() and "export" in line, (
                        path,
                        line,
                    )


def _gated_steps(template: dict, commands: tuple[str, ...], which: str) -> list[str]:
    """Steps that run one of the commands; each must call the gate before the first of them."""
    gated = []
    for name, step in _steps(template).items():
        run = _run_script(step)
        uses = [run.index(c) for c in commands if c in run]
        if not uses:
            assert GATE + which not in run, name
            continue
        assert run.index(GATE + which + "\n") < min(uses), name
        gated.append(name)
    return sorted(gated)


def test_every_kit_step_is_gated(template: dict) -> None:
    assert _gated_steps(template, KIT_COMMANDS, "omniverse") == [
        "augment: Generate Synthetic Data",
        "augment: Validate in Simulation",
        "evaluate: Evaluate Policy in Simulation",
        "recovery: Generate Recovery Data",
    ]
    # The EULA variables come from runtime_env.sh (pai_nvidia_license), never from a step.
    for name, step in _steps(template).items():
        assert "OMNI_KIT_ACCEPT_EULA" not in _run_script(step), name


def test_every_gr00t_step_is_gated(template: dict) -> None:
    assert _gated_steps(template, GR00T_COMMANDS, "gr00t") == [
        "evaluate: Evaluate Policy in Simulation",
        "train: Fine-tune Foundation Model",
    ]


def test_license_choices_reach_the_gate(template: dict) -> None:
    env = next(e for e in template["jobEnvironments"] if e["name"] == "NvidiaLicenseChoice")
    assert env["variables"] == {
        "PAI_ACCEPT_NVIDIA_OMNIVERSE_LICENSE": f"{{{{Param.{OMNI_PARAM}}}}}",
        "PAI_ACCEPT_NVIDIA_GR00T_LICENSE": f"{{{{Param.{GR00T_PARAM}}}}}",
    }


@pytest.mark.parametrize(
    "which,var,param",
    [
        ("omniverse", "PAI_ACCEPT_NVIDIA_OMNIVERSE_LICENSE", OMNI_PARAM),
        ("gr00t", "PAI_ACCEPT_NVIDIA_GR00T_LICENSE", GR00T_PARAM),
    ],
)
@pytest.mark.parametrize(
    "value,code", [("false", 1), ("", 1), ("TRUE", 1), ("yes", 1), (None, 1), ("true", 0)]
)
def test_gates_fail_closed(which: str, var: str, param: str, value: str | None, code: int) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PAI_ACCEPT_NVIDIA_")}
    if value is not None:
        env[var] = value
    r = subprocess.run(
        ["bash", str(SCRIPTS / "require_license.sh"), which],
        capture_output=True, text=True, env=env, check=False,
    )  # fmt: skip
    assert r.returncode == code, r.stderr
    if code:
        assert f"-p {param}=true" in r.stderr
        url = (
            "NVIDIA_Omniverse_License_Agreement"
            if which == "omniverse"
            else "huggingface.co/nvidia/GR00T"
        )
        assert url in r.stderr


def test_fetch_refuses_the_model_without_the_license(tmp_path: Path) -> None:
    for name in ("m", "r", "b", "br"):
        (tmp_path / name).write_text("nvidia/GR00T-N1.7-3B" if name == "m" else "x/y")
    env = {k: v for k, v in os.environ.items() if k != "PAI_ACCEPT_NVIDIA_GR00T_LICENSE"}
    r = subprocess.run(
        [sys.executable, str(SCRIPTS / "gr00t_fetch.py"), "model", "--model-id-file", str(tmp_path / "m"),
         "--revision-file", str(tmp_path / "r"), "--backbone-id-file", str(tmp_path / "b"),
         "--backbone-revision-file", str(tmp_path / "br"), "--out-file", str(tmp_path / "out")],
        capture_output=True, text=True, env=env, check=False,
    )  # fmt: skip
    assert r.returncode == 3 and "AcceptNvidiaGr00tModelLicense" in r.stderr
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    "secret,token",
    [
        ("hf_plain", "hf_plain"),
        ('{"HF_TOKEN": "hf_json"}', "hf_json"),
        ('{"token": "hf_key"}', "hf_key"),
        ('{"anything": "hf_single"}', "hf_single"),
    ],
)
def test_hugging_face_token_environment(
    template: dict, tmp_path: Path, secret: str, token: str
) -> None:
    assert all(e["name"] != "HuggingFaceToken" for e in template["jobEnvironments"])
    scoped = {
        name: next(e for e in step.get("stepEnvironments", []) if e["name"] == "HuggingFaceToken")
        for name, step in _steps(template).items()
        if any(e["name"] == "HuggingFaceToken" for e in step.get("stepEnvironments", []))
    }
    assert sorted(scoped) == [
        "evaluate: Evaluate Policy in Simulation",
        "train: Fine-tune Foundation Model",
    ]
    env_t = scoped["train: Fine-tune Foundation Model"]
    assert scoped["evaluate: Evaluate Policy in Simulation"] == env_t
    files = {f["name"]: f["data"] for f in env_t["script"]["embeddedFiles"]}
    assert files["SecretId"] == "{{Param.HuggingFaceTokenSecret}}"
    secret_id = tmp_path / "secret_id"
    assert env_t["script"]["actions"]["onEnter"]["args"] == [
        "{{Param.JobScriptDir}}/hf_token_env.sh",
        "{{Env.File.SecretId}}",
    ]
    cmd = ["bash", str(SCRIPTS / "hf_token_env.sh"), str(secret_id)]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "aws").write_text(f"#!/bin/sh\ncat <<'EOF'\n{secret}\nEOF\n")
    (bin_dir / "aws").chmod(0o755)
    (bin_dir / "python3").symlink_to(sys.executable)
    env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    secret_id.write_text("")
    r = subprocess.run(cmd, capture_output=True, text=True, env=env, check=False)
    assert r.returncode == 0 and "openjd_redacted_env" not in r.stdout

    secret_id.write_text("arn:aws:secretsmanager:us-west-2:111122223333:secret:hf")
    r = subprocess.run(cmd, capture_output=True, text=True, env=env, check=False)
    assert r.returncode == 0, r.stderr
    lines = [ln for ln in r.stdout.splitlines() if token in ln]
    assert lines == [
        f"openjd_redacted_env: HF_TOKEN={token}"
    ]  # printed once, redacted by the worker
    assert "REDACTED_ENV_VARS" in template["extensions"]
    # The token stays only for the model download.
    fetch = (SCRIPTS / "gr00t_fetch.sh").read_text(encoding="utf-8")
    model = fetch[fetch.index("gr00t_fetch_model() {") :]
    assert (
        model.index('gr00t_fetch.py" model')
        < model.index("unset HF_TOKEN")
        < model.index("WEIGHTS=")
    )


def test_quick_run_defaults(template: dict) -> None:
    p = {k: v.get("default") for k, v in _params(template).items()}
    assert p["annotate_SessionsDir"] == ""  # synthetic takes, no setup
    assert p["NumClips"] <= 8
    assert p["train_MaxSteps"] <= 3000
    assert p["evaluate_NumScenarioShards"] * p["evaluate_NumSeeds"] <= 4
    assert p["augment_AugSamplesPerClip"] <= 4 and p["recovery_DartShards"] <= 4
    assert p["Sim_RenderAA"] == "DLAA"
    assert p["Gr00tModelId"] == "nvidia/GR00T-N1.7-3B"
    assert re.fullmatch(r"[0-9a-f]{40}", p["Gr00tModelRevision"])
    assert re.fullmatch(r"[0-9a-f]{40}", p["IsaacGr00tCommit"])
    assert p["HuggingFaceTokenSecret"] == ""
    assert "isaaclab=3.0" in p["CondaPackages"]
    for rel in (
        p["Sim_SceneDir"],
        p["evaluate_StartPosesFile"],
        p["JobScriptDir"],
    ):
        assert (BUNDLE / rel).exists(), rel


def test_gpu_steps_ask_for_64_gib(template: dict) -> None:
    for name, step in _steps(template).items():
        amounts = {a["name"]: a for a in step["hostRequirements"]["amounts"]}
        if "amount.worker.gpu" in amounts:
            assert amounts["amount.worker.memory"]["min"] >= 65536, name


def test_steps_depend_on_every_producer_they_read(template: dict) -> None:
    """dependsOn is a step's download list, and it covers direct dependencies only."""
    producers = {
        "/sample_sessions": "annotate: Make Sample Sessions",
        "/robot_kit": "robot: Prepare Robot Kit",
        "/annotate/dataset": "annotate: Check Data Quality",
        "/augment/dataset": "augment: Assemble Training Dataset",
        "/recovery/dataset": "recovery: Merge Recovery Dataset",
        "/train/checkpoint": "train: Fine-tune Foundation Model",
        "/evaluate/eval_summary.json": "evaluate: Summarize Evaluation",
    }
    # Scripts reach OutputDir only through $PAI_OUTPUT_DIR, so the scan below sees every read.
    text = yaml.safe_dump(template)
    assert text.count("{{Param.OutputDir}}") == 1  # the JobPaths variable
    reads = 0
    for name, step in _steps(template).items():
        deps = {d["dependsOn"] for d in step.get("dependencies", [])}
        for path in re.findall(r"\$PAI_OUTPUT_DIR(/[^\"$}\s]*)", _run_script(step)):
            for suffix, producer in producers.items():
                if (path == suffix or path.startswith(suffix + "/")) and producer != name:
                    assert producer in deps, (name, suffix)
                    reads += 1
    assert reads >= 12


def test_every_script_uses_strict_bash(template: dict) -> None:
    for name, step in _steps(template).items():
        assert "set -euo pipefail" in _run_script(step).splitlines()[:3], name
    for env in template["jobEnvironments"]:
        for f in env.get("script", {}).get("embeddedFiles", []):
            if f["name"] == "Enter":
                assert f["data"].startswith("set -euo pipefail"), env["name"]


def test_quest_capture_copies_match() -> None:
    # Each bundle uploads only its own folder, so the session reader is copied, not imported.
    a = EXAMPLES / "quest3_hand_ingest" / "scripts" / "quest_capture.py"
    b = SCRIPTS / "quest_capture.py"
    assert a.read_bytes() == b.read_bytes(), "keep the two copies of quest_capture.py identical"


@pytest.fixture(scope="module")
def annotated(tmp_path_factory: Any) -> Path:
    pytest.importorskip("numpy")
    pytest.importorskip("scipy")
    root = tmp_path_factory.mktemp("trophy")
    sessions, out = root / "sessions", root / "out"
    gen = [sys.executable, str(SCRIPTS / "make_sample_sessions.py")]
    subprocess.run(gen + ["--task", "trophy", "--count", "6", "--out", str(sessions)], check=True)
    for i in range(1, 7):
        subprocess.run(
            [sys.executable, str(SCRIPTS / "annotate_quest_import.py"), "--clips-dir", str(sessions),
             "--index", str(i), "--output-dir", str(out), "--fps", "30", "--max-gap-s", "0.1"],
            check=True, capture_output=True,
        )  # fmt: skip
        subprocess.run(
            [sys.executable, str(SCRIPTS / "annotate_quest_phases.py"), "--clips-dir", str(sessions),
             "--index", str(i), "--intrinsics", "", "--scene", "",
             "--annotators", "hands,camera_pose,phases,quality", "--output-dir", str(out), "--hand", "",
             "--grasp-closure-mm", "6", "--release-opening-mm", "6",
             "--max-out-of-view", "0.3", "--min-tracking-confidence", "0.5",
             "--min-camera-coverage", "0.7", "--min-quality", "0.4"],
            check=True, capture_output=True,
        )  # fmt: skip
    return out


def test_synthetic_takes_become_trophy_demos(annotated: Path) -> None:
    import json

    import numpy as np

    clips = sorted(p.name for p in (annotated / "annotations" / "clips").iterdir())
    assert clips == [f"trial_{i:02d}_spot{i}" for i in range(1, 7)]
    spots = json.loads((BUNDLE / "trophy_scene" / "scene.json").read_text())["spots_base_m"]
    for clip in clips:
        ann = json.loads(
            (annotated / "annotations" / "clips" / clip / "annotation.json").read_text()
        )
        assert not ann.get("rejected"), clip
        with np.load(annotated / "annotations" / "clips" / clip / "demo" / "demo.npz") as z:
            assert 0 < int(z["grasp_frame"]) < int(z["release_frame"]) < len(z["t"])
            start = z["cube_start"][:3, 3]
            assert np.allclose(start[:2], spots[clip[-1]], atol=0.004), clip


def test_joint_layout_is_pinned(monkeypatch: pytest.MonkeyPatch) -> None:
    """Checkpoints and datasets store this order, so a reorder breaks the existing ones."""
    monkeypatch.syspath_prepend(str(SCRIPTS))
    gr1 = importlib.import_module("gr1_common")
    arm = ["shoulder_pitch", "shoulder_roll", "shoulder_yaw", "elbow_pitch"]
    arm += ["wrist_yaw", "wrist_roll", "wrist_pitch"]
    hand = ["index_proximal", "middle_proximal", "ring_proximal", "pinky_proximal"]
    hand += ["thumb_proximal_yaw", "thumb_proximal_pitch"]
    expected = [f"{side}_{j}_joint" for side in ("left", "right") for j in arm]
    expected += [f"{side}_{j}_joint" for side in ("L", "R") for j in hand]
    expected += ["waist_yaw_joint", "waist_pitch_joint", "waist_roll_joint"]
    assert gr1.NAMES == expected
    assert [(g, len(joints)) for g, joints in gr1.GROUPS] == [
        ("left_arm", 7),
        ("right_arm", 7),
        ("left_hand", 6),
        ("right_hand", 6),
        ("waist", 3),
    ]


def test_sim_defaults_match_the_evaluation(template: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """With other defaults, the parity check would refuse the job's own training data."""
    monkeypatch.syspath_prepend(str(SCRIPTS))
    gr1 = importlib.import_module("gr1_common")
    defaults = {p["name"]: p.get("default") for p in template["parameterDefinitions"]}
    assert defaults["Sim_BaseFriction"] == gr1.DEFAULT_BASE_FRICTION
    assert defaults["Sim_Mimic"] == gr1.DEFAULT_MIMIC


def simulation(engine: str = "isaaclab", **scene: Any) -> dict:
    """A dataset's meta/simulation.json with the settings the evaluation uses."""
    base = {
        "antialiasing": "DLAA",
        "base_friction": "0.3/0.3 combine min (cube-base contact)",
        "mimic": "hard (10 joints)",
        "friction": "robot 1.0/0.9, cube 0.9/0.8, table 0.6/0.5",
    }
    return {"engine": engine, "scene": {**base, **scene}}


RECOVERY = "isaaclab (recovery batch)"


@pytest.mark.parametrize(
    "sims,policy,code,status",
    [
        ([simulation()], "refuse", 0, "match"),
        ([simulation(), simulation()], "refuse", 0, "match"),
        # What the job writes: the same settings, with the producing step in the engine's name.
        ([simulation(), simulation(RECOVERY)], "refuse", 0, "match"),
        ([simulation(), simulation(mimic="usd")], "refuse", 3, "mismatch"),
        ([simulation(mimic="usd"), simulation()], "warn", 0, "mismatch"),
        # A mismatch outranks a setting that isn't recorded.
        ([simulation(mimic="usd"), simulation(friction=None)], "refuse", 3, "mismatch"),
        ([simulation(), simulation(friction=None)], "refuse", 0, "unknown"),
        ([simulation(), None], "refuse", 0, "unknown"),
        ([None, simulation(mimic="usd")], "refuse", 3, "mismatch"),
        ([None, None], "refuse", 0, "no_reference"),
    ],
)
def test_sim_parity_checks_every_dataset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sims: list,
    policy: str,
    code: int,
    status: str,
) -> None:
    """From the training datasets' simulation.json (None = no file), through the checkpoint, to the check."""
    datasets, checkpoint = [], tmp_path / "checkpoint"
    checkpoint.mkdir()
    for i, sim in enumerate(sims):
        meta = tmp_path / f"dataset_{i}" / "meta"
        meta.mkdir(parents=True)
        datasets.append(str(meta.parent))
        if sim is not None:
            (meta / "simulation.json").write_text(json.dumps(sim))
    monkeypatch.syspath_prepend(str(SCRIPTS))
    train = importlib.import_module("train_gr00t_train")
    train.write_simulation(argparse.Namespace(dataset=",".join(datasets)), str(checkpoint))

    out = tmp_path / "parity.json"
    cmd = [sys.executable, str(SCRIPTS / "evaluate_gr00t_parity.py"), "--aa", "DLAA"]
    cmd += ["--checkpoint", str(checkpoint), "--policy", policy, "--out", str(out)]
    r = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert r.returncode == code, r.stderr
    assert json.loads(out.read_text())["status"] == status


@pytest.mark.parametrize("status,warned", [("unknown", True), ("match", False)])
def test_report_warns_about_unknown_sim_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str, warned: bool
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    report = importlib.import_module("report_eval_render")
    summary = {"episodes": 1, "successes": 0, "success_rate": 0.0, "ci95": [0.0, 0.79]}
    row = {"key": "friction", "dataset": None, "eval": "x", "state": status}
    shards = {"shards": [{"shard": 1, "parity": {"status": status, "rows": [row]}}]}
    page, _ = report.render(summary, [], shards, None, "Test", str(tmp_path), "")
    assert ("parity is only partly checked" in page) == warned


def test_robot_kit_follows_the_bundle(tmp_path: Path) -> None:
    """A kit that is already built gets the bundle's current task files, and keeps its robot files."""
    task = SCRIPTS / "trophy_task"
    kit = tmp_path / "kit"
    edited = {
        "scripts/retarget_clips.py": SCRIPTS / "retarget_clips.py",
        "retarget/placement.json": task / "retarget" / "placement.json",
        "retarget/grasps/pinch3.json": task / "retarget" / "grasps" / "pinch3.json",
        "assets/build/rest_pose.json": task / "assets" / "build" / "rest_pose.json",
    }
    deleted = ["scripts/retarget_old.py", "retarget/grasps/old.json", "assets/build/old.stl"]
    robot = kit / "retarget" / "assets" / "gr1t2" / "robot.urdf"
    for path in [*(kit / name for name in [*edited, *deleted]), robot]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("stale")
    code = (
        "import json, robot_assets as r\n"
        f"kit = {str(kit)!r}\n"
        "json.dump({'lock_sha256': r.sha256(r.LOCK)}, open(kit + '/robot_kit.json', 'w'))\n"
        f"r.build(kit, {str(SCRIPTS)!r})\n"
    )
    r = subprocess.run(
        [sys.executable, "-c", code],
        cwd=SCRIPTS,
        capture_output=True,
        text=True,
        timeout=60,  # a marker that no longer matches would start the downloads
        check=False,
    )
    assert r.returncode == 0, r.stderr
    assert "kit already built" in r.stdout
    for name, source in edited.items():
        assert (kit / name).read_bytes() == source.read_bytes(), name
    assert [name for name in deleted if (kit / name).exists()] == []
    assert robot.read_text() == "stale"


def test_bundle_has_no_private_identifiers() -> None:
    patterns = [
        r"\bP\d{9}\b",  # ticket ids
        r"\b(farm|queue|fleet|job|sp)-[0-9a-f]{8,}",  # Deadline Cloud resource ids
        r"re:?\s?invent",
        r"/Users/|/home/[a-z]|C:\\\\",  # local paths
    ]
    rx = re.compile("|".join(patterns), re.IGNORECASE)
    account = re.compile(r"(?<![\w.])\d{12}(?![\w.])")
    hits = []
    for path in sorted(BUNDLE.rglob("*")):
        if not path.is_file() or path.suffix in (".npz", ".stl", ".png", ".jpg", ".gif", ".pyc"):
            continue
        text = path.read_text(encoding="utf-8")
        for n, line in enumerate(text.splitlines(), 1):
            if rx.search(line) or (path.suffix not in (".json", ".usda") and account.search(line)):
                hits.append(f"{path.relative_to(BUNDLE)}:{n}: {line.strip()[:100]}")
    assert hits == []
