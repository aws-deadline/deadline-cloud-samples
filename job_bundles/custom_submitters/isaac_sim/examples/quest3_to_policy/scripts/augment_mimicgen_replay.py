#!/usr/bin/env python3
"""Replay one retargeted GR1T2 trophy clip (gr1t2.npz) in Isaac Lab 2.3.2 or 3.0, headless, and verify the seat.

Scene = Isaac-PickPlace-GR1T2-Abs-v0's (isaaclab_tasks v2.3.2 pickplace_gr1t2_env_cfg.py): the packing table at
(0, 0.55, 0), GR1T2_HIGH_PD_CFG at (0, 0, 0.93) yawed +90 deg, ground plane, dome light, sim dt 1/120 with
decimation 6 (20 Hz control). Differences, all deliberate:
  * the action is a JointPositionAction on gr1t2.npz's joint_names (arms, waist, all 22 hand joints) instead of
    the Pink IK action: the IK was solved offline (same Pink tasks), so the replay plays joint targets and no
    USD->URDF conversion or Pink import happens on the worker;
  * the steering wheel is replaced by the trophy: assets/build/trophy.usda's TrophyBase and DeadlineCloudCube
    prims, each spawned as its own RigidObject through a two-line wrapper layer (Isaac Lab spawns a file's
    default prim, and trophy.usda holds both bodies under /World);
  * an ego camera at the Isaac Lab GR1T2 robot_pov_cam pose (exhaustpipe_gr1t2_base_env_cfg.py), rendered square
    at --video-size and downsampled to --small-size for the GR00T-style 256 px stream.

Writes, under --output-dir/<clip>/: verify.json, replay_log.npz, ego_<small>.mp4, ego_<big>.mp4, final.png.
Exit codes: 0 = replay ran (seated or not, see verify.json), 2 = bad inputs, 1 = crash, 4 = video requested but
the camera produced no frames (video_policy).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

from isaaclab.app import AppLauncher
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import video_policy as vp  # noqa: E402
import augment_mimicgen_verify_metrics as vm  # noqa: E402


def parse_args():
    p = argparse.ArgumentParser(description="Replay a GR1T2 trophy clip and verify the seat.")
    p.add_argument("--clip-dir", required=True, help="Directory holding gr1t2.npz for this clip.")
    p.add_argument("--trophy-dir", required=True, help="trophy.usda, rest_pose.json, hulls.npz.")
    p.add_argument("--demo-dir", default="", help="Step 1's demos/<clip>/ (build_summary.json flags are copied "
                                                  "into verify.json).")
    p.add_argument("--output-dir", required=True)
    p.add_argument("--settle-s", type=float, default=1.5, help="Hold the last target this long, then score.")
    p.add_argument("--video", default="true", choices=["true", "false"])
    p.add_argument("--video-size", type=int, default=640)
    p.add_argument("--small-size", type=int, default=256)
    p.add_argument("--grasp-only", action="store_true",
                   help="Grasp test: play the clip only through its lift phase, then hold --hold-s with the cube "
                        "expected in hand (scores grasp_held_fraction and finger contacts; the seat is not tried).")
    p.add_argument("--hold-s", type=float, default=2.0)
    p.add_argument("--mimic", default="hard", choices=["hard", "usd"],
                   help="hard: make the finger mimic joints rigid couplings (naturalFrequency = dampingRatio = 0, "
                        "PhysX's hard-constraint setting), as the Fourier hand's linkage is. usd: keep the asset's "
                        "compliant values (17184 / 558), under which the intermediate links bend back ~0.55 rad "
                        "against the cube while the proximal joints track, so pad contacts carry almost no load.")
    p.add_argument("--aa", default="FXAA", choices=["DLSS", "FXAA", "TAA", "DLAA", "Off"],
                   help="RTX anti-aliasing. FXAA (default) has no temporal history: with DLSS a teleported cube left "
                        "a translucent ghost for ~60 frames in batched augmentation episodes.")
    p.add_argument("--base-friction", default="0.3,0.3,min",
                   help="Trophy base physics material: static,dynamic,combine. Default 0.3,0.3,min: PLA on PLA, and "
                        "'min' makes every cube-base contact use it, while cube-finger contacts keep their own friction. "
                        "The asset's PLA (0.6/0.5, average) with the cube's 0.9/0.8 gave about 0.75 and a +-3 mm "
                        "capture window. 'usd' keeps the asset's material.")
    p.add_argument("--metric-stride", type=int, default=2,
                   help="Score penetrations on every Nth step (the seat is scored on every step).")
    AppLauncher.add_app_launcher_args(p)
    return p.parse_args()


ARGS = parse_args()
ARGS.headless = True
ARGS.enable_cameras = ARGS.video == "true"
# Isaac Lab 3.0's AppLauncher reads a "video" launcher setting (MoviePy recording) from the namespace it
# gets, which this script's own --video option would trigger. Isaac Lab 2.x ignores the key.
app_launcher = AppLauncher(argparse.Namespace(**{k: v for k, v in vars(ARGS).items() if k != "video"}))
simulation_app = app_launcher.app

# --- everything below needs Kit running -------------------------------------
import numpy as np  # noqa: E402
import torch  # noqa: E402
from pxr import Sdf, Usd, UsdGeom, UsdPhysics, UsdShade  # noqa: E402

import isaaclab.envs.mdp as mdp  # noqa: E402
import isaaclab.sim as sim_utils  # noqa: E402
from isaaclab.assets import ArticulationCfg, AssetBaseCfg, RigidObjectCfg  # noqa: E402
from isaaclab.envs import ManagerBasedRLEnv, ManagerBasedRLEnvCfg  # noqa: E402
from isaaclab.envs.mdp.actions.actions_cfg import JointPositionActionCfg  # noqa: E402
from isaaclab.managers import EventTermCfg as EventTerm  # noqa: E402
from isaaclab.managers import ObservationGroupCfg as ObsGroup  # noqa: E402
from isaaclab.managers import ObservationTermCfg as ObsTerm  # noqa: E402
from isaaclab.managers import SceneEntityCfg  # noqa: E402
from isaaclab.managers import TerminationTermCfg as DoneTerm  # noqa: E402
from isaaclab.scene import InteractiveSceneCfg  # noqa: E402
from isaaclab.sensors import CameraCfg  # noqa: E402
from isaaclab.sim.spawners.from_files.from_files_cfg import UsdFileCfg  # noqa: E402
from isaaclab.utils import configclass  # noqa: E402

from isaaclab_assets.robots.fourier import GR1T2_HIGH_PD_CFG  # noqa: E402

import isaaclab_compat as ilc  # noqa: E402  (Isaac Lab 2.x / 3.0 quaternion order, data access, render cfg)
from mp4_writer import Mp4Writer, write_png  # noqa: E402


def log(msg):
    print(f"[replay] {msg}", flush=True)


def _parse_base_friction(v):
    if v in ("", "usd"):
        return None
    sf, df, mode = v.split(",")
    if mode not in ("average", "min", "multiply", "max"):
        raise SystemExit(f"--base-friction combine mode {mode!r}")
    return float(sf), float(df), mode


BASE_FRICTION = _parse_base_friction(ARGS.base_friction)


def part_layer(trophy_usda, part, out_path):
    """A layer whose default prim references one rigid body of trophy.usda, with its physics material rebound
    (bindings to /World/Looks fall outside the referenced subtree and would be dropped)."""
    st = Usd.Stage.CreateNew(out_path)
    UsdGeom.SetStageUpAxis(st, UsdGeom.Tokens.z)
    UsdGeom.SetStageMetersPerUnit(st, 1.0)
    root = st.DefinePrim("/Part", "Xform")
    st.SetDefaultPrim(root)
    root.GetReferences().AddReference(os.path.abspath(trophy_usda), Sdf.Path(f"/World/{part}"))
    looks = st.DefinePrim("/Part/Looks", "Scope")
    looks.GetReferences().AddReference(os.path.abspath(trophy_usda), Sdf.Path("/World/Looks"))
    mat = UsdShade.Material(st.GetPrimAtPath("/Part/Looks/PLA"))
    n = 0
    for prim in Usd.PrimRange(root):
        if prim.HasAPI(UsdPhysics.CollisionAPI):
            UsdShade.MaterialBindingAPI.Apply(prim).Bind(mat, UsdShade.Tokens.weakerThanDescendants, "physics")
            n += 1
    if not root.HasAPI(UsdPhysics.RigidBodyAPI) or n == 0:
        raise RuntimeError(f"{trophy_usda}:/World/{part} has no rigid body or no colliders")
    if part == "TrophyBase" and BASE_FRICTION is not None:
        sf, df, mode = BASE_FRICTION
        mp = mat.GetPrim()
        UsdPhysics.MaterialAPI.Apply(mp)
        mp.GetAttribute("physics:staticFriction").Set(float(sf))
        mp.GetAttribute("physics:dynamicFriction").Set(float(df))
        mp.AddAppliedSchema("PhysxMaterialAPI")
        mp.CreateAttribute("physxMaterial:frictionCombineMode", Sdf.ValueTypeNames.Token).Set(mode)
    st.GetRootLayer().Save()
    return n


def mat_to_quat_wxyz(Rm):
    from scipy.spatial.transform import Rotation as R  # Isaac's python ships scipy
    x, y, z, w = R.from_matrix(Rm).as_quat()
    return (float(w), float(x), float(y), float(z))


def pose_to_T(p):
    """(..., 7) [x y z qw qx qy qz] -> (..., 4, 4)."""
    p = np.asarray(p, dtype=np.float64)
    w, x, y, z = p[..., 3], p[..., 4], p[..., 5], p[..., 6]
    T = np.zeros(p.shape[:-1] + (4, 4))
    T[..., 0, 0] = 1 - 2 * (y * y + z * z)
    T[..., 0, 1] = 2 * (x * y - z * w)
    T[..., 0, 2] = 2 * (x * z + y * w)
    T[..., 1, 0] = 2 * (x * y + z * w)
    T[..., 1, 1] = 1 - 2 * (x * x + z * z)
    T[..., 1, 2] = 2 * (y * z - x * w)
    T[..., 2, 0] = 2 * (x * z - y * w)
    T[..., 2, 1] = 2 * (y * z + x * w)
    T[..., 2, 2] = 1 - 2 * (x * x + y * y)
    T[..., :3, 3] = p[..., :3]
    T[..., 3, 3] = 1
    return T


def sim_pose_to_T(pose_w, i=0):
    """Env i's pose from an Isaac Lab (num_envs, 7) pose property (either quaternion order) -> (4, 4)."""
    return pose_to_T(ilc.pose_wxyz(ilc.tensor(pose_w)[i].cpu().numpy()))


