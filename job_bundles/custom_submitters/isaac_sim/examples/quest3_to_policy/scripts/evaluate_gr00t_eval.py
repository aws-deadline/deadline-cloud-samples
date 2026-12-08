#!/usr/bin/env python3
"""Closed-loop evaluation of a fine-tuned GR00T N1.7 policy on the GR1T2 trophy task in Isaac Lab 2.3.2, one shard.

evaluate_gr00t: sibling scripts carry the evaluate_gr00t_
prefix, the 6-spot plan honors --plan-shard like the start-poses plan (scenario shard x policy
seed fan-out), and the shard JSON records sim_settings for the parity check (evaluate_gr00t_parity.py).

The scene is the replay's, by import: replay_gr1t2.py (the retarget agent's replay/verify script, copied verbatim
into this bundle by tools/sync_scripts.sh) is imported as a module, which launches Kit with its own flags, and its
TrophyReplayEnvCfg / TrophySceneCfg / EventCfg / set_mimic_compliance / part_layer / ego-camera pose are used
unchanged: GR1T2_HIGH_PD_CFG at (0, 0, 0.93) yawed +90 deg, plain static table (top 0.994 m), kinematic trophy
base at placement.json's pose, rigid finger mimic (--mimic hard), robot/cube friction, sim dt 1/120 x 6 = 20 Hz,
ego camera at EGO_EYE -> EGO_TARGET rendered at 640 px and box-downsampled to 256 px exactly as the dataset was.

Per episode: reset, put the cube on one of the 6 sheet spots (balanced round-robin over the shard's episode
indices) with uniform position noise (disc of --pos-noise-mm) and yaw noise (+-yaw-noise-deg around the demos'
mean yaw), hold the start pose for --warmup-steps, then run the policy: every --action-steps control steps send
the 256 px ego frame + the measured 29-joint state to the GR00T policy worker (a child process in the GR00T
Python 3.12 venv, pipes only) and execute its 8-step chunk of absolute joint targets (29 -> 39 joints: finger
intermediates / thumb distal = multiplier x proximal, the gearing the replay commanded, scene.json). Ends at
--max-steps, early when the cube has been seated for --early-stop-steps, or early-fail when it leaves the table.
Then the last target is held for --settle-s and the seat is scored like the replay: success = cube within 2 mm
and 3 deg of ANY of its 24 symmetric seats (verify_metrics.seat_error) relative to the base, at the final step.

Writes <output>/eval/shard_NN.json (aggregate_eval.py schema + per-episode spot / errors), shard_NN.mp4 (the
first --video-episodes episodes, 640 px ego view) and shard_NN/ep_XXX_final.png for every episode.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


def my_args():
    p = argparse.ArgumentParser()
    p.add_argument("--shard", type=int, required=True)
    p.add_argument("--episodes", type=int, default=25)
    p.add_argument("--base-seed", type=int, default=0)
    p.add_argument("--scene-dir", required=True, help="scene.json, trophy.usda, rest_pose.json, hulls.npz")
    p.add_argument("--checkpoint", required=True)
    p.add_argument("--base-model", required=True)
    p.add_argument("--code-dir", required=True)
    p.add_argument("--instruction-file", required=True)
    p.add_argument("--output-dir", required=True)
    p.add_argument("--pos-noise-mm", type=float, default=3.0)
    p.add_argument("--yaw-noise-deg", type=float, default=2.5)
    p.add_argument("--max-steps", type=int, default=460)
    p.add_argument("--action-steps", type=int, default=1,
                   help="Control steps between policy queries. Default 1 with the default ensembling; chunk-7 (the "
                        "old default) = --ensemble-decay -1 --action-steps 8.")
    p.add_argument("--action-offset", type=int, default=1,
                   help="First chunk index executed. build_dataset.py pairs frame k's observation with the target "
                        "applied AT step k (which produced that observation), so chunk[0] is the target already in "
                        "effect and chunk[1] is the next one: offset 1 executes chunk[1:1+action_steps].")
    p.add_argument("--warmup-steps", type=int, default=5)
    p.add_argument("--settle-s", type=float, default=1.5)
    p.add_argument("--early-stop-steps", type=int, default=20)
    p.add_argument("--video-episodes", type=int, default=4)
    p.add_argument("--policy-timeout-s", type=float, default=5400)
    p.add_argument("--teacher-dir", default="",
                   help="Teacher-forced check (no policy): every */gr1t2.npz (or */variants/*/gr1t2.npz) under this dir "
                        "is one episode: the cube starts at the clip's cube_start_base and the clip's own targets "
                        "drive the robot through THIS script's action path (29-vector -> to39 -> env.step).")
    p.add_argument("--max-step-rad", default="",
                   help="Per-step target rate limit 'arm,hand,waist' in rad (e.g. 0.30,0.45,0.05; dataset max jumps are "
                        "0.29 arm, 0.43 hand). Empty = off.")
    p.add_argument("--clamp-limits", default="true", choices=["true", "false"],
                   help="Clamp every commanded joint target (the 29 policy joints and the mimic followers derived from "
                        "them) to the articulation's joint limits. diag1: policy targets went up to 0.5 rad past the thumb "
                        "limits, and every robot explosion started in a right-hand finger joint.")
    p.add_argument("--same-starts", default="false", choices=["true", "false"],
                   help="Every shard uses shard 1's cube starts (A/B of --physics variants on identical episodes).")
    p.add_argument("--start-poses", default="",
                   help="Held-out start poses JSON (retarget/heldout_start_poses.json: poses[] with x_mm, y_mm, yaw_deg in "
                        "the base frame, planner_feasible). Replaces the 6-spot plan; episodes take the poses in order across "
                        "shards (global index modulo the pose count), no extra noise.")
    p.add_argument("--feasible-only", default="true", choices=["true", "false"])
    p.add_argument("--plan-shard", type=int, default=0,
                   help="Shard index used for the episode plan (pose order / seeds); 0 = --shard. Lets several eval "
                        "settings in one job each cover the same poses.")
    p.add_argument("--render-px", type=int, default=640, choices=[256, 640],
                   help="Ego camera render size. 640 = rendered at 640 and box-downsampled to 256 (the replays and DART); "
                        "256 = rendered natively at 256 (augfull's augmented episodes).")
    p.add_argument("--aa", default="FXAA", choices=["DLSS", "FXAA", "TAA", "DLAA", "Off"],
                   help="RTX anti-aliasing; must match the dataset's replay render (meta/simulation.json). The "
                        "Match the training data's setting (meta/simulation.json); on Isaac Sim 6.2, FXAA, TAA and Off render as DLAA.")
    p.add_argument("--physics", default="base",
                   help="'+'-joined diagnostic physics variants: base (the replay's), solver32 (robot articulation "
                        "solver 32/4 iterations), depen (robot links max depenetration 0.5 m/s, as the cube/base), "
                        "mimicusd (asset's compliant finger mimic instead of rigid), noself (robot self-collisions off). "
                        "Anything but base is a deviation.")
    p.add_argument("--blend-steps", type=int, default=0,
                   help="Chunk-boundary smoothing: the first N targets of each new chunk are blended linearly from the "
                        "last executed target (weight (j+1)/(N+1) on the new chunk). 0 = off.")
    p.add_argument("--teacher-filter", default="",
                   help="Comma list of clip paths relative to --teacher-dir (e.g. trial_01_spot5/variants/blend): only "
                        "these clips, in this order.")
    p.add_argument("--teacher-policy", default="false", choices=["true", "false"],
                   help="Use the teacher clips' exact cube starts but run the POLICY (overfit / training-start check); "
                        "episodes cycle through the clips.")
    p.add_argument("--ensemble-decay", type=float, default=0.01,
                   help="Temporal ensembling (ACT): >= 0 enables it. The policy is queried every --action-steps steps; "
                        "each executed target is the weighted mean of every stored chunk's prediction for that step, "
                        "weights exp(-m * i) with i = 0 for the OLDEST chunk (ACT's convention; m = 0.01 ~ uniform, "
                        "larger m favors older predictions, negative-equivalent behavior via --ensemble-newest).")
    p.add_argument("--ensemble-newest", default="false", choices=["true", "false"],
                   help="With ensembling: i = 0 for the NEWEST chunk instead (favor fresh predictions).")
    p.add_argument("--teacher-noise", type=float, default=0.0,
                   help="Teacher-forced sensitivity test: add N(0, sigma) rad to each of the 29 controlled targets, "
                        "fresh every control step (mimic followers follow the noisy reference).")
    p.add_argument("--teacher-repeat", type=int, default=1,
                   help="Teacher-forced: play each selected clip this many times (clip-major), one noise seed each.")
    p.add_argument("--noise-phases", default="",
                   help="With --teacher-noise: comma list of clip phase names (the npz's phase / phase_names, e.g. "
                        "idle,approach,descend,close,lift,transport,insert,release,retreat,return,hold); noise only "
                        "on targets whose clip frame is in one of them. Empty = every frame.")
    p.add_argument("--noise-seed", type=int, default=0,
                   help="Base noise seed; episode e uses noise_seed * 1000 + e.")
    p.add_argument("--policy-seed", type=int, default=-1,
                   help="Seed the policy worker's torch RNG once at load (flow-matching noise). -1 = unseeded.")
    p.add_argument("--sampling", default="",
                   help="Policy sampling: init=random|zero|fixed[:SEED],steps=N,samples=N (empty = model default: "
                        "random init, 4 steps, 1 sample).")
    p.add_argument("--anchor", default="measured", choices=["measured", "commanded"],
                   help="commanded: re-anchor the RELATIVE groups (arms, hands; waist is absolute) of each chunk on the "
                        "last commanded target instead of the state the policy was given: target - state_in + q_cmd.")
    p.add_argument("--state-input", default="measured", choices=["measured", "commanded"],
                   help="commanded: give the policy the last commanded target as its state (and so decode on it).")
    p.add_argument("--image-roundtrip", default="none", choices=["none", "h264", "av1+h264"],
                   help="Policy worker passes live frames through the training videos' codecs (see policy_worker.py).")
    p.add_argument("--obs-npz", default="",
                   help="Observation swap: npz with img (N,256,256,3) uint8 and state (N,29) of one training episode, "
                        "frame 0 = the eval's step 0 (use with --teacher-policy true from that episode's clip start).")
    p.add_argument("--obs-image", default="live", choices=["live", "recorded"],
                   help="With --obs-npz: feed the policy recorded frame k instead of the live render at query step k.")
    p.add_argument("--obs-state", default="live", choices=["live", "recorded"],
                   help="With --obs-npz: feed recorded state k instead of the measured state (the relative-action "
                        "decode then uses it too).")
    p.add_argument("--seat-videos", default="true", choices=["true", "false"],
                   help="Stream every episode to its own MP4; keep it as ep_NNN_..._seated.mp4 only if the episode "
                        "seats (failures still get the shard video for the first --video-episodes).")
    p.add_argument("--diag", default="true", choices=["true", "false"],
                   help="Per-episode diag npz (state, targets, chunks, robot root, joint speed) + explosion log.")
    return p.parse_known_args()


A, KIT_ARGV = my_args()
if A.ensemble_decay >= 0 and (A.obs_npz or A.anchor != "measured" or A.state_input != "measured"):
    raise SystemExit("--obs-npz / --anchor / --state-input apply to chunk execution only: add --ensemble-decay -1 "
                     "--action-steps 8 (ensembling is the default)")
A.warmup_steps = max(1, A.warmup_steps)
os.makedirs(os.path.join(A.output_dir, "eval"), exist_ok=True)
_dummy = tempfile.mkdtemp(prefix="eval-clip-")
# replay_gr1t2 parses sys.argv and launches Kit at import (headless, cameras on with --video true).
sys.argv = [os.path.join(HERE, "evaluate_gr00t_replay_gr1t2.py"), "--clip-dir", _dummy, "--trophy-dir", A.scene_dir,
            "--output-dir", _dummy, "--video", "true", "--mimic", "hard"] + KIT_ARGV
import evaluate_gr00t_replay_gr1t2 as R  # noqa: E402  (Kit is running after this line)

import numpy as np  # noqa: E402
import torch  # noqa: E402
from PIL import Image  # noqa: E402

import evaluate_gr00t_verify_metrics as vm  # noqa: E402
import video_policy as vp  # noqa: E402
from isaaclab.assets import RigidObjectCfg  # noqa: E402
from isaaclab.envs import ManagerBasedRLEnv  # noqa: E402
from isaaclab.managers import EventTermCfg as EventTerm  # noqa: E402
from mp4_writer import Mp4Writer, write_png  # noqa: E402

GROUP_NAMES = [  # build_dataset.py order: left_arm 7 | right_arm 7 | left_hand 6 | right_hand 6 | waist 3
    "left_shoulder_pitch_joint", "left_shoulder_roll_joint", "left_shoulder_yaw_joint", "left_elbow_pitch_joint",
    "left_wrist_yaw_joint", "left_wrist_roll_joint", "left_wrist_pitch_joint",
    "right_shoulder_pitch_joint", "right_shoulder_roll_joint", "right_shoulder_yaw_joint", "right_elbow_pitch_joint",
    "right_wrist_yaw_joint", "right_wrist_roll_joint", "right_wrist_pitch_joint",
    "L_index_proximal_joint", "L_middle_proximal_joint", "L_ring_proximal_joint", "L_pinky_proximal_joint",
    "L_thumb_proximal_yaw_joint", "L_thumb_proximal_pitch_joint",
    "R_index_proximal_joint", "R_middle_proximal_joint", "R_ring_proximal_joint", "R_pinky_proximal_joint",
    "R_thumb_proximal_yaw_joint", "R_thumb_proximal_pitch_joint",
    "waist_yaw_joint", "waist_pitch_joint", "waist_roll_joint",
]
MAGIC = b"GR00TPOLICY1\n"


def log(msg):
    print(f"[eval] {msg}", flush=True)


# ------------------------------------------------------------------ policy child --

class PolicyProcess:
    def __init__(self):
        cmd = ["bash", os.path.join(HERE, "evaluate_gr00t_run.sh"), "--code-dir", A.code_dir, "--",
               "python", os.path.join(HERE, "evaluate_gr00t_policy_worker.py"), "--checkpoint", A.checkpoint,
               "--base-model", A.base_model, "--instruction-file", A.instruction_file,
               "--image-roundtrip", A.image_roundtrip, "--sampling", A.sampling, "--seed", str(A.policy_seed)]
        env = {k: v for k, v in os.environ.items() if k not in ("LD_PRELOAD", "PYTHONPATH", "PYTHONHOME")}
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0, env=env)
        t0 = time.time()
        while True:   # gr00t_run.sh's venv setup lines come first on stdout, then the MAGIC line
            line = self.p.stdout.readline()
            if not line:
                raise RuntimeError(f"policy worker exited ({self.p.wait()}) before it was ready")
            if line == MAGIC:
                break
            print(f"[policy-setup] {line.decode(errors='replace').rstrip()}", flush=True)
            if time.time() - t0 > A.policy_timeout_s:
                raise RuntimeError("policy worker not ready in time")
        self.info = self._read()
        log(f"policy ready: {({k: v.tolist() for k, v in self.info.items()})} after {time.time() - t0:.0f}s")

    def _read(self):
        import evaluate_gr00t_policy_worker as pw

        head = pw.read_exact(self.p.stdout, 8)
        if len(head) < 8:
            raise RuntimeError(f"policy worker died (exit {self.p.poll()})")
        (n,) = struct.unpack("<Q", head)
        data = pw.read_exact(self.p.stdout, n)
        if len(data) < n:
            raise RuntimeError("policy worker pipe closed mid-frame")
        with np.load(io.BytesIO(data), allow_pickle=False) as z:
            return {k: z[k] for k in z.files}

    def _send(self, **arrays):
        bio = io.BytesIO()
        np.savez(bio, **arrays)
        b = bio.getvalue()
        self.p.stdin.write(struct.pack("<Q", len(b)) + b)
        self.p.stdin.flush()
        return self._read()

    def act(self, rgb, state):
        r = self._send(cmd=np.array("act"), rgb=rgb.astype(np.uint8), state=state.astype(np.float32))
        return r["action"], float(r["infer_s"])

    def reset(self):
        self._send(cmd=np.array("reset"))

    def close(self):
        try:
            self._send(cmd=np.array("quit"))
        except Exception:  # noqa: BLE001
            pass
        try:
            self.p.wait(timeout=30)
        except Exception:  # noqa: BLE001
            self.p.kill()


# --------------------------------------------------------------------- helpers --

COMBINE_RANK = {"average": 0, "min": 1, "multiply": 2, "max": 3}


def _combine(a, b, mode):
    return {"average": (a + b) / 2, "min": min(a, b), "multiply": a * b, "max": max(a, b)}[mode]


def contact_material_report(assets):
    """What PhysX actually uses: per-shape friction from the tensor API (what randomize_rigid_body_material and
    spawn materials end in) + the friction combine mode of each collider's bound physics material (USD; unbound =
    PhysX default average). Effective pair friction: the higher-ranked combine mode of the two (average < min <
    multiply < max) applied to the two values. Logged and stored in the shard JSON."""
    import omni.usd
    from pxr import PhysxSchema, Usd, UsdPhysics, UsdShade

    stage = omni.usd.get_context().get_stage()
    rep = {}
    for name, asset in assets.items():
        try:
            mp = R.ilc.material_properties(asset)[0].cpu().numpy()   # (shapes, 3)
        except Exception as exc:  # noqa: BLE001
            rep[name] = dict(error=f"material tensor: {exc}")
            continue
        modes = set()
        root = asset.cfg.prim_path.replace("{ENV_REGEX_NS}", "/World/envs/env_0").replace("env_.*", "env_0")
        prim0 = stage.GetPrimAtPath(root)
        usd_vals = set()
        if not prim0 or not prim0.IsValid():
            modes.add(f"unknown (no prim at {root})")
        for prim in (Usd.PrimRange(prim0) if prim0 and prim0.IsValid() else []):
            if not prim.HasAPI(UsdPhysics.CollisionAPI):
                continue
            mat = UsdShade.MaterialBindingAPI(prim).ComputeBoundMaterial("physics")[0]
            if not mat:
                modes.add("average (unbound)")
                continue
            mprim = mat.GetPrim()
            px = PhysxSchema.PhysxMaterialAPI(mprim)
            m = px.GetFrictionCombineModeAttr().Get() if mprim.HasAPI(PhysxSchema.PhysxMaterialAPI) else None
            modes.add(str(m or "average"))
            um = UsdPhysics.MaterialAPI(mprim)
            usd_vals.add((um.GetStaticFrictionAttr().Get(), um.GetDynamicFrictionAttr().Get()))
        rep[name] = dict(static=sorted({round(float(x), 4) for x in mp[:, 0]}),
                         dynamic=sorted({round(float(x), 4) for x in mp[:, 1]}), shapes=int(mp.shape[0]),
                         combine_modes=sorted(modes), usd_material_values=sorted(str(v) for v in usd_vals))
    try:
        c, b = rep["cube"], rep["trophy_base"]
        def top(r):
            ms = [m.split()[0] for m in r["combine_modes"] if m.split()[0] in COMBINE_RANK]
            return max(ms or ["average"], key=COMBINE_RANK.get)
        mc, mb = top(c), top(b)
        mode = max(mc, mb, key=COMBINE_RANK.get)
        rep["cube_base_effective"] = dict(
            mode=mode, static=[round(_combine(x, y, mode), 4) for x in c["static"] for y in b["static"]],
            dynamic=[round(_combine(x, y, mode), 4) for x in c["dynamic"] for y in b["dynamic"]])
    except Exception as exc:  # noqa: BLE001
        rep["cube_base_effective"] = dict(error=str(exc))
    log(f"contact materials: {json.dumps(rep)}")
    return rep


def yaw_T(x, y, z, yaw_deg):
    c, s = np.cos(np.radians(yaw_deg)), np.sin(np.radians(yaw_deg))
    T = np.eye(4)
    T[:3, :3] = [[c, -s, 0], [s, c, 0], [0, 0, 1]]
    T[:3, 3] = [x, y, z]
    return T


def episode_plan_poses(scene):
    d = json.loads(Path(A.start_poses).read_text(encoding="utf-8"))
    poses = [q for q in d["poses"] if q.get("planner_feasible") or A.feasible_only != "true"]
    psh = A.plan_shard or A.shard
    if not poses:
        raise RuntimeError(f"{A.start_poses}: no usable poses")
    plan = []
    for e in range(A.episodes):
        g = (psh - 1) * A.episodes + e
        q = poses[g % len(poses)]
        label = f"near{q['near_spot']}" if q.get("near_spot") else q.get("mode", "pose")
        if q.get("set"):
            label = f"{q['set']}:{label}"
        plan.append(dict(episode=e, global_episode=g, spot=label, pose_id=q["id"], dx_mm=0.0, dy_mm=0.0,
                         yaw_deg=q["yaw_deg"], T_base_cube=yaw_T(q["x_mm"] / 1000.0, q["y_mm"] / 1000.0,
                                                                 scene["cube_start_z_base"], q["yaw_deg"])))
    log(f"start poses: {len(poses)} from {A.start_poses} (feasible_only={A.feasible_only}); "
        f"episodes {plan[0]['global_episode']}..{plan[-1]['global_episode']}")
    return plan


def episode_plan(scene):
    if A.start_poses:
        return episode_plan_poses(scene)
    ps = 1 if A.same_starts == "true" else (A.plan_shard or A.shard)   # evaluate_gr00t: scenario shard x seed
    rng = np.random.default_rng(A.base_seed * 1000 + ps)
    spots = sorted(scene["spots_base_m"])
    yaw0 = scene["cube_start_yaw_deg_demos"]["mean"]
    plan = []
    for e in range(A.episodes):
        g = (ps - 1) * A.episodes + e                          # global episode index across shards
        spot = spots[g % len(spots)]
        r = A.pos_noise_mm / 1000.0 * np.sqrt(rng.uniform())
        th = rng.uniform(0, 2 * np.pi)
        dyaw = rng.uniform(-A.yaw_noise_deg, A.yaw_noise_deg)
        sx, sy = scene["spots_base_m"][spot]
        plan.append(dict(episode=e, global_episode=g, spot=spot, dx_mm=1000 * r * np.cos(th),
                         dy_mm=1000 * r * np.sin(th), yaw_deg=yaw0 + dyaw,
                         T_base_cube=yaw_T(sx + r * np.cos(th), sy + r * np.sin(th), scene["cube_start_z_base"],
                                           yaw0 + dyaw)))
    return plan


def main():
    scene = json.loads(Path(os.path.join(A.scene_dir, "scene.json")).read_text(encoding="utf-8"))
    names = scene["joint_names"]
    hz = scene["control_hz"]
    geom = vm.load_geometry(os.path.join(A.scene_dir, "hulls.npz"))
    T_wb = np.asarray(scene["T_world_base"])
    table_z = scene["table_top_z_world"]
    gidx = [names.index(n) for n in GROUP_NAMES]
    global STEP_LIM
    STEP_LIM = None
    if A.max_step_rad:
        la, lh, lw = (float(x) for x in A.max_step_rad.split(","))
        STEP_LIM = np.array([la] * 14 + [lh] * 12 + [lw] * 3, np.float32)
    mimic = [(names.index(j), names.index(v["ref"]), v["mult"]) for j, v in scene["mimic"].items()]
    teacher = bool(A.teacher_dir) and A.teacher_policy != "true"
    if A.teacher_dir:
        import glob as _glob
        npzs = sorted(_glob.glob(os.path.join(A.teacher_dir, "*", "variants", "*", "gr1t2.npz"))) or \
            sorted(_glob.glob(os.path.join(A.teacher_dir, "*", "gr1t2.npz")))
        if A.teacher_filter:
            want = [w.strip().strip("/") for w in A.teacher_filter.split(",") if w.strip()]
            by = {os.path.relpath(os.path.dirname(f), A.teacher_dir): f for f in npzs}
            miss = [w for w in want if w not in by]
            if miss:
                raise RuntimeError(f"--teacher-filter clips not found: {miss}")
            npzs = [by[w] for w in want]
        if teacher and A.teacher_repeat > 1:
            npzs = [f for _ in range(A.teacher_repeat) for f in npzs]
        if not npzs:
            raise RuntimeError(f"no gr1t2.npz under {A.teacher_dir}")
        # wrap around so any shard index works (a sweep puts teacher shards at arbitrary positions)
        _s0 = ((A.shard - 1) * A.episodes) % len(npzs)
        n_ep = A.episodes if A.teacher_policy == "true" else min(A.episodes, len(npzs))
        npzs = [npzs[(_s0 + i) % len(npzs)] for i in range(n_ep)]
        plan = []
        for e, f in enumerate(npzs):
            d = dict(np.load(f, allow_pickle=False))
            dn = [str(x) for x in d["joint_names"]]
            Q = d["q"].astype(np.float32)[:, [dn.index(n) for n in names]]
            Twb_err = float(np.abs(np.asarray(d["T_world_base"]) - T_wb).max())
            rel = os.path.relpath(os.path.dirname(f), A.teacher_dir)
            plan.append(dict(episode=e, global_episode=e, spot=rel.split("_spot")[-1][:1], dx_mm=0.0, dy_mm=0.0,
                             yaw_deg=0.0, T_base_cube=np.asarray(d["cube_start_base"], np.float64), clip=rel,
                             Q39=Q, Twb_err=Twb_err,
                             phase=np.asarray(d["phase"]) if "phase" in d else None,
                             phase_names=[str(x) for x in d["phase_names"]] if "phase_names" in d else None))
        log(f"{'teacher-forced' if teacher else 'policy from teacher-clip starts'}: {len(plan)} episodes from "
            f"{A.teacher_dir} {A.teacher_filter or ''}")
    else:
        plan = episode_plan(scene)
    shard_tag = "shard_%02d" % A.shard
    edir = os.path.join(A.output_dir, "eval", shard_tag)
    os.makedirs(edir, exist_ok=True)

    def to39(a29, base39):
        q = np.array(base39, np.float32)
        q[gidx] = a29
        for j, ref, m in mimic:
            q[j] = m * q[ref]
        return q

    # --- env: the replay's config, cube placed per episode ---
    work = os.path.join(edir, "_usd")
    os.makedirs(work, exist_ok=True)
    base_usd, cube_usd = os.path.join(work, "trophy_base.usda"), os.path.join(work, "trophy_cube.usda")
    R.part_layer(os.path.join(A.scene_dir, "trophy.usda"), "TrophyBase", base_usd)
    R.part_layer(os.path.join(A.scene_dir, "trophy.usda"), "DeadlineCloudCube", cube_usd)
    cfg = R.TrophyReplayEnvCfg()
    cfg.scene.replicate_physics = False
    log(f"render: anti-aliasing {A.aa} ({R.ilc.set_render_settings(cfg, A.aa, cameras=[cfg.scene.ego_cam])})")
    PHYS = set(t for t in A.physics.split("+") if t and t != "teacher")
    def _tok(prefix):   # value of a token like fingerkp0.5 / fingervel5 / mimicnf100000
        v = [t[len(prefix):] for t in PHYS if t.startswith(prefix)]
        return float(v[0]) if v else None
    mnf, mdr = _tok("mimicnf"), _tok("mimicdr")
    if "mimicusd" not in PHYS:
        cfg.events.mimic_hard = EventTerm(func=R.set_mimic_compliance, mode="prestartup",
                                          params={"natural_frequency": mnf or 0.0,
                                                  "damping_ratio": (mdr if mdr is not None else 1.0) if mnf else 0.0})
    sp = cfg.scene.robot.spawn
    import isaaclab.sim as _su
    art_props = R.ilc.physx_props(sp, "articulation_props", _su.ArticulationRootPropertiesCfg)
    rigid_props = R.ilc.physx_props(sp, "rigid_props", _su.RigidBodyPropertiesCfg)
    if "solver32" in PHYS:
        art_props.solver_position_iteration_count = 32
        art_props.solver_velocity_iteration_count = 4
    if "noself" in PHYS:   # GR1T2_HIGH_PD_CFG enables self-collisions; finger-finger contacts + rigid mimic blew up
        art_props.enabled_self_collisions = False
    if "depen" in PHYS:
        rigid_props.max_depenetration_velocity = 0.5
    log(f"physics variant: {sorted(PHYS)}; robot articulation_props={sp.articulation_props}")
    cfg.sim.device = getattr(R.ARGS, "device", None) or cfg.sim.device
    cfg.scene.trophy_base.spawn.usd_path = base_usd
    cfg.scene.cube.spawn.usd_path = cube_usd
    cfg.scene.trophy_base.init_state = RigidObjectCfg.InitialStateCfg(pos=tuple(T_wb[:3, 3]),
                                                                      rot=R.ilc.quat(R.mat_to_quat_wxyz(T_wb[:3, :3])))
    T_wc0 = T_wb @ plan[0]["T_base_cube"]
    cfg.scene.cube.init_state = RigidObjectCfg.InitialStateCfg(pos=tuple(T_wc0[:3, 3] + [0, 0, 0.001]),
                                                               rot=R.ilc.quat(R.mat_to_quat_wxyz(T_wc0[:3, :3])))
    init_q = np.asarray(scene["init_q"], np.float32)
    cfg.scene.robot.init_state.joint_pos = {n: float(v) for n, v in zip(names, init_q)}
    cfg.actions.joints.joint_names = names
    n_settle = int(round(A.settle_s * hz))
    cfg.episode_length_s = (A.warmup_steps + A.max_steps + n_settle) / hz + 30.0
    cfg.scene.ego_cam.height = cfg.scene.ego_cam.width = A.render_px
    cfg.scene.ego_cam.offset.rot = R.ilc.quat(R.look_at_quat_world(R.EGO_EYE, R.EGO_TARGET))
    if abs(1.0 / (cfg.sim.dt * cfg.decimation) - hz) > 1e-6:
        raise RuntimeError("control rate mismatch")
    env = ManagerBasedRLEnv(cfg=cfg)
    env.reset()
    log(f"mimic: {R.MIMIC_EDITS['joints']} mimic joints set rigid ({'usd compliant' if 'mimicusd' in PHYS else 'hard'})")
    robot, cube, base = env.scene["robot"], env.scene["cube"], env.scene["trophy_base"]
    try:
        contact = contact_material_report({"cube": cube, "trophy_base": base, "robot": robot})
    except Exception as exc:  # noqa: BLE001 - a diagnostic must never stop the eval
        contact = dict(error=f"{type(exc).__name__}: {exc}")
        log(f"contact materials: report failed: {contact['error']}")
    term = env.action_manager.get_term("joints")
    assert list(term._joint_names) == names, "action joint order mismatch"
    jidx = [robot.data.joint_names.index(n) for n in names]
    lim = getattr(robot.data, "joint_pos_limits", None)
    lim = R.ilc.tensor(lim if lim is not None else robot.data.joint_limits)[0, jidx].cpu().numpy().astype(np.float32)   # (39, 2) in `names` order
    LIM_LO, LIM_HI = lim[:, 0], lim[:, 1]
    n_clamped = [0]
    cam = env.scene["ego_cam"]
    # finger drive softening (implicit PD: PhysX drive stiffness / damping) and finger velocity cap, both hands
    fids = [i for i, n in enumerate(robot.data.joint_names) if n.startswith(("L_", "R_"))]
    kp_s, vel = _tok("fingerkp"), _tok("fingervel")
    if fids and (kp_s is not None or vel is not None):
        ids = torch.as_tensor(fids, device=env.device)
        if kp_s is not None:
            kp = R.ilc.tensor(robot.data.joint_stiffness)[:, ids].clone()
            kd = R.ilc.tensor(robot.data.joint_damping)[:, ids].clone()
            kd_s = _tok("fingerkd")
            robot.write_joint_stiffness_to_sim(kp * kp_s, joint_ids=fids)
            robot.write_joint_damping_to_sim(kd * (kd_s if kd_s is not None else kp_s), joint_ids=fids)
            log(f"finger gains x{kp_s} (kd x{kd_s if kd_s is not None else kp_s}): {len(fids)} joints, "
                f"kp {float(kp.min()):.1f}..{float(kp.max()):.1f} -> {float(kp.min()) * kp_s:.1f}..{float(kp.max()) * kp_s:.1f}, "
                f"kd {float(kd.min()):.2f}..{float(kd.max()):.2f}")
        if vel is not None:
            robot.write_joint_velocity_limit_to_sim(torch.full((1, len(fids)), float(vel), device=env.device),
                                                    joint_ids=fids)
            log(f"finger joint velocity limit {vel} rad/s on {len(fids)} joints")

    policy = None if teacher else PolicyProcess()
    OBS = None
    if A.obs_npz:
        OBS = dict(np.load(A.obs_npz))
        log(f"observation swap: image {A.obs_image}, state {A.obs_state} from {A.obs_npz} ({len(OBS['img'])} frames)")
    shard_mp4 = Mp4Writer(os.path.join(A.output_dir, "eval", shard_tag + ".mp4"), int(round(hz))) \
        if A.video_episodes > 0 else None
    frames_offered = 0
    episodes, infer_times = [], []
    t_rollout = time.time()
    env_steps = 0

    ep_mp4 = None   # per-episode writer (seat videos)
    roll = None     # per-sim-step rollout log for the ghost-robot replay (diag only)

    def step(q39, record):
        nonlocal frames_offered, env_steps
        env.step(torch.as_tensor(q39, device=env.device).unsqueeze(0))
        env_steps += 1
        rgb = R.ilc.tensor(cam.data.output["rgb"])[0, ..., :3].cpu().numpy().astype(np.uint8)
        if ep_mp4 is not None:
            ep_mp4.add(rgb)
        if record and shard_mp4 is not None:
            shard_mp4.add(rgb)
            frames_offered += 1
        Tc = R.sim_pose_to_T(cube.data.root_link_pose_w)
        Tb = R.sim_pose_to_T(base.data.root_link_pose_w)
        if roll is not None:
            # Every sim step, including warmup and the settle hold, so a replay shows the whole episode.
            # Poses are in the trophy base frame, the frame the Quest pages calibrate to.
            T_bw = vm.inv_T(Tb)
            roll["q39"].append(R.ilc.tensor(robot.data.joint_pos)[0, jidx].cpu().numpy().astype(np.float32))
            roll["cube_T_base"].append((T_bw @ Tc).astype(np.float32))
            roll["robot_T_base"].append((T_bw @ R.sim_pose_to_T(robot.data.root_link_pose_w)).astype(np.float32))
        return rgb, Tc, Tb

    for ep in plan:
        t_ep = time.time()
        env.reset()
        T_wc = T_wb @ ep["T_base_cube"]
        pose = np.concatenate([T_wc[:3, 3] + [0, 0, 0.001], R.ilc.quat(R.mat_to_quat_wxyz(T_wc[:3, :3]))])
        cube.write_root_pose_to_sim(torch.as_tensor(pose, dtype=torch.float32, device=env.device).unsqueeze(0))
        cube.write_root_velocity_to_sim(torch.zeros(1, 6, device=env.device))
        if policy is not None:
            policy.reset()
        record = ep["episode"] < A.video_episodes
        ep_tmp = os.path.join(edir, "_ep_%03d_tmp.mp4" % ep["episode"])
        ep_mp4 = Mp4Writer(ep_tmp, int(round(hz))) if A.seat_videos == "true" else None
        dg = {k: [] for k in ("state29", "target29", "root_pos", "max_qd", "chunk_k", "chunk")}
        roll = {k: [] for k in ("q39", "cube_T_base", "robot_T_base")} if A.diag == "true" else None
        root0 = R.ilc.tensor(robot.data.root_pos_w)[0].cpu().numpy().copy()
        boom = None
        ens_hist = []   # (query step, chunk) for temporal ensembling
        ring = []   # last 6 steps of full-articulation state (all joints, names order), dumped at an explosion
        q_prev29 = init_q[gidx].copy()
        rgb = Tc = Tb = None
        for _ in range(A.warmup_steps):
            rgb, Tc, Tb = step(init_q, record)
        start_T_base_cube = vm.inv_T(Tb) @ Tc
        seat_hist, z_hist = [], []
        seated_run, k, outcome = 0, 0, "max_steps"
        q_last = init_q
        noise_rng = np.random.default_rng(A.noise_seed * 1000 + ep["episode"]) if teacher and A.teacher_noise > 0 else None
        noise_ok, n_noisy = None, 0
        if noise_rng is not None and A.noise_phases:
            if ep.get("phase") is None:
                raise RuntimeError(f"--noise-phases needs phase labels; clip {ep.get('clip')} has none")
            want = {w.strip() for w in A.noise_phases.split(",") if w.strip()}
            miss = want - set(ep["phase_names"])
            if miss:
                raise RuntimeError(f"--noise-phases {sorted(miss)} not in {ep['phase_names']}")
            noise_ok = np.array([ep["phase_names"][int(i)] in want for i in ep["phase"]])
        while k < A.max_steps:
            state29 = R.ilc.tensor(robot.data.joint_pos)[0, jidx].cpu().numpy()[gidx]
            if teacher:
                Qt = ep["Q39"]
                todo = [Qt[min(j, len(Qt) - 1)][gidx] for j in range(k, min(k + 8, len(Qt)))]
                if k >= len(Qt):
                    break
            elif A.ensemble_decay >= 0:
                # temporal ensembling: chunk queried at step t0 predicts targets for steps t0 + j (j = 0 is the target
                # already in effect); the next executed step is k + 1
                if k % max(1, A.action_steps) == 0 or not ens_hist:
                    small = (rgb if rgb.shape[0] == 256 else np.asarray(Image.fromarray(rgb).resize((256, 256), Image.BOX)))
                    chunk, dt = policy.act(small, state29)
                    infer_times.append(dt)
                    dg["chunk_k"].append(k)
                    dg["chunk"].append(np.asarray(chunk, np.float32))
                    ens_hist.append((k, np.asarray(chunk, np.float32)))
                tau = k + 1
                cands = [(t0, c[tau - t0]) for t0, c in ens_hist if 1 <= tau - t0 < len(c)]
                ens_hist[:] = [(t0, c) for t0, c in ens_hist if tau - t0 < len(c) - 1 or t0 == ens_hist[-1][0]]
                if not cands:   # cannot happen while action_steps <= chunk - 1; fall back to the newest chunk's last
                    cands = [(ens_hist[-1][0], ens_hist[-1][1][-1])]
                order = list(range(len(cands)))          # cands are oldest -> newest
                if A.ensemble_newest == "true":
                    order = order[::-1]
                w = np.exp(-A.ensemble_decay * np.asarray(order, np.float64))
                todo = [np.tensordot(w / w.sum(), np.stack([c for _, c in cands]), axes=1).astype(np.float32)]
            else:
                small = (rgb if rgb.shape[0] == 256 else np.asarray(Image.fromarray(rgb).resize((256, 256), Image.BOX)))
                if OBS is not None:
                    oi = min(k, len(OBS["img"]) - 1)
                    if A.obs_image == "recorded":
                        small = OBS["img"][oi]
                    if A.obs_state == "recorded":
                        state29 = OBS["state"][oi].astype(np.float32)
                if A.state_input == "commanded":
                    state29 = q_prev29.astype(np.float32).copy()
                chunk, dt = policy.act(small, state29)
                if A.anchor == "commanded":
                    chunk = np.array(chunk, np.float32)
                    chunk[:, :26] += (q_prev29[:26] - np.asarray(state29, np.float32)[:26])[None]
                infer_times.append(dt)
                dg["chunk_k"].append(k)
                dg["chunk"].append(np.asarray(chunk, np.float32))
                todo = chunk[A.action_offset: A.action_offset + A.action_steps]
            for jj, a29 in enumerate(todo):
                a29 = np.asarray(a29, np.float32)
                if not np.isfinite(a29).all():
                    a29 = q_prev29.copy()
                if noise_rng is not None:
                    z = noise_rng.normal(0.0, A.teacher_noise, a29.shape).astype(np.float32)   # drawn every step
                    if noise_ok is None or noise_ok[min(k, len(noise_ok) - 1)]:
                        a29 = a29 + z
                        n_noisy += 1
                if not teacher and A.blend_steps > 0 and jj < A.blend_steps:
                    w = (jj + 1.0) / (A.blend_steps + 1.0)
                    a29 = w * a29 + (1.0 - w) * q_prev29
                if not teacher and STEP_LIM is not None:
                    a29 = q_prev29 + np.clip(a29 - q_prev29, -STEP_LIM, STEP_LIM)
                jump = np.abs(np.asarray(a29) - q_prev29)
                q_prev29 = np.asarray(a29, np.float32).copy()
                q_last = to39(a29, q_last)
                if A.clamp_limits == "true":
                    qc = np.clip(q_last, LIM_LO, LIM_HI)
                    n_clamped[0] += int((np.abs(qc - q_last) > 1e-6).any())
                    q_last = qc
                rgb, Tc, Tb = step(q_last, record)
                k += 1
                qv_all = R.ilc.tensor(robot.data.joint_vel)[0, jidx].cpu().numpy()
                ring.append((k, R.ilc.tensor(robot.data.joint_pos)[0, jidx].cpu().numpy(), qv_all, np.asarray(q_last, np.float32)))
                ring = ring[-6:]
                qd = float(R.ilc.tensor(robot.data.joint_vel)[0].abs().max().cpu())
                rp = R.ilc.tensor(robot.data.root_pos_w)[0].cpu().numpy()
                if A.diag == "true":
                    dg["state29"].append(R.ilc.tensor(robot.data.joint_pos)[0, jidx].cpu().numpy()[gidx])
                    dg["target29"].append(np.asarray(a29, np.float32))
                    dg["root_pos"].append(rp)
                    dg["max_qd"].append(qd)
                if boom is None and (qd > 50.0 or np.linalg.norm(rp - root0) > 0.05 or not np.isfinite(qd)):
                    js = np.argsort(-jump)[:3]
                    boom = dict(step=k, max_qd=qd, root_moved_m=float(np.linalg.norm(rp - root0)),
                                steps_into_chunk=(k - 1) % max(1, A.action_steps) if not teacher else None,
                                top_target_jumps={GROUP_NAMES[j]: round(float(jump[j]), 3) for j in js})
                    top = np.argsort(-np.nan_to_num(np.abs(qv_all), nan=1e12))[:4]
                    boom["fastest_joints"] = {names[j]: round(float(qv_all[j]), 1) for j in top}
                    first = None   # earliest of the ring steps where any joint exceeded 20 rad/s
                    for (kk, qp, qv, qt) in ring:
                        if np.nanmax(np.abs(qv)) > 20.0:
                            j = int(np.nanargmax(np.abs(qv)))
                            first = dict(step=kk, joint=names[j], vel=round(float(qv[j]), 1), pos=round(float(qp[j]), 3),
                                         target=round(float(qt[j]), 3), lo=round(float(LIM_LO[j]), 3),
                                         hi=round(float(LIM_HI[j]), 3))
                            break
                    boom["first_fast"] = first
                    np.savez_compressed(os.path.join(edir, "boom_ep_%03d.npz" % ep["episode"]),
                                        k=np.array([r[0] for r in ring]), q=np.stack([r[1] for r in ring]),
                                        qd=np.stack([r[2] for r in ring]), target=np.stack([r[3] for r in ring]),
                                        names=np.array(names), lo=LIM_LO, hi=LIM_HI)
                    log(f"{shard_tag} ep {ep['episode']}: EXPLOSION at step {k}: {boom}")
                pos, rot, _ = vm.seat_error(vm.inv_T(Tb) @ Tc, geom["rest"])
                seat_hist.append((pos, rot))
                z_hist.append(Tc[2, 3])
                seated_run = seated_run + 1 if (pos < vm.SEAT_POS_TOL_M and rot < vm.SEAT_ROT_TOL_DEG) else 0
                if seated_run >= A.early_stop_steps and not teacher:   # teacher: play the whole clip, as the replay
                    outcome = "seated_early_stop"
                    break
                if Tc[2, 3] < table_z - 0.01 or np.linalg.norm(Tc[:2, 3] - Tb[:2, 3]) > 0.40:
                    outcome = "cube_lost"
                    break
                if k >= A.max_steps:
                    break
            if outcome != "max_steps":
                break
        for _ in range(n_settle):   # hold the last target, then score (as the replay does)
            rgb, Tc, Tb = step(q_last, record)
        pos, rot, sym = vm.seat_error(vm.inv_T(Tb) @ Tc, geom["rest"])
        success = bool(pos < vm.SEAT_POS_TOL_M and rot < vm.SEAT_ROT_TOL_DEG)
        sh = np.array(seat_hist) if seat_hist else np.zeros((1, 2)) + 1e9
        lift = float(max(z_hist) - (Tb @ start_T_base_cube)[2, 3]) if z_hist else 0.0
        seat_video = None
        if ep_mp4 is not None:
            ok = ep_mp4.close()
            if success and ok:
                seat_video = "ep_%03d_spot%s_seated.mp4" % (ep["episode"], str(ep["spot"]).replace(":", "_"))
                os.replace(ep_tmp, os.path.join(edir, seat_video))
            elif os.path.exists(ep_tmp):
                os.remove(ep_tmp)
            ep_mp4 = None
        write_png(rgb, os.path.join(edir, "ep_%03d_spot%s_%s.png" % (ep["episode"], ep["spot"],
                                                                        "seated" if success else "fail")))
        rec = dict(episode=ep["episode"], global_episode=ep["global_episode"], spot=ep["spot"], pose_id=ep.get("pose_id"),
                   start=dict(dx_mm=round(ep["dx_mm"], 2), dy_mm=round(ep["dy_mm"], 2), yaw_deg=round(ep["yaw_deg"], 2)),
                   success=success, outcome=outcome, steps=k,
                   seat_final=dict(pos_mm=pos * 1000, rot_deg=rot, symmetry=sym),
                   seat_best=dict(pos_mm=float(sh[:, 0].min() * 1000), rot_deg=float(sh[np.argmin(sh[:, 0]), 1])),
                   max_lift_mm=round(lift * 1000, 1), wall_s=round(time.time() - t_ep, 1), video=record,
                   seat_video=seat_video,
                   explosion=boom)
        if noise_rng is not None:
            rec["teacher_noise_rad"] = A.teacher_noise
            rec["noise_seed"] = A.noise_seed * 1000 + ep["episode"]
            rec["noise_phases"] = A.noise_phases or "all"
            rec["noisy_steps"] = n_noisy
        if "clip" in ep:
            rec["clip"] = ep["clip"]
            rec["T_world_base_err"] = ep["Twb_err"]
        if dg["target29"]:
            T29, S29 = np.stack(dg["target29"]), np.stack(dg["state29"])
            rec["max_target_jump_rad"] = float(np.abs(np.diff(T29, axis=0)).max()) if len(T29) > 1 else 0.0
            rec["max_track_err_rad"] = float(np.abs(T29 - S29).max())
            extra = {}
            if roll is not None and roll["q39"]:
                extra = dict(roll_q39=np.stack(roll["q39"]), roll_cube_T_base=np.stack(roll["cube_T_base"]),
                             roll_robot_T_base=np.stack(roll["robot_T_base"]), roll_joint_names=np.array(names),
                             roll_hz=np.float32(hz), roll_success=np.bool_(success))
            np.savez_compressed(os.path.join(edir, "diag_ep_%03d.npz" % ep["episode"]),
                                **{k: np.asarray(v) for k, v in dg.items() if len(v)}, **extra)
        episodes.append(rec)
        log(f"{shard_tag} ep {ep['episode']} spot {ep['spot']}: {'SEATED' if success else 'fail'} ({outcome}, {k} steps) "
            f"final {pos * 1000:.1f} mm / {rot:.1f} deg, best {rec['seat_best']['pos_mm']:.1f} mm, lift "
            f"{rec['max_lift_mm']} mm, {rec['wall_s']} s")
        Path(os.path.join(edir, "partial.json")).write_text(
            json.dumps(dict(partial=True, episodes=episodes)),
            encoding="utf-8",
        )

    rollout_s = time.time() - t_rollout
    if policy is not None:
        policy.close()
    video_ok = shard_mp4.close() if shard_mp4 is not None else False
    vstatus, verr = vp.classify_video(shard_mp4 is not None, video_ok, frames_offered,
                                      shard_mp4.reason if shard_mp4 else None,
                                      shard_mp4.detail if shard_mp4 else None, camera="ego_cam")
    succ = sum(e["success"] for e in episodes)
    out = dict(shard=A.shard, task="gr1t2_trophy_seat_gr00t_n1d7", contact_materials=contact,
               condition=("teacher_forced" if teacher else "teacher_clip_starts" if A.teacher_dir else
                          "heldout_poses" if A.start_poses else "randomized_6spots"), seed=A.base_seed,
               num_envs=1, episodes=episodes, successes=succ, success_rate=succ / len(episodes) if episodes else 0.0,
               env_steps=env_steps, rollout_seconds=round(rollout_s, 1),
               env_steps_per_second=round(env_steps / rollout_s, 2) if rollout_s else None,
               policy=dict(checkpoint=A.checkpoint, base_model=A.base_model, action_steps=A.action_steps,
                           action_offset=A.action_offset, max_step_rad=A.max_step_rad or None,
                           blend_steps=A.blend_steps, clamp_limits=A.clamp_limits == "true",
                           steps_with_clamped_targets=n_clamped[0], physics=A.physics, antialiasing=A.aa, image_roundtrip=A.image_roundtrip, policy_seed=A.policy_seed, anchor=A.anchor, state_input=A.state_input, sampling=A.sampling or None,
                           obs_swap=dict(npz=A.obs_npz, image=A.obs_image, state=A.obs_state) if A.obs_npz else None,
                           ensemble_decay=A.ensemble_decay if A.ensemble_decay >= 0 else None,
                           ensemble_newest=A.ensemble_newest == "true",
                           chunk=int(policy.info["horizon"]) if policy else None,
                           infer_s_mean=float(np.mean(infer_times)) if infer_times else None,
                           device=str(policy.info["device"]) if policy else None,
                           gpu_mem_gib=float(policy.info["gpu_mem_gib"]) if policy else None,
                           teacher_dir=A.teacher_dir or None),
               randomization=dict(spots="balanced round-robin over the 6 sheet spots by global episode index",
                                  pos_noise_mm_disc=A.pos_noise_mm, yaw_noise_deg=A.yaw_noise_deg,
                                  yaw_center_deg=scene["cube_start_yaw_deg_demos"]["mean"]),
               success_criterion="final step after a %.1f s hold: cube within %.0f mm and %.0f deg of any of its 24 "
                                 "symmetric seats, relative to the base" % (A.settle_s, vm.SEAT_POS_TOL_M * 1000,
                                                                           vm.SEAT_ROT_TOL_DEG),
               scene=dict(source="replay_gr1t2.py (imported)", sources=scene.get("sources"), mimic="hard",
                          camera=dict(eye=list(R.EGO_EYE), target=list(R.EGO_TARGET), render_px=A.render_px, policy_px=256)),
               sim_settings=dict(antialiasing=A.aa, base_friction=R.base_friction_desc(),
                                 mimic=("usd compliant" if "mimicusd" in PHYS else
                                        f"hard ({R.MIMIC_EDITS['joints']} joints)"),
                                 friction="robot 1.0/0.9, cube 0.9/0.8, table 0.6/0.5", physics=A.physics,
                                 render_px=A.render_px),
               video_status=vstatus, video_error=verr, video_episodes=min(A.video_episodes, len(episodes)),
               hf_hub_offline=os.environ.get("HF_HUB_OFFLINE"))
    Path(os.path.join(A.output_dir, "eval", shard_tag + ".json")).write_text(
        json.dumps(out, indent=1),
        encoding="utf-8",
    )
    log(f"{shard_tag}: {succ}/{len(episodes)} seated; {env_steps} env steps in {rollout_s:.0f}s; "
        f"policy {out['policy']['infer_s_mean']} s/inference; video {vstatus}")
    env.close()
    return 0


if __name__ == "__main__":
    _code = 1
    try:
        _code = main() or 0
    except BaseException:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        _code = 1
    finally:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except BaseException:  # noqa: BLE001
            pass
        os._exit(_code)
