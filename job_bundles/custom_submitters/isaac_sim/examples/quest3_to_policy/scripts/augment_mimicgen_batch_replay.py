"""Replay MANY planned GR1T2 trophy episodes in ONE Isaac Lab session (augmentation step), verifying each one exactly
like replay_gr1t2.py: same scene (replay_gr1t2's config: plain table, kinematic base, hard mimic, friction, ego
camera), same JointPositionAction, same verify_metrics.compute_verify success criterion.

Kit boots once. Each entry of --batch-file (a directory holding gr1t2.npz) is one episode: env.reset(), the cube
written to that entry's start pose, the robot to its first joint target, then the trajectory plus the settle hold.
Entries are named <clip>__s<NN>__<profile>; once a sample (<clip>__s<NN>) seated and stays, its later profiles
are skipped. Per entry, <output-dir>/<entry>/ holds verify.json, replay_log.npz (compact: no per-link poses) and
ego_<size>.mp4. batch_summary.json is rewritten after every episode, so a killed session keeps what it finished.

Usage (inside replay_guard.sh):
  python augment_replay.py --batch-file AUG/CLIP/batch.txt --trophy-dir TROPHY --output-dir AUG/CLIP/replay \
      [--mimic hard] [--video true] [--video-size 256] [--settle-s 1.5]
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

ap = argparse.ArgumentParser()
ap.add_argument("--batch-file", required=True)
ap.add_argument("--trophy-dir", required=True)
ap.add_argument("--output-dir", required=True)
ap.add_argument("--mimic", default="hard", choices=["hard", "usd"])
ap.add_argument("--video", default="true", choices=["true", "false"])
ap.add_argument("--video-size", type=int, default=256)
ap.add_argument("--render-size", type=int, default=640,
                help="Camera render size, box-downsampled (PIL BOX) to --video-size, exactly as replay_gr1t2.py's "
                     "640 -> 256 small writer and the GR00T eval. 0 = render natively at --video-size (augfull's "
                     "augmented episodes were made that way, before this default).")
ap.add_argument("--settle-s", type=float, default=1.5)
ap.add_argument("--max-entries", type=int, default=0, help="Stop after this many episodes (0 = all).")
ap.add_argument("--aa", default="FXAA", choices=["DLSS", "FXAA", "TAA", "DLAA", "Off"])
ap.add_argument("--warmup-renders", type=int, default=10,
                help="Renders after each episode reset, before recording (clears the renderer's temporal history).")
A, REST = ap.parse_known_args()
ENTRIES = [ln.strip() for ln in Path(A.batch_file).read_text(encoding="utf-8").splitlines() if ln.strip()]
if not ENTRIES:
    print("[augment] empty batch: nothing to replay", flush=True)
    os.makedirs(A.output_dir, exist_ok=True)
    Path(os.path.join(A.output_dir, "batch_summary.json")).write_text(
        json.dumps(dict(entries=[], seated_samples=[])),
        encoding="utf-8",
    )
    os._exit(0)

# replay_gr1t2 parses its own CLI and launches Kit at import: hand it the first entry.
sys.argv = [os.path.join(HERE, "augment_mimicgen_replay.py"), "--clip-dir", ENTRIES[0], "--trophy-dir", A.trophy_dir,
            "--output-dir", A.output_dir, "--mimic", A.mimic, "--video", A.video,
            "--video-size", str(A.video_size), "--small-size", str(A.video_size),
            "--settle-s", str(A.settle_s), "--aa", A.aa] + REST
import augment_mimicgen_replay as RG  # noqa: E402  (boots Kit)

np, torch = RG.np, RG.torch
from PIL import Image  # noqa: E402


def log(msg):
    print(f"[augment] {msg}", flush=True)


def load(entry):
    d = dict(np.load(os.path.join(entry, "gr1t2.npz"), allow_pickle=False))
    return d, [str(x) for x in d["joint_names"]], d["q"].astype(np.float32)


def main():
    out_root = os.path.abspath(A.output_dir)
    os.makedirs(out_root, exist_ok=True)
    d0, names, Q0 = load(ENTRIES[0])
    hz = float(d0["control_hz"])
    geom = RG.vm.load_geometry(os.path.join(A.trophy_dir, "hulls.npz"))
    work = os.path.join(out_root, "_usd")
    os.makedirs(work, exist_ok=True)
    base_usd, cube_usd = os.path.join(work, "trophy_base.usda"), os.path.join(work, "trophy_cube.usda")
    RG.part_layer(os.path.join(A.trophy_dir, "trophy.usda"), "TrophyBase", base_usd)
    RG.part_layer(os.path.join(A.trophy_dir, "trophy.usda"), "DeadlineCloudCube", cube_usd)
    T_wb = d0["T_world_base"].astype(np.float64)
    drop = 0.001

    cfg = RG.TrophyReplayEnvCfg()
    if A.mimic == "hard":
        cfg.scene.replicate_physics = False
        cfg.events.mimic_hard = RG.EventTerm(func=RG.set_mimic_compliance, mode="prestartup",
                                             params={"natural_frequency": 0.0, "damping_ratio": 0.0})
    cfg.sim.device = getattr(RG.ARGS, "device", None) or cfg.sim.device
    cfg.scene.trophy_base.spawn.usd_path = base_usd
    cfg.scene.cube.spawn.usd_path = cube_usd
    cfg.scene.trophy_base.init_state = RG.RigidObjectCfg.InitialStateCfg(
        pos=tuple(T_wb[:3, 3]), rot=RG.ilc.quat(RG.mat_to_quat_wxyz(T_wb[:3, :3])))
    T_wc0 = T_wb @ d0["cube_start_base"]
    cfg.scene.cube.init_state = RG.RigidObjectCfg.InitialStateCfg(
        pos=tuple(T_wc0[:3, 3] + [0, 0, drop]), rot=RG.ilc.quat(RG.mat_to_quat_wxyz(T_wc0[:3, :3])))
    cfg.scene.robot.init_state.joint_pos = {n: float(v) for n, v in zip(names, Q0[0])}
    cfg.actions.joints.joint_names = names
    cfg.episode_length_s = 1.0e6   # never time out mid-batch (a timeout reset would move the cube)
    want_video = A.video == "true"
    if not want_video:
        cfg.scene.ego_cam = None
    else:
        cfg.scene.ego_cam.height = cfg.scene.ego_cam.width = A.render_size or A.video_size
        cfg.scene.ego_cam.offset.rot = RG.ilc.quat(RG.look_at_quat_world(RG.EGO_EYE, RG.EGO_TARGET))
    log(f"render: {RG.ilc.set_render_settings(cfg, A.aa, cameras=[cfg.scene.ego_cam])}")
    env = RG.ManagerBasedRLEnv(cfg=cfg)
    env.reset()
    if A.mimic == "hard" and RG.MIMIC_EDITS["joints"] == 0:
        log("ERROR: --mimic hard found no PhysxMimicJointAPI attributes under the robot")
        return 2
    robot, cube, base = env.scene["robot"], env.scene["cube"], env.scene["trophy_base"]
    if list(env.action_manager.get_term("joints")._joint_names) != names:
        log("ERROR: action joint order mismatch")
        return 2
    jidx = [robot.data.joint_names.index(n) for n in names]
    link_names = [n for n in robot.data.body_names if n in geom["links"]]
    lidx = [robot.data.body_names.index(n) for n in link_names]
    rh = robot.data.body_names.index("right_hand_pitch_link")
    n_settle = int(round(A.settle_s * hz))
    log(f"Kit up; {len(ENTRIES)} entries, mimic {A.mimic} ({RG.MIMIC_EDITS['joints']} joints), video {want_video}")

    results, seated_samples = [], set()
    t_batch = time.time()
    done = 0
    for entry in ENTRIES:
        name = os.path.basename(os.path.normpath(entry))
        sample = name.rsplit("__", 1)[0]
        if sample in seated_samples:
            results.append(dict(entry=name, skipped="an earlier profile of this sample seated"))
            continue
        if A.max_entries and done >= A.max_entries:
            break
        t0 = time.time()
        d, nm, Q = load(entry)
        if nm != names or abs(float(d["control_hz"]) - hz) > 1e-9 or not np.isfinite(Q).all():
            results.append(dict(entry=name, error="joint names / rate / finite check failed"))
            continue
        # Episode reset. The entry's cube start becomes the cube's DEFAULT root state before env.reset(), so the
        # reset event (reset_scene_to_default) places it and the reset re-renders show it. Teleporting it after
        # the reset (write_root_pose_to_sim alone) left the previous episode's cube drawn as a ghost in the ego
        # video for ~2-4 s (aug debug run A1), though physics had it right.
        T_wc = T_wb @ d["cube_start_base"]
        qw = RG.mat_to_quat_wxyz(T_wc[:3, :3])
        origin = env.scene.env_origins[0]
        pose = torch.tensor([[*(T_wc[:3, 3] + [0, 0, drop]), *RG.ilc.quat(qw)]], dtype=torch.float32, device=env.device)
        RG.ilc.set_default_root_pose(cube, (pose[0, :3] - origin).tolist(), qw)
        env.reset()
        cube.write_root_pose_to_sim(pose)
        cube.write_root_velocity_to_sim(torch.zeros((1, 6), device=env.device))
        jp = RG.ilc.tensor(robot.data.default_joint_pos).clone()
        jp[0, jidx] = torch.as_tensor(Q[0], device=env.device)
        robot.write_joint_state_to_sim(jp, torch.zeros_like(jp))
        robot.set_joint_position_target(jp)
        env.scene.write_data_to_sim()
        env.sim.forward()
        # The RTX renderer's temporal accumulation keeps a translucent copy of the previous episode's cube for
        # ~60 frames after a teleport (aug debug runs A1/A2: physics right, video ghosted). Render it out first.
        if want_video:
            for _ in range(A.warmup_renders):
                env.sim.render()
        out = os.path.join(out_root, name)
        os.makedirs(out, exist_ok=True)
        writer = RG.Mp4Writer(os.path.join(out, f"ego_{A.video_size}.mp4"), int(round(hz))) if want_video else None
        rec = {k: [] for k in ("T_cube", "T_base", "T_rhand", "T_links", "q_target", "q_actual")}
        QL = d["q_label"].astype(np.float32) if "q_label" in d else None   # DART expert labels
        steps = len(Q) + n_settle
        frames = 0
        for k in range(steps):
            a = torch.as_tensor(Q[min(k, len(Q) - 1)], device=env.device).unsqueeze(0)
            env.step(a)
            rec["T_cube"].append(RG.sim_pose_to_T(cube.data.root_link_pose_w))
            rec["T_base"].append(RG.sim_pose_to_T(base.data.root_link_pose_w))
            bp = RG.ilc.pose_wxyz(RG.ilc.tensor(robot.data.body_link_pose_w)[0].cpu().numpy())
            rec["T_rhand"].append(RG.pose_to_T(bp[rh]))
            rec["T_links"].append(RG.pose_to_T(bp[lidx]))
            rec["q_target"].append(Q[min(k, len(Q) - 1)])
            rec["q_actual"].append(RG.ilc.tensor(robot.data.joint_pos)[0, jidx].cpu().numpy())
            if writer is not None:
                rgb = RG.ilc.tensor(env.scene["ego_cam"].data.output["rgb"])[0, ..., :3].cpu().numpy().astype(np.uint8)
                if rgb.shape[0] != A.video_size:
                    rgb = np.asarray(Image.fromarray(rgb).resize((A.video_size, A.video_size), Image.BOX))
                writer.add(rgb)
                frames += 1
        video_ok = writer.close() if writer is not None else False
        ph = np.concatenate([d["phase"], np.full(n_settle, d["phase"][-1])])
        eh = np.concatenate([d["expect_held"], np.zeros(n_settle, bool)])
        log_ = dict(t=np.arange(steps) / hz, link_names=np.array(link_names), phase=ph, expect_held=eh,
                    **{k: np.array(v) for k, v in rec.items()})
        res = RG.vm.compute_verify(log_, geom, float(d["table_top_z_world"]), stride=2)
        meta = json.loads(str(d["meta"])) if "meta" in d else {}
        res.update(clip=name, engine="isaaclab (augment batch)", control_hz=hz, settle_s=A.settle_s,
                   trajectory_steps=len(Q), video_ok=bool(video_ok), video_frames=frames,
                   videos=[f"ego_{A.video_size}.mp4"] if video_ok else [],
                   camera=dict(prim="EgoCam", sizes=[A.render_size or A.video_size, A.video_size]),
                   scene=dict(table="static box 2.474 x 0.762, top 0.994 m (packing table footprint), no props",
                              base="kinematic (Stage A stationary)",
                              friction="robot 1.0/0.9, cube 0.9/0.8, table 0.6/0.5", antialiasing=A.aa,
                              base_friction=RG.base_friction_desc(),
                              mimic=(f"hard ({RG.MIMIC_EDITS['joints']} joints)" if A.mimic == "hard" else "usd")),
                   seat_symmetry_planned=int(d["seat_symmetry"]), wall_s=time.time() - t0, plan_meta=meta,
                   augment=meta.get("augment"), versions=RG.versions())
        log_.pop("T_links")   # compact log: the dataset needs q / poses only
        if QL is not None:
            log_["q_label"] = np.array([QL[min(k, len(QL) - 1)] for k in range(steps)])
        np.savez_compressed(os.path.join(out, "replay_log.npz"), **log_)
        Path(os.path.join(out, "verify.json")).write_text(json.dumps(res, indent=1), encoding="utf-8")
        ok = bool(res["seated"] and res["seated_stays"])
        if ok:
            seated_samples.add(sample)
        done += 1
        results.append(dict(entry=name, sample=sample, seated=ok, pos_mm=res["seat_final"]["pos_mm"],
                            rot_deg=res["seat_final"]["rot_deg"], held=res["grasp_held_fraction"],
                            wall_s=res["wall_s"], augment=res["augment"]))
        with open(os.path.join(out_root, "batch_summary.json"), "w", encoding="utf-8") as fh:
            json.dump(dict(entries=results, seated_samples=sorted(seated_samples), episodes=done,
                           wall_s=time.time() - t_batch), fh, indent=1)
        log(f"{name}: seated={ok} pos {res['seat_final']['pos_mm']:.2f} mm rot {res['seat_final']['rot_deg']:.2f} "
            f"held {res['grasp_held_fraction']:.2f} ({res['wall_s']:.0f}s; {done} episodes, "
            f"{len(seated_samples)} seated samples, {time.time() - t_batch:.0f}s)")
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