RIGID = dict(solver_position_iteration_count=16, solver_velocity_iteration_count=4,
             max_depenetration_velocity=0.5)
TABLE_TOP_Z = 0.994
# Stage A: the base is stationary (kinematic, sitting on the table); contacts with it are still scored.
BASE_RIGID = dict(RIGID, kinematic_enabled=True)
# Ego camera like GR00T's GR1 ego view: at the head, looking down at the table workspace in front of the robot
# (look-at, world frame, robot root at the origin facing +Y). Square, ~80 deg horizontal FOV.
EGO_EYE = (0.0, 0.13, 1.55)
EGO_TARGET = (0.05, 0.40, 0.99)
EGO_FOCAL_MM = 12.5


def look_at_quat_world(eye, target):
    """wxyz for Isaac Lab's "world" camera convention (+X forward, +Z up)."""
    import numpy as _np
    x = _np.asarray(target, float) - _np.asarray(eye, float)
    x /= _np.linalg.norm(x)
    y = _np.cross([0.0, 0.0, 1.0], x)
    y /= _np.linalg.norm(y)
    z = _np.cross(x, y)
    return mat_to_quat_wxyz(_np.column_stack([x, y, z]))
COLLISION = dict(contact_offset=0.002, rest_offset=0.0)


@configclass
class TrophySceneCfg(InteractiveSceneCfg):
    # A plain table: a static box with the PickPlace packing table's footprint and collider top (0.994 m), so the
    # scene holds only the table, the trophy base and the cube, as in the capture. packing_table.usd brought a
    # rigid crate (container_h20) that overlapped the trophy and shoved the base 67 mm at the first steps.
    table = AssetBaseCfg(
        prim_path="/World/envs/env_.*/Table",
        init_state=AssetBaseCfg.InitialStateCfg(pos=[0.0, 0.55, TABLE_TOP_Z / 2], rot=ilc.quat((1.0, 0.0, 0.0, 0.0))),
        spawn=sim_utils.CuboidCfg(
            size=(2.474, 0.762, TABLE_TOP_Z),
            collision_props=sim_utils.CollisionPropertiesCfg(contact_offset=0.002, rest_offset=0.0),
            physics_material=sim_utils.RigidBodyMaterialCfg(static_friction=0.6, dynamic_friction=0.5),
            visual_material=sim_utils.PreviewSurfaceCfg(diffuse_color=(0.72, 0.70, 0.66), roughness=0.8)),
    )
    trophy_base = RigidObjectCfg(
        prim_path="{ENV_REGEX_NS}/TrophyBase",
        spawn=UsdFileCfg(usd_path="SET_AT_RUNTIME", rigid_props=sim_utils.RigidBodyPropertiesCfg(**BASE_RIGID),
                         collision_props=sim_utils.CollisionPropertiesCfg(**COLLISION)),
    )
    cube = RigidObjectCfg(
        prim_path="{ENV_REGEX_NS}/DeadlineCloudCube",
        spawn=UsdFileCfg(usd_path="SET_AT_RUNTIME", rigid_props=sim_utils.RigidBodyPropertiesCfg(**RIGID),
                         collision_props=sim_utils.CollisionPropertiesCfg(**COLLISION)),
    )
    robot: ArticulationCfg = GR1T2_HIGH_PD_CFG.replace(
        prim_path="/World/envs/env_.*/Robot",
        spawn=GR1T2_HIGH_PD_CFG.spawn.replace(usd_path=ilc.isaac_asset(GR1T2_HIGH_PD_CFG.spawn.usd_path)),
        init_state=ArticulationCfg.InitialStateCfg(pos=(0, 0, 0.93), rot=ilc.quat((0.7071, 0, 0, 0.7071)),
                                                   joint_pos={".*": 0.0}, joint_vel={".*": 0.0}),
    )
    ego_cam = CameraCfg(
        prim_path="{ENV_REGEX_NS}/EgoCam",
        update_period=0.0,
        height=640,
        width=640,
        data_types=["rgb"],
        spawn=sim_utils.PinholeCameraCfg(focal_length=EGO_FOCAL_MM, clipping_range=(0.05, 3.0)),
        offset=CameraCfg.OffsetCfg(pos=EGO_EYE, rot=ilc.quat((1.0, 0.0, 0.0, 0.0)), convention="world"),   # rot set at runtime
    )
    ground = AssetBaseCfg(prim_path="/World/GroundPlane", spawn=ilc.ground_plane_cfg())
    light = AssetBaseCfg(prim_path="/World/light",
                         spawn=sim_utils.DomeLightCfg(color=(0.75, 0.75, 0.75), intensity=3000.0))


@configclass
class ActionsCfg:
    joints = JointPositionActionCfg(asset_name="robot", joint_names=["SET_AT_RUNTIME"], scale=1.0,
                                    use_default_offset=False, preserve_order=True)


@configclass
class ObservationsCfg:
    @configclass
    class PolicyCfg(ObsGroup):
        joint_pos = ObsTerm(func=mdp.joint_pos, params={"asset_cfg": SceneEntityCfg("robot")})

        def __post_init__(self):
            self.enable_corruption = False
            self.concatenate_terms = False

    policy: PolicyCfg = PolicyCfg()


@configclass
class TerminationsCfg:
    time_out = DoneTerm(func=mdp.time_out, time_out=True)


MIMIC_EDITS = {"joints": 0}


def set_mimic_compliance(env, env_ids, natural_frequency=0.0, damping_ratio=0.0, root="/World/envs/env_0/Robot"):
    """prestartup (USD-level, before PhysX parses the stage): set every PhysxMimicJointAPI compliance on the robot."""
    import omni.usd
    stage = omni.usd.get_context().get_stage()
    for prim in stage.Traverse():
        if not str(prim.GetPath()).startswith(root):
            continue
        hit = False
        for a in prim.GetAttributes():
            n = a.GetName()
            if n.startswith("physxMimicJoint:") and n.endswith(":naturalFrequency"):
                a.Set(float(natural_frequency))
                hit = True
            elif n.startswith("physxMimicJoint:") and n.endswith(":dampingRatio"):
                a.Set(float(damping_ratio))
        MIMIC_EDITS["joints"] += int(hit)


@configclass
class EventCfg:
    reset_all = EventTerm(func=mdp.reset_scene_to_default, mode="reset")
    # Contact friction. The GR1T2 USD binds no physics material to its hull colliders (PhysX default 0.5), and
    # the Fourier fingertips are rubber-padded: robot 1.0 / 0.9, cube 0.9 / 0.8 (PLA on rubber), averaged by PhysX.
    robot_friction = EventTerm(func=mdp.randomize_rigid_body_material, mode="startup",
                               params={"asset_cfg": SceneEntityCfg("robot"), "static_friction_range": (1.0, 1.0),
                                       "dynamic_friction_range": (0.9, 0.9), "restitution_range": (0.0, 0.0),
                                       "num_buckets": 1})
    cube_friction = EventTerm(func=mdp.randomize_rigid_body_material, mode="startup",
                              params={"asset_cfg": SceneEntityCfg("cube"), "static_friction_range": (0.9, 0.9),
                                      "dynamic_friction_range": (0.8, 0.8), "restitution_range": (0.0, 0.0),
                                      "num_buckets": 1})


@configclass
class TrophyReplayEnvCfg(ManagerBasedRLEnvCfg):
    scene: TrophySceneCfg = TrophySceneCfg(num_envs=1, env_spacing=2.5, replicate_physics=True)
    observations: ObservationsCfg = ObservationsCfg()
    actions: ActionsCfg = ActionsCfg()
    terminations: TerminationsCfg = TerminationsCfg()
    events: EventCfg = EventCfg()
    commands = None
    rewards = None
    curriculum = None

    def __post_init__(self):
        self.decimation = 6
        self.episode_length_s = 60.0
        self.sim.dt = 1 / 120
        self.sim.render_interval = self.decimation
        self.num_rerenders_on_reset = 3


def main():
    args = ARGS
    clip_npz = os.path.join(args.clip_dir, "gr1t2.npz")
    clip = os.path.basename(os.path.normpath(args.clip_dir))
    out = os.path.join(os.path.abspath(args.output_dir), clip)
    os.makedirs(out, exist_ok=True)
    trophy_usda = os.path.join(args.trophy_dir, "trophy.usda")
    for f in (clip_npz, trophy_usda, os.path.join(args.trophy_dir, "hulls.npz")):
        if not os.path.isfile(f):
            log(f"ERROR: missing input {f}")
            return 2
    d = dict(np.load(clip_npz, allow_pickle=False))
    names = [str(x) for x in d["joint_names"]]
    Q = d["q"].astype(np.float32)
    if not np.isfinite(Q).all():
        log("ERROR: non-finite joint targets in gr1t2.npz")
        return 2
    hz = float(d["control_hz"])
    phase_arr, held_arr = d["phase"].copy(), d["expect_held"].copy()
    if args.grasp_only:
        lift = list(d["phase_names"]).index("lift")
        k_end = int(np.flatnonzero(phase_arr == lift)[-1]) + 1
        Q, phase_arr, held_arr = Q[:k_end], phase_arr[:k_end], held_arr[:k_end]
        args.settle_s = args.hold_s
    geom = vm.load_geometry(os.path.join(args.trophy_dir, "hulls.npz"))

    # trophy parts, spawned at their planned world poses
    work = os.path.join(out, "_usd")
    os.makedirs(work, exist_ok=True)
    base_usd, cube_usd = os.path.join(work, "trophy_base.usda"), os.path.join(work, "trophy_cube.usda")
    part_layer(trophy_usda, "TrophyBase", base_usd)
    part_layer(trophy_usda, "DeadlineCloudCube", cube_usd)
    T_wb = d["T_world_base"].astype(np.float64)
    T_wc = T_wb @ d["cube_start_base"]
    drop = 0.001

    cfg = TrophyReplayEnvCfg()
    if args.mimic == "hard":
        cfg.scene.replicate_physics = False   # Isaac Lab refuses USD-level (prestartup) edits on replicated scenes
        cfg.events.mimic_hard = EventTerm(func=set_mimic_compliance, mode="prestartup",
                                          params={"natural_frequency": 0.0, "damping_ratio": 0.0})
    if abs(1.0 / (cfg.sim.dt * cfg.decimation) - hz) > 1e-6:
        log(f"ERROR: gr1t2.npz control_hz {hz} != env {1.0 / (cfg.sim.dt * cfg.decimation)}")
        return 2
    cfg.sim.device = args.device if getattr(args, "device", None) else cfg.sim.device
    cfg.scene.trophy_base.spawn.usd_path = base_usd
    cfg.scene.cube.spawn.usd_path = cube_usd
    cfg.scene.trophy_base.init_state = RigidObjectCfg.InitialStateCfg(
        pos=tuple(T_wb[:3, 3]), rot=ilc.quat(mat_to_quat_wxyz(T_wb[:3, :3])))
    cfg.scene.cube.init_state = RigidObjectCfg.InitialStateCfg(
        pos=tuple(T_wc[:3, 3] + [0, 0, drop]), rot=ilc.quat(mat_to_quat_wxyz(T_wc[:3, :3])))
    cfg.scene.robot.init_state.joint_pos = {n: float(v) for n, v in zip(names, Q[0])}
    cfg.actions.joints.joint_names = names
    n_settle = int(round(args.settle_s * hz))
    cfg.episode_length_s = (len(Q) + n_settle) / hz + 5.0
    if args.video != "true":
        cfg.scene.ego_cam = None
    else:
        cfg.scene.ego_cam.height = cfg.scene.ego_cam.width = args.video_size
        cfg.scene.ego_cam.offset.rot = ilc.quat(look_at_quat_world(EGO_EYE, EGO_TARGET))
    ilc.set_render_settings(cfg, args.aa, cameras=[cfg.scene.ego_cam])

    env = ManagerBasedRLEnv(cfg=cfg)
    env.reset()
    if args.mimic == "hard":
        log(f"mimic: {MIMIC_EDITS['joints']} mimic joints set rigid (naturalFrequency = dampingRatio = 0)")
        if MIMIC_EDITS["joints"] == 0:
            log("ERROR: --mimic hard found no PhysxMimicJointAPI attributes under the robot")
            return 2
    robot, cube, base = env.scene["robot"], env.scene["cube"], env.scene["trophy_base"]
    # joint order check: the action term must drive exactly these names, in this order
    term = env.action_manager.get_term("joints")
    if list(term._joint_names) != names:
        log(f"ERROR: action joint order mismatch: {term._joint_names[:5]}... vs {names[:5]}...")
        return 2
    jidx = [robot.data.joint_names.index(n) for n in names]
    link_names = [n for n in robot.data.body_names if n in geom["links"]]
    lidx = [robot.data.body_names.index(n) for n in link_names]
    rh = robot.data.body_names.index("right_hand_pitch_link")
    log(f"{clip}: {len(Q)} steps + {n_settle} settle at {hz:.0f} Hz; {len(link_names)} hand links scored")

    want_video = args.video == "true"
    big = Mp4Writer(os.path.join(out, f"ego_{args.video_size}.mp4"), int(round(hz))) if want_video else None
    small = Mp4Writer(os.path.join(out, f"ego_{args.small_size}.mp4"), int(round(hz))) if want_video else None
    frames_offered = 0
    last_frame = None
    from PIL import Image

    rec = {k: [] for k in ("T_cube", "T_base", "T_rhand", "T_links", "q_target", "q_actual")}
    steps = len(Q) + n_settle
    t0 = time.time()
    for k in range(steps):
        a = torch.as_tensor(Q[min(k, len(Q) - 1)], device=env.device).unsqueeze(0)
        env.step(a)
        rec["T_cube"].append(sim_pose_to_T(cube.data.root_link_pose_w))
        rec["T_base"].append(sim_pose_to_T(base.data.root_link_pose_w))
        bp = ilc.pose_wxyz(ilc.tensor(robot.data.body_link_pose_w)[0].cpu().numpy())
        rec["T_rhand"].append(pose_to_T(bp[rh]))
        rec["T_links"].append(pose_to_T(bp[lidx]))
        rec["q_target"].append(Q[min(k, len(Q) - 1)])
        rec["q_actual"].append(ilc.tensor(robot.data.joint_pos)[0, jidx].cpu().numpy())
        if want_video:
            rgb = ilc.tensor(env.scene["ego_cam"].data.output["rgb"])[0, ..., :3].cpu().numpy().astype(np.uint8)
            frames_offered += 1
            big.add(rgb)
            small.add(np.asarray(Image.fromarray(rgb).resize((args.small_size, args.small_size), Image.BOX)))
            last_frame = rgb
        if not np.isfinite(rec["T_cube"][-1]).all():
            log(f"ERROR: cube pose became non-finite at step {k}")
            return 1
        if k % 100 == 0:
            log(f"step {k}/{steps} ({time.time() - t0:.0f}s)")
    video_ok = False
    if want_video:
        video_ok = big.close() & small.close()
        if last_frame is not None:
            write_png(last_frame, os.path.join(out, "final.png"))
    video_status, video_error = vp.classify_video(want_video, video_ok, frames_offered, big.reason if big else None,
                                                  big.detail if big else None, camera="ego_cam")

    nq = len(Q)
    ph = np.concatenate([phase_arr, np.full(n_settle, phase_arr[-1])])
    eh = np.concatenate([held_arr, np.full(n_settle, bool(args.grasp_only))])
    replay = dict(t=np.arange(steps) / hz, link_names=np.array(link_names), phase=ph, expect_held=eh,
                  **{k: np.array(v) for k, v in rec.items()})
    np.savez_compressed(os.path.join(out, "replay_log.npz"), **replay)
    res = vm.compute_verify(replay, geom, float(d["table_top_z_world"]), stride=args.metric_stride)
    res.update(clip=clip, engine="isaaclab", grasp_only=bool(args.grasp_only), control_hz=hz, settle_s=args.settle_s, trajectory_steps=nq,
               video_status=video_status, video_error=video_error,
               videos=[f"ego_{args.video_size}.mp4", f"ego_{args.small_size}.mp4"] if video_ok else [],
               camera=dict(prim="EgoCam", eye=list(EGO_EYE), target=list(EGO_TARGET),
                           rot_wxyz_world=list(look_at_quat_world(EGO_EYE, EGO_TARGET)), focal_length_mm=EGO_FOCAL_MM,
                           horizontal_aperture_mm=20.955, sizes=[args.video_size, args.small_size]),
               scene=dict(table="static box 2.474 x 0.762, top 0.994 m (packing table footprint), no props",
                          base="kinematic (Stage A stationary)", friction="robot 1.0/0.9, cube 0.9/0.8, table 0.6/0.5",
                          antialiasing=args.aa, base_friction=base_friction_desc(),
                          mimic=(f"hard ({MIMIC_EDITS['joints']} joints)" if args.mimic == "hard" else
                                 "usd compliant (naturalFrequency 17184, dampingRatio 558)")),
               seat_symmetry_planned=int(d["seat_symmetry"]), wall_s=time.time() - t0, versions=versions(),
               demo=demo_info(args.demo_dir),
               plan_meta=json.loads(str(d["meta"])) if "meta" in d else None)
    Path(os.path.join(out, "verify.json")).write_text(json.dumps(res, indent=1), encoding="utf-8")
    log(f"{clip}: fingers {res['finger_contact_fraction']}")
    log(f"{clip}: seated={res['seated']} pos {res['seat_final']['pos_mm']:.2f} mm rot "
        f"{res['seat_final']['rot_deg']:.2f} deg held {res['grasp_held_fraction']} pen "
        f"{res['max_penetration_mm']}")
    env.close()
    return vp.task_exit_code(1, want_video, video_status)


def base_friction_desc():
    if BASE_FRICTION is None:
        return "asset PLA 0.6/0.5 (average)"
    return f"{BASE_FRICTION[0]}/{BASE_FRICTION[1]} combine {BASE_FRICTION[2]} (cube-base contact)"


def demo_info(demo_dir):
    p = os.path.join(demo_dir, "build_summary.json") if demo_dir else ""
    if not p or not os.path.isfile(p):
        return None
    b = json.loads(Path(p).read_text(encoding="utf-8"))
    return {k: b.get(k) for k in ("usable", "flags", "graspFrame", "releaseFrame", "cubeYawDeg")}


def versions():
    v = {}
    try:
        import isaaclab
        v["isaaclab"] = getattr(isaaclab, "__version__", None)
    except Exception:  # noqa: BLE001
        pass
    for f in ("/isaac-sim/VERSION",):
        if os.path.isfile(f):
            v["isaacsim"] = Path(f).read_text(encoding="utf-8").strip()
    if "isaacsim" not in v:   # pip / conda installs have no /isaac-sim/VERSION
        try:
            import importlib.metadata
            v["isaacsim"] = importlib.metadata.version("isaacsim")
        except Exception:  # noqa: BLE001
            pass
    v["image"] = os.environ.get("DEADLINE_DOCKER_IMAGE")
    return v


if __name__ == "__main__":
    # Same exit discipline as the shared render_rollout.py: Kit keeps non-daemon threads alive and
    # simulation_app.close() does not return, so flush and os._exit() with main()'s code.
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
