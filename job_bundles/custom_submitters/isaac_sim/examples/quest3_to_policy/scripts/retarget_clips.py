"""Retarget human trophy demos (Output A demo.npz) to GR1T2 joint position targets (Output B gr1t2.npz).

Per clip:
  * Human right-hand track: anatomical wrist frame from the 21 keypoints (retarget_common.hand_frame_from_keypoints;
    the same construction maps onto the robot hand, which reproduces Isaac Lab's GR1T2Retargeter convention:
    right = OpenXR wrist * Rz(180), left = identity), gaps interpolated, smoothed, expressed in the robot frame
    through T_robot_base (the trophy placement).
  * Contact plan: the validated pinch (retarget/grasp.json) applied to cube_start; the grasp variant (one of the
    cube's 24 symmetries x a tilt about the pinch axis) and the seat symmetry (any of the 24 seated poses) are
    chosen jointly to minimize the wrist rotation between grasp and release, subject to IK reachability and
    clearance. demo.npz cube_seated is NOT used for the symmetry (it is unreliable: the human reorients with the
    fingers); only its position and the base frame are.
  * Phases: idle -> approach (human wrist path, blended onto the pre-grasp pose) -> descend -> close -> lift ->
    transport+reorient -> insert -> release -> retreat -> return (human path blended onto idle) -> hold.
    Human grasp_frame / release_frame / active_window set the timing; generated segments get minimum durations,
    so the robot timeline is a piecewise-linear warp of the human one (t_human per sample).
  * Arms: Pink IK (retarget_ik.ArmIK, Isaac Lab's GR1T2 task setup) iterated to convergence each 20 Hz tick.
    Fingers: dex-retargeting DexPilot with Isaac Lab's Fourier configs during approach/return, the validated
    pre-shape / squeeze around contact. Mimic joints written with the USD's gearing. Left arm holds idle.

Usage: retarget/.venv/bin/python scripts/retarget_clips.py [demo_dir_glob ...] [--out retarget]
"""

from __future__ import annotations

import argparse
import glob
import shutil
import json
import os
import sys
import time

import numpy as np
from scipy.ndimage import gaussian_filter1d
from scipy.spatial.transform import Rotation as R, Slerp
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import retarget_common as C  # noqa: E402
import retarget_ik as K  # noqa: E402

PHASES = ["idle", "approach", "descend", "close", "lift", "transport", "insert", "release", "retreat", "return",
          "hold"]
PH = {n: i for i, n in enumerate(PHASES)}
DUR = dict(idle_min=1.0, approach_min=0.8, descend=0.8, close=0.5, lift=0.6, transport_min=1.6, insert=1.0,
           settle=0.3, release=0.4, retreat=0.6, return_min=1.2, hold_min=2.0, release_slow=1.2)
PREGRASP_DZ, LIFT_DZ, PREINSERT_DZ, RELEASE_DZ, RETREAT_DZ = 0.06, 0.06, 0.05, 0.040, 0.08
# RELEASE_DZ: the cube center is 40 mm above its seat when the fingers open. MuJoCo seating basin
# (retarget/_dev/check_drop_height.py = assets/check_drop.py with the drop height as a parameter): 2 deg / 1 mm sigma
# seats 20/20 from 10-40 mm; 4 deg / 2 mm seats 19/20 (10, 20 mm) and 20/20 (30, 40 mm). The three-finger pinch's
# ring finger sits on the cube's lower face, so a lower release puts it on the base top.
RELEASE_DZS = (0.010, 0.015, 0.020, 0.030, 0.040)   # tried lowest first; RELEASE_DZ is the ceiling
# Plan score cost per mm of release height above 10 mm. In Isaac (debug runs 3-4) every 10 mm release seated
# (3/3) and 2 of 3 40 mm releases tumbled the cube out of the socket.
RELEASE_DZ_COST = 0.15
RELEASE_PART = 0.4   # two-stage release: fraction of the phase spent parting the pads (q_cmd -> q_rel)
SLOW_RELEASE_ALL = True   # "auto" profile: slow release (squeeze ramped off, cube slides between the pads) everywhere
# Release profiles (--release-variants). Replays are deterministic and each profile seats a different subset of
# clips (full6 blend 9, full10 two-stage/slow 8, union 15), so the job replays every profile and keeps each
# verified success: blend = one cmd -> open min-jerk blend over 0.4 s; twostage = part the pads by ~7 mm, then
# open; slow = squeeze ramped to the touch pose over 0.84 s of 1.2 s, then part and open.
RELEASE_PROFILES = ("slow", "blend", "twostage")
IK_TOL_CONTACT = (0.0025, 2.0)   # grasp and release keyframes (m, deg)
IK_TOL_FREE = (0.012, 10.0)     # pre-grasp, lift, pre-insert, retreat keyframes (orientation is free-ish there)
TILTS_DEG = (-45, -30, -15, 0, 15, 30, 45)
IDLE_RAISE = (-0.03, 0.0, 0.12)   # (dx, dy, dz) of both hand pitch links vs Isaac Lab's init pose, robot frame
FINGERS_FWD_MIN = -0.5            # grasp variants: x component (robot forward) of the finger direction
HAND_OBSTACLE_CLEAR = 0.015       # approach/return: hand hull >= this far from the trophy base and the cube
TABLE_CLEAR = 0.002     # hand points above the table top while the cube rests on it
POSTURE_BIASES = (   # (solver, null-space posture overrides in rad), tried in order; first feasible plan wins
    ("arms", {}),
    ("arms", {"right_shoulder_roll_joint": -0.3}),
    ("waist", {"waist_yaw_joint": 0.25}),
)
SELF_CLEAR = 0.008      # keyframes: right arm/hand hulls this far from the torso, pelvis and left arm
SELF_CLEAR_SWEEP = 0.004   # joint-space sweeps between keyframes (approach, transport, return)
# Self-collision pairs (Isaac's GR1T2 has enabled_self_collisions=True). Reaching left of the midline adducts the
# right shoulder and the upper arm hits the torso (MuJoCo, base at the midline, 2026-10-28).
SELF_MOVING = ["right_upper_arm_yaw_link", "right_hand_yaw_link", "right_hand_pitch_link"]
SELF_OBSTACLES = ["waist_roll_link", "base_link", "left_upper_arm_yaw_link", "left_hand_yaw_link",
                  "left_hand_pitch_link"]
BASE_CLEAR = 0.003      # hand points above the base's top face near the socket at release
M_XR = np.array([[0, -1, 0], [0, 0, 1], [-1, 0, 0]], float)   # columns: anatomical x,y,z in OpenXR wrist axes
OPERATOR2MANO = np.array([[0, -1, 0], [-1, 0, 0], [0, 0, -1]], float)   # gr1_t2_dex_retargeting_utils.py


# ------------------------------------------------------------------ utils ---
def slerp2(Ra, Rb, s):
    return Slerp([0, 1], R.from_matrix([Ra, Rb]))(float(np.clip(s, 0, 1))).as_matrix()


def blend_pose(A, B, s):
    T = np.eye(4)
    T[:3, 3] = (1 - s) * A[:3, 3] + s * B[:3, 3]
    T[:3, :3] = slerp2(A[:3, :3], B[:3, :3], s)
    return T


def lift_T(T, dz):
    T = T.copy()
    T[2, 3] += dz
    return T


def ortho(Rm):
    u, _, vt = np.linalg.svd(Rm)
    Rn = u @ vt
    if np.linalg.det(Rn) < 0:
        u[:, -1] *= -1
        Rn = u @ vt
    return Rn


# ----------------------------------------------------------- human track ---
def human_track(demo, side, T_rs, sigma_frames=2.0):
    t = demo["t"].astype(float)
    kp = demo[f"{side}_kp"].astype(float)
    valid = demo[f"{side}_valid"].astype(bool).copy()
    n = len(t)
    Rs = np.zeros((n, 3, 3))
    for k in range(n):
        try:
            Rs[k] = C.hand_frame_from_keypoints(kp[k], side)
        except FloatingPointError:
            valid[k] = False
    finite = np.isfinite(kp).all(axis=(1, 2)) & np.isfinite(Rs).all(axis=(1, 2))
    valid &= finite
    p = kp[:, 0].copy()
    idx = np.flatnonzero(valid)
    if len(idx) < 2:
        return None
    # fill gaps: linear position, slerp rotation, hold at the ends
    for d in range(3):
        p[:, d] = np.interp(np.arange(n), idx, p[idx, d])
    sl = Slerp(idx, R.from_matrix(Rs[idx]))
    Rs = sl(np.clip(np.arange(n), idx[0], idx[-1])).as_matrix()
    kp_f = kp.copy()
    for j in range(21):
        for d in range(3):
            kp_f[:, j, d] = np.interp(np.arange(n), idx, kp[idx, j, d])
    # smooth (hand-pose jitter)
    p = gaussian_filter1d(p, sigma_frames, axis=0, mode="nearest")
    Rsm = gaussian_filter1d(Rs, sigma_frames, axis=0, mode="nearest")
    Rs = np.array([ortho(m) for m in Rsm])
    # robot frame
    pr = (T_rs[:3, :3] @ p.T).T + T_rs[:3, 3]
    Rr = np.einsum("ij,njk->nik", T_rs[:3, :3], Rs)
    # wrist-local keypoints for DexPilot, in Isaac Lab's OpenXR->MANO convention
    R_xr = np.einsum("nij,kj->nik", Rs, M_XR)          # R_anat @ M^T
    local = np.einsum("njd,nde->nje", kp_f - kp_f[:, :1], R_xr) @ OPERATOR2MANO
    return dict(t=t, p=pr, R=Rr, valid=valid, local=local, frac_valid=float(valid.mean()))


def sample_track(track, th):
    """Interpolate the human track at human time th."""
    t = track["t"]
    th = float(np.clip(th, t[0], t[-1]))
    i = int(np.clip(np.searchsorted(t, th) - 1, 0, len(t) - 2))
    s = (th - t[i]) / max(t[i + 1] - t[i], 1e-9)
    T = np.eye(4)
    T[:3, 3] = (1 - s) * track["p"][i] + s * track["p"][i + 1]
    T[:3, :3] = slerp2(track["R"][i], track["R"][i + 1], s)
    return T, i if s < 0.5 else i + 1


# ------------------------------------------------------------- hand model ---
class HandModel:
    """Right/left hand hull points in the hand pitch-link frame for a given hand joint dict (mimic applied)."""

    def __init__(self, robot):
        self.robot = robot
        self.links = {s: [n for n in robot.hulls if n.startswith(C.PREFIX + f"{s[0].upper()}_")
                          or n == C.EEF[s]] for s in ("left", "right")}
        self.arm_links = {s: [C.PREFIX + n for n in (f"{s}_upper_arm_pitch_link", f"{s}_upper_arm_roll_link",
                                                       f"{s}_upper_arm_yaw_link", f"{s}_lower_arm_pitch_link",
                                                       f"{s}_hand_yaw_link", f"{s}_hand_roll_link")]
                          for s in ("left", "right")}
        self._cache = {}

    def points(self, side, hand_q):
        key = (side, tuple(sorted((k, round(v, 5)) for k, v in hand_q.items())))
        if key in self._cache:
            return self._cache[key]
        q = self.robot.apply_mimic(self.robot.q_from(hand_q))
        self.robot.fk(q)
        Tinv = C.inv_T(self.robot.T(C.EEF[side]))
        pts = np.vstack([(Tinv[:3, :3] @ p.T).T + Tinv[:3, 3]
                         for p in self.robot.link_points(self.links[side]).values()])
        self._cache[key] = pts
        return pts


def transform(T, pts):
    return (T[:3, :3] @ pts.T).T + T[:3, 3]


# ---------------------------------------------------------- dex retarget ---
class Fingers:
    def __init__(self):
        import yaml
        from dex_retargeting.retargeting_config import RetargetingConfig
        self.rt = {}
        import tempfile
        # Isaac Lab rewrites the shipped YAML in place with the URDF path; write copies instead
        cfg_dir = tempfile.mkdtemp(prefix="dexpilot_cfg_")
        for side in ("left", "right"):
            cfg = yaml.safe_load(Path(os.path.join(C.DEX_CFG_DIR, f"fourier_hand_{side}_dexpilot.yml")).read_text(encoding="utf-8"))
            cfg["retargeting"]["urdf_path"] = os.path.join(C.HAND_URDF_DIR, f"GR1_T2_{side}_hand.urdf")
            path = os.path.join(cfg_dir, f"fourier_hand_{side}_dexpilot.yml")
            Path(path).write_text(yaml.safe_dump(cfg), encoding="utf-8")
            self.rt[side] = RetargetingConfig.load_from_file(path).build()

    def reset(self, side):
        self.rt[side].reset()

    def retarget(self, side, local):
        rt = self.rt[side]
        idx = rt.optimizer.target_link_human_indices
        ref = local[idx[1]] - local[idx[0]]
        q = rt.retarget(ref)
        names = rt.optimizer.robot.dof_joint_names
        return dict(zip(names, map(float, q))), ref

    def vector_error(self, side, qd, ref, mimic=True):
        """DexPilot vectors (robot) vs scaled human vectors: (mean over all 15, mean over the 5 wrist->tip), m."""
        rt = self.rt[side]
        opt = rt.optimizer
        names = opt.robot.dof_joint_names
        qd = dict(qd)
        if mimic:
            for n, (refj, m) in C.MIMIC.items():
                if n in qd:
                    qd[n] = m * qd[refj]
        qpos = np.array([qd[n] for n in names])
        opt.robot.compute_forward_kinematics(qpos)
        P = np.array([opt.robot.get_link_pose(i)[:3, 3] for i in opt.computed_link_indices])
        vec = P[opt.task_link_indices.numpy()] - P[opt.origin_link_indices.numpy()]
        err = np.linalg.norm(vec - ref * opt.scaling, axis=1)
        return float(err.mean()), float(err[-5:].mean())


RELEASE_OPEN_RAD = 0.15     # fingers (pads ~50 mm from the proximal joint: ~7 mm of clearance)
RELEASE_OPEN_THUMB_RAD = 0.10   # thumb pad ~70 mm from the pitch joint: the same ~7 mm, so all pads part together


def release_q(touch):
    """Hand command at release: the touch pose with each actuated joint opened by RELEASE_OPEN_RAD."""
    out = dict(touch)
    for k in out:
        if k.endswith(("index_proximal_joint", "middle_proximal_joint", "ring_proximal_joint")):
            out[k] = min(0.0, out[k] + RELEASE_OPEN_RAD)
        elif k.endswith("thumb_proximal_pitch_joint"):
            out[k] = max(0.0, out[k] - RELEASE_OPEN_THUMB_RAD)
    return out


def mimic_project(qd):
    """Put DexPilot's output on the USD's mimic manifold. With Isaac Lab's Fourier configs the DexPilot "tips" are
    the *_intermediate_link frames, whose origins sit ON the intermediate joints (and the thumb's on its distal
    joint), so the objective does not depend on the intermediate / distal angles at all: DexPilot solves the
    proximal joints and leaves the others arbitrary. The robot's PhysX mimic joints then follow the proximal
    joint, so keep the proximal solution and set intermediate = gearing * proximal."""
    out = dict(qd)
    for jn, (ref, m) in C.MIMIC.items():
        if jn in qd and ref in qd:
            out[jn] = m * qd[ref]
    return out


# ------------------------------------------------------------ the planner ---
class Retargeter:
    def __init__(self, base_xy_w=None, base_yaw_deg=None, fingers=4, squeeze_scale=1.0):
        self.robot = C.Robot()
        self.ik_arms = K.ArmIK(self.robot)
        self.ik_waist = K.ArmIK(self.robot, waist=True)
        self.ik = self.ik_arms
        self.anat = K.robot_anatomical_frames(self.robot)
        self.hand = HandModel(self.robot)
        self.fingers = Fingers()
        # validated grasps (scripts/retarget_grasp_design.py): retarget/grasps/*.json, else retarget/grasp.json
        files = sorted(glob.glob(os.path.join(C.RETARGET, "grasps", "*.json"))) or \
            [os.path.join(C.RETARGET, "grasp.json")]
        self.grasps = []
        for f in files:
            g = json.loads(Path(f).read_text(encoding="utf-8"))
            if not g.get("mujoco_validation", {}).get("held", False):
                continue
            if fingers and int(g.get("fingers", 4)) != int(fingers):   # 4: thumb vs index/middle/ring; 5: + pinky
                continue
            G = np.array(g["T_hand_cube"])
            # squeeze = command - touch, designed against MuJoCo's kp 60 N m/rad finger drives. Isaac's USD
            # proximal drives are 300 N m/deg (17189 N m/rad, maxForce 2000): the full 0.12 rad saturates them and
            # (with the rigid mimic) pushes the pads ~20 mm into the cube. squeeze_scale shrinks it.
            g["command_q"] = {k_: g["touch_q"][k_] + squeeze_scale * (v_ - g["touch_q"][k_]) if k_ in g["touch_q"]
                              else v_ for k_, v_ in g["command_q"].items()}
            Ts = np.array(g["mujoco_validation"]["T_hand_cube_settled"])
            self.grasps.append(dict(name=os.path.splitext(os.path.basename(f))[0], G=G,
                                    touch=g["touch_q"], cmd=g["command_q"], open=g["preshape_open_q"],
                                    release=release_q(g["touch_q"]),
                                    # in-hand settle after closing, as a hand-frame displacement (MuJoCo's)
                                    delta=Ts @ C.inv_T(G), delta_source="mujoco hand-only validation"))
            iso = g.get("isaac_inhand_delta")
            if iso is not None and abs(float(iso.get("squeeze_scale", 1.0)) - squeeze_scale) < 1e-6:
                # Isaac-measured settle (grasp-only replay) beats MuJoCo's: rigid mimic + 17189 N m/rad drives
                # barely move the cube (1-2 mm) where MuJoCo's soft fingers predicted 6-10 mm
                self.grasps[-1]["delta"] = np.array(iso["T"])
                self.grasps[-1]["delta_source"] = f"isaac grasp-only replay {iso.get('job')} ({', '.join(iso.get('clips', []))})"
        if not self.grasps:
            raise RuntimeError(f"no validated {fingers}-finger grasp in retarget/grasps or retarget/grasp.json")
        self.fingers_used = int(fingers or 0)
        self.squeeze_scale = float(squeeze_scale)
        pl = C.load_placement()
        self.base_xy_w = base_xy_w if base_xy_w is not None else pl["base_xy_world"]
        self.base_yaw_deg = base_yaw_deg if base_yaw_deg is not None else (
            pl.get("base_yaw_deg", 0.0) if base_xy_w is None else 0.0)
        self.T_rb = C.T_robot_sheet(self.base_xy_w, self.base_yaw_deg)
        self.table_z_r = C.TABLE_TOP_Z_W - C.ROBOT_POS_W[2]
        self.inhand_override = None
        self._selfc = None
        self._seed = None    # keyframe IK seed override (waist-yaw bias)   # MuJoCo model for exact convex hull distances (built on first use)
        # Idle pose: Isaac Lab's PickPlace init (elbows -90 deg) puts the hands 10 cm above the table with the
        # fingers level with the seated cube's top corner, so both hands are raised IDLE_RAISE above it (same
        # orientation). The replay starts the robot here (gr1t2.npz q[0] becomes the env's init joint_pos).
        q0 = self.ik.q_init.copy()
        H0 = {s: self.ik.eef(q0, s) for s in ("left", "right")}
        Hr = {s: lift_T(H0[s], IDLE_RAISE[2]) for s in H0}
        for s_ in Hr:
            Hr[s_][0, 3] += IDLE_RAISE[0]
        q_idle, r = self.ik.solve(q0, Hr, iters=400)
        if max(r["right"][0], r["left"][0]) > 1e-3:
            raise RuntimeError(f"idle pose IK failed: {r}")
        self.q_init = q_idle
        self.H_idle = {s: self.ik.eef(self.q_init, s) for s in ("left", "right")}

    # -- contact plan --------------------------------------------------------
    def grasp_variants(self, C_start_r):
        """Grasp variants (cube symmetry k x tilt about the pinch axis) that point the fingers forward, keep the
        open and closed hand above the table, and clear the cube along the whole vertical descent."""
        out = []
        for gi, g in enumerate(self.grasps):
          P_open = self.hand.points("right", g["open"])
          P_cmd = self.hand.points("right", g["cmd"])
          for k, S in enumerate(C.SYMS):
            for th in TILTS_DEG:
                Gk = g["G"] @ C.make_T(R.from_euler("x", th, degrees=True).as_matrix()) @ C.make_T(S)
                Hg = C_start_r @ C.inv_T(Gk)
                if (Hg[:3, :3] @ np.array([0, 0, -1.0]))[0] < FINGERS_FWD_MIN:   # fingers pointing back
                    continue
                zmin = min(transform(Hg, P_open)[:, 2].min(), transform(Hg, P_cmd)[:, 2].min())
                if zmin < self.table_z_r + TABLE_CLEAR:
                    continue
                desc_clear = min(C.box_sdf(transform(lift_T(Hg, dz), P_open), C_start_r,
                                           np.full(3, C.CUBE_HALF)).min() for dz in (0.0, 0.01, 0.02, 0.04, 0.06))
                if desc_clear < 0.002:
                    continue
                # ...and the trophy base (a cube spot is only 22 mm from the base's rim; the hand is wider)
                base_clear = min(min(self.base_clearance(transform(lift_T(Hg, dz), P_open))
                                     for dz in (0.0, 0.02, 0.04, 0.06)), self.base_clearance(transform(Hg, P_cmd)))
                if base_clear < 0.005:
                    continue
                out.append(dict(grasp=g["name"], gi=gi, k=k, tilt=th, Gk=Gk, Hg=Hg,
                                table_clear=zmin - self.table_z_r, descent_clear=desc_clear,
                                grasp_base_clear=base_clear))
        return out

    def inhand(self, v):
        """Hand-frame displacement of the cube from the design contact pose to its settled pose after closing:
        measured by the Isaac replay when available (--inhand), else the grasp's MuJoCo validation."""
        if self.inhand_override is not None:
            return self.inhand_override
        return self.grasps[v["gi"]]["delta"]

    def base_clearance(self, pts):
        """Min distance (m) of points (robot frame) to the trophy base, as its circumscribed cylinder."""
        pb = transform(C.inv_T(self.T_rb), pts)
        rr = np.linalg.norm(pb[:, :2], axis=1) - C.BASE_HEX_R
        dz = np.maximum(pb[:, 2] - C.BASE_TOP_Z, -pb[:, 2])
        return float(np.where((rr > 0) & (dz > 0), np.hypot(rr, dz), np.maximum(rr, dz)).min())

    def sweep_ok(self, qa, qb, g, Gin, n=10, clear=0.005):
        """Joint-space sweep qa -> qb (the transport) with the cube in hand: the hand and the held cube stay
        `clear` from the base and the table, and the arm links stay off the table."""
        cube_pts = C.CUBE_HALF * np.array([[x, y, z] for x in (-1, 1) for y in (-1, 1) for z in (-1, 1)], float)
        worst = 1.0
        for s_ in np.linspace(0, 1, n):
            q = (1 - s_) * qa + s_ * qb
            H = self.ik.eef(q, "right")
            hand = transform(H, self.hand.points("right", g["cmd"]))
            cube = transform(H @ Gin, cube_pts)
            worst = min(worst, self.base_clearance(hand), self.base_clearance(cube),
                        hand[:, 2].min() - self.table_z_r, cube[:, 2].min() - self.table_z_r,
                        self.arm_table_clear(q))
        return worst >= clear, worst

    def obstacle_clearance(self, pts, T_cube):
        """Min distance (m) of points to the trophy base (hex prism as its circumscribed cylinder) and the cube."""
        pb = transform(C.inv_T(self.T_rb), pts)
        rr = np.linalg.norm(pb[:, :2], axis=1) - C.BASE_HEX_R
        dz = np.maximum(pb[:, 2] - C.BASE_TOP_Z, -pb[:, 2])
        d_base = np.where((rr > 0) & (dz > 0), np.hypot(rr, dz), np.maximum(rr, dz))
        d_cube = C.box_sdf(pts, T_cube, np.full(3, C.CUBE_HALF))
        return float(min(d_base.min(), d_cube.min()))

    def clear_lift(self, T, hq, T_cube, step=0.005, max_lift=0.25):
        """How far (m) a free-space target must rise for the hand hull to clear the trophy and the cube."""
        P = self.hand.points("right", {k: round(v, 3) for k, v in hq.items()})
        T = T.copy()
        lifted = 0.0
        while self.obstacle_clearance(transform(T, P), T_cube) < HAND_OBSTACLE_CLEAR and lifted < max_lift:
            T[2, 3] += step
            lifted += step
        return lifted

    def release_clearance(self, Hrel, g):
        base_top_r = (self.T_rb @ np.array([0, 0, C.BASE_TOP_Z, 1]))[2]
        base_c_r = self.T_rb[:3, 3]
        pts = np.vstack([transform(Hrel, self.hand.points("right", g["cmd"])),
                         transform(Hrel, self.hand.points("right", g["open"]))])
        near = np.linalg.norm(pts[:, :2] - base_c_r[:2], axis=1) < C.BASE_HEX_R + 0.01
        return float((pts[near, 2] - base_top_r).min()) if near.any() else 1.0

    def reach_ok(self, H, q0=None, side="right", seeds=6, iters=80, natural=False):
        """Multi-start IK (the arm's wrist limits make single-start IK stall in local minima). Returns the best
        (q, pos_err, rot_err) over: q0, the initial posture, and random seeds within the arm's joint limits."""
        rng = np.random.default_rng(0)
        starts = [self.q_init] + ([q0] if q0 is not None else [])
        idx = [self.ik.names.index(j) for j in C.ARM_JOINTS[side]]
        lo = self.ik.cfg.full_model.lowerPositionLimit[idx]
        hi = self.ik.cfg.full_model.upperPositionLimit[idx]
        for _ in range(seeds):
            q = (self.q_init if self._seed is None else self._seed).copy()
            q[idx] = rng.uniform(np.maximum(lo, -2.0), np.minimum(hi, 2.0))
            if natural:
                q[idx[3]] = rng.uniform(-2.2, -0.3)
            starts.append(q)
        best = None
        for q_s in starts:
            q, res = self.ik.solve(q_s, {side: H, "left": self.H_idle["left"]}, iters=iters)
            pe, re = res[side]
            score = pe * 1000 + re
            if natural and q[self.ik.names.index(f"{side}_elbow_pitch_joint")] > 0:
                score += 1e6
            if best is None or score < best[3]:
                best = (q, pe, re, score)
            if pe < 0.001 and re < 0.5 and not (natural and score >= 1e6):
                break
        return best[0], best[1], best[2]

    def self_clearance(self, q):
        """Min distance (m) between the right arm + hand collision hulls and the torso, pelvis and left-arm hulls
        at joint configuration q (pinocchio order), exact for the convex hulls (MuJoCo mj_geomDistance)."""
        import mujoco
        if self._selfc is None:
            import retarget_mjcf as M
            m = mujoco.MjModel.from_xml_string(M.build_xml(root_link=None, include_table=False))
            body = lambda n: mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_BODY, n)  # noqa: E731
            geoms = lambda b: [g for g in range(m.ngeom) if m.geom_bodyid[g] == b]  # noqa: E731
            mov = [g for n in SELF_MOVING for g in geoms(body(C.PREFIX + n))]
            mov += [g for g in range(m.ngeom) if m.body(m.geom_bodyid[g]).name.startswith(C.PREFIX + "R_")]
            obs = [g for n in SELF_OBSTACLES for g in geoms(body(C.PREFIX + n))]
            adr = {}
            for n in self.robot.names:
                j = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_JOINT, n)
                if j >= 0:
                    adr[n] = (int(m.jnt_qposadr[j]), int(self.robot.qidx[n]))
            self._selfc = (m, mujoco.MjData(m), [(a, b) for a in mov for b in obs], adr)
        m, d, pairs, adr = self._selfc
        qm = self.robot.apply_mimic(q)
        for n, (ia, iq) in adr.items():
            d.qpos[ia] = qm[iq]
        mujoco.mj_kinematics(m, d)
        return float(min(mujoco.mj_geomDistance(m, d, a, b, 0.05, None) for a, b in pairs))

    def self_sweep(self, qa, qb, n=10):
        return min(self.self_clearance((1 - s_) * qa + s_ * qb) for s_ in np.linspace(0, 1, n))

    def arm_table_clear(self, q, side="right"):
        self.robot.fk(q)
        pts = np.vstack(list(self.robot.link_points(self.hand.arm_links[side]).values()))
        return float(pts[:, 2].min() - self.table_z_r)

    def plan_contact(self, C_start_r, max_feasible=24):
        """Posture-biased attempts, first feasible wins: arms only (Isaac-PickPlace-GR1T2-Abs-v0) with the
        null-space posture at the init pose, then with the right elbow held out (shoulder roll abducted, so a
        reach toward the midline does not drive the upper arm into the torso), then waist enabled
        (Isaac-PickPlace-GR1T2-WaistEnabled-Abs-v0) with a torso-yaw bias. Leaves self.ik set to the solver used."""
        tried_all, first, best = [], None, None
        for solver, bias in POSTURE_BIASES:
            self.ik = self.ik_waist if solver == "waist" else self.ik_arms
            q_b = self.q_init.copy()
            for j, v in bias.items():
                q_b[self.ik.names.index(j)] = v
            self.ik.posture.set_target(q_b[self.ik.ctrl_idx])
            self._seed = q_b if bias else None
            plan, n_cand, tried = self._plan_contact(C_start_r, max_feasible)
            self.ik.posture.set_target(self.q_init[self.ik.ctrl_idx])
            self._seed = None
            tried_all += tried
            if first is None:
                first = (plan, n_cand)
            if plan is not None and plan.get("feasible"):
                plan["waist"] = solver == "waist"
                plan["posture_bias"] = dict(bias)
                plan["solver"] = self.ik
                if best is None or plan["score"] < best[0]["score"]:
                    best = (plan, n_cand)
                # a low release (10 mm) is good enough; otherwise keep trying the other postures (the waist
                # often reaches the socket lower), since 30-40 mm drops tumbled the cube in Isaac
                if plan.get("release_dz", 1.0) <= RELEASE_DZS[0] + 1e-6:
                    break
        if best is not None:
            self.ik = best[0].pop("solver")
            return best[0], best[1], tried_all
        self.ik = self.ik_arms
        plan, n_cand = first
        if plan is not None:
            plan["waist"] = False
        return plan, n_cand, tried_all

    def _plan_contact(self, C_start_r, max_feasible=24):
        """Joint search over grasp variants x the 24 seat symmetries. Keyframes: pregrasp (multi-start) ->
        grasp -> lift (chained), then for every seat: preinsert -> release -> retreat chained from lift. All must
        pass IK (grasp/release <= 2.5 mm / 2 deg, the free keyframes <= 12 mm / 10 deg) on the natural elbow branch (elbow < 0, as in the -90 deg init pose), with
        the arm off the table and the hand above the base top at release. Score = joint travel (rad) +
        0.01 * wrist rotation (deg) + 2 if a wrist joint is within 5 deg of a limit; lowest wins."""
        arm = [self.ik.names.index(j) for j in C.ARM_JOINTS["right"]]
        lo = self.ik.cfg.full_model.lowerPositionLimit[arm]
        hi = self.ik.cfg.full_model.upperPositionLimit[arm]
        elbow = arm[3]

        def chain(poses, seed, multi_first, contact_index=1):
            qs, worst = [], (0.0, 0.0)
            for j, H in enumerate(poses):
                tol = IK_TOL_CONTACT if j == contact_index else IK_TOL_FREE
                if j == 0 and multi_first:
                    q, pe, re = self.reach_ok(H, seed, natural=True)
                else:
                    q, r = self.ik.solve(qs[-1] if qs else seed, {"right": H, "left": self.H_idle["left"]},
                                         iters=120)
                    pe, re = r["right"]
                qs.append(q)
                worst = (max(worst[0], pe), max(worst[1], re))
                if pe > tol[0] or re > tol[1] or q[elbow] > 0 or self.self_clearance(q) < SELF_CLEAR:
                    return None, worst
            return qs, worst

        variants = self.grasp_variants(C_start_r)
        tried, feasible = [], []
        n_seats = 0
        for v in variants:
            seed0 = self.q_init if self._seed is None else self._seed
            qg, worst_g = chain([lift_T(v["Hg"], PREGRASP_DZ), v["Hg"], lift_T(v["Hg"], LIFT_DZ)],
                                seed0, True)
            v["ik_worst"] = worst_g
            if qg is None:
                tried.append(v)
                continue
            v["self_clear_approach"] = self.self_sweep(self.q_init, qg[0])
            if v["self_clear_approach"] < SELF_CLEAR_SWEEP:
                tried.append(v)
                continue
            atc = self.arm_table_clear(qg[1])
            if atc < 0.005:
                v["arm_table_clear"] = atc
                tried.append(v)
                continue
            for m, Sm in enumerate(C.SYMS):
                C_seat = self.T_rb @ C.T_REST_BASE_CUBE @ C.make_T(Sm)
                # place the cube where it actually sits in the hand after closing, not the design contact pose;
                # release as low as the hand clears the base top (a shorter drop tumbles less)
                H0 = C_seat @ C.inv_T(self.inhand(v) @ v["Gk"])
                for dz in RELEASE_DZS:
                    Hrel = lift_T(H0, dz)
                    bc = self.release_clearance(Hrel, self.grasps[v["gi"]])
                    if bc >= BASE_CLEAR:
                        break
                if bc < BASE_CLEAR:
                    continue
                n_seats += 1
                c = dict(v, m=m, Hrel=Hrel, base_clear=bc, arm_table_clear=atc, release_dz=dz,
                         rot_deg=float(np.degrees(R.from_matrix(v["Hg"][:3, :3].T @ Hrel[:3, :3]).magnitude())))
                qr, worst_r = chain([lift_T(Hrel, PREINSERT_DZ), Hrel, lift_T(Hrel, RETREAT_DZ)], qg[2], False)
                if qr is None:   # retry the release side multi-start (other null-space / wrist-yaw solutions)
                    qr, worst_r = chain([lift_T(Hrel, PREINSERT_DZ), Hrel, lift_T(Hrel, RETREAT_DZ)], qg[2], True)
                c["ik_worst"] = (max(worst_g[0], worst_r[0]), max(worst_g[1], worst_r[1]))
                tried.append(c)
                if qr is None:
                    continue
                ok, c["transport_clear"] = self.sweep_ok(qg[2], qr[0], self.grasps[v["gi"]],
                                                         self.inhand(v) @ v["Gk"])
                if not ok:
                    continue
                c["self_clear_sweeps"] = min(self.self_sweep(qg[2], qr[0]), self.self_sweep(qr[2], self.q_init))
                if c["self_clear_sweeps"] < SELF_CLEAR_SWEEP:
                    continue
                keys = dict(pregrasp=qg[0], grasp=qg[1], lift=qg[2], preinsert=qr[0], release=qr[1],
                            retreat=qr[2])
                travel = (np.linalg.norm((keys["pregrasp"] - self.q_init)[arm])
                          + np.linalg.norm((keys["preinsert"] - keys["lift"])[arm])
                          + np.linalg.norm((self.q_init - keys["retreat"])[arm]))
                waist = [self.ik.names.index(j) for j in C.WAIST_JOINTS]
                travel += 2.0 * max(np.linalg.norm(qk[waist]) for qk in keys.values())   # torso motion costs more
                margin = min(min(np.minimum(qk[arm] - lo, hi - qk[arm])[4:]) for qk in keys.values())
                c.update(keys=keys, feasible=True, wrist_margin_deg=float(np.degrees(margin)),
                         elbow_max_deg=float(np.degrees(max(qk[elbow] for qk in keys.values()))),
                         score=float(travel + 0.01 * c["rot_deg"] + (2.0 if margin < np.radians(5) else 0.0)
                                     + RELEASE_DZ_COST * max(0.0, dz - RELEASE_DZS[0]) * 1000))
                feasible.append(c)
            if len(feasible) >= max_feasible:
                break
        n_cand = dict(grasp_variants=len(variants), seat_candidates=n_seats)
        if feasible:
            return min(feasible, key=lambda c: c["score"]), n_cand, tried
        seat_tries = [t for t in tried if "m" in t]
        best = min(seat_tries or tried, key=lambda c: c["ik_worst"][0] * 1000 + c["ik_worst"][1]) if tried else None
        if best is not None:
            best = dict(best, feasible=False)
            best.setdefault("m", -1)
            best.setdefault("rot_deg", float("nan"))
            best.setdefault("base_clear", float("nan"))
            best.setdefault("Hrel", best["Hg"])
        return best, n_cand, tried

    # -- timeline ------------------------------------------------------------
    def timeline(self, demo, release_s=None):
        release_s = DUR["release"] if release_s is None else release_s
        t = demo["t"]
        a0, a1 = (t[int(i)] for i in demo["active_window"])
        tg, tr = t[int(demo["grasp_frame"])], t[int(demo["release_frame"])]
        t_end = t[-1]
        segs = []   # (phase, robot_duration, human_t0, human_t1)
        segs.append(("idle", max(a0, DUR["idle_min"]), 0.0, a0))
        ap_h1 = max(a0 + 0.3, tg - DUR["descend"])
        segs.append(("approach", max(ap_h1 - a0, DUR["approach_min"]), a0, ap_h1))
        segs.append(("descend", DUR["descend"], ap_h1, tg))
        segs.append(("close", DUR["close"], tg, tg + DUR["close"]))
        h = tg + DUR["close"]
        segs.append(("lift", DUR["lift"], h, h + DUR["lift"]))
        h += DUR["lift"]
        tr_h0 = h
        tr_h1 = max(h + 0.2, tr - DUR["insert"] - DUR["settle"])
        segs.append(("transport", max(tr_h1 - tr_h0, DUR["transport_min"]), tr_h0, tr_h1))
        segs.append(("insert", DUR["insert"] + DUR["settle"], tr_h1, tr))
        segs.append(("release", release_s, tr, tr + DUR["release"]))
        h = tr + DUR["release"]
        segs.append(("retreat", DUR["retreat"], h, h + DUR["retreat"]))
        h += DUR["retreat"]
        ret_h1 = max(h + 0.3, a1)
        segs.append(("return", max(ret_h1 - h, DUR["return_min"]), h, ret_h1))
        segs.append(("hold", max(t_end - ret_h1, DUR["hold_min"]), ret_h1, max(t_end, ret_h1)))
        return segs

    # -- main ----------------------------------------------------------------
    def run(self, demo, name=""):
        t0 = time.time()
        flags = []
        T_rs = self.T_rb  # Stage A: base frame == sheet frame
        trk = human_track(demo, "right", T_rs)
        if trk is None:
            raise RuntimeError("no valid right-hand frames")
        C_start_r = T_rs @ demo["cube_start"]
        key = (name, C_start_r.round(9).tobytes(), self.inhand_override is None)
        if getattr(self, "_plan_memo", None) is not None and self._plan_memo[0] == key:
            plan, n_cand, tried, self.ik = self._plan_memo[1]   # same clip, another release profile
        else:
            plan, n_cand, tried = self.plan_contact(C_start_r)
            self._plan_memo = (key, (plan, n_cand, tried, self.ik))
        if plan is None:
            raise RuntimeError("no contact candidate passed the clearance checks")
        if not plan["feasible"]:
            flags.append("contact_plan_ik_residual_high")
        Hg, Hrel = plan["Hg"], plan["Hrel"]
        C_seat_used = self.T_rb @ C.T_REST_BASE_CUBE @ C.make_T(C.SYMS[plan["m"]])
        g = self.grasps[plan["gi"]]
        self.q_touch, self.q_cmd, self.q_open = g["touch"], g["cmd"], g["open"]
        q_rel = g["release"]
        H_pre, H_lift = lift_T(Hg, PREGRASP_DZ), lift_T(Hg, LIFT_DZ)
        H_preins, H_ret = lift_T(Hrel, PREINSERT_DZ), lift_T(Hrel, RETREAT_DZ)
        # anatomical -> robot hand-link orientation (and the human wrist point -> pitch-link origin)
        Ra = self.anat["right"]

        def human_target(th):
            Th, kidx = sample_track(trk, th)
            T = Th.copy()
            T[:3, :3] = Th[:3, :3] @ Ra.T
            return T, kidx

        # Releases above 10 mm drop the cube far enough to tumble it (Isaac: 1/4 seated at 20 mm). There the grip
        # is let go slowly: the squeeze ramps linearly to the touch pose over most of a longer phase, so the cube
        # slides down between the pads under friction instead of falling free, then the pads part and open.
        # Full runs 6 and 10 showed both fast profiles (one cmd -> open blend; two-stage part-then-open) kick some
        # 10 mm releases 3-9 mm / 8-22 deg, different clips each; the slow release seated 3/4 at 20 mm.
        profile = getattr(self, "release_profile", "auto")
        if profile == "auto":
            profile = "slow" if (SLOW_RELEASE_ALL or plan.get("release_dz", RELEASE_DZS[0]) > RELEASE_DZS[0] + 1e-6) \
                else "twostage"
        slow_release = profile == "slow"
        segs = self.timeline(demo, DUR["release_slow"] if slow_release else DUR["release"])
        dt = 1.0 / C.CONTROL_HZ
        total = sum(s[1] for s in segs)
        n = int(np.ceil(total / dt)) + 1
        t_robot = np.arange(n) * dt
        bounds = np.cumsum([0.0] + [s[1] for s in segs])
        phase = np.zeros(n, int)
        t_h = np.zeros(n)
        u = np.zeros(n)   # progress within the segment
        for i, tt in enumerate(t_robot):
            j = int(np.clip(np.searchsorted(bounds, tt, side="right") - 1, 0, len(segs) - 1))
            ph, dur, h0, h1 = segs[j]
            s = np.clip((tt - bounds[j]) / dur, 0, 1)
            phase[i], u[i], t_h[i] = PH[ph], s, h0 + s * (h1 - h0)

        # blend corrections for approach and return
        a_start = segs[1][2]
        a_end = segs[1][3]
        Th_a0, _ = human_target(a_start)
        Th_a1, _ = human_target(a_end)
        r_start, r_end = segs[9][2], segs[9][3]
        Th_r0, _ = human_target(r_start)
        Th_r1, _ = human_target(r_end)

        def corrected(Th, A_off, B_off, s):
            # A_off/B_off: (dp, dR) such that target = (dR @ R_h, p_h + dp); blended by s
            dp = (1 - s) * A_off[0] + s * B_off[0]
            dR = slerp2(A_off[1], B_off[1], s)
            T = np.eye(4)
            T[:3, :3] = dR @ Th[:3, :3]
            T[:3, 3] = Th[:3, 3] + dp
            return T

        def offset(target, human):
            return target[:3, 3] - human[:3, 3], target[:3, :3] @ human[:3, :3].T

        off_a0, off_a1 = offset(self.H_idle["right"], Th_a0), offset(H_pre, Th_a1)
        off_r0, off_r1 = offset(H_ret, Th_r0), offset(self.H_idle["right"], Th_r1)

        # fingers: DexPilot over the human frames, in order (it low-pass filters and warm-starts)
        self.fingers.reset("right")
        dex_q, dex_err, dex_err_mimic = [], [], []
        dex_err_proj = []
        for k in range(len(trk["t"])):
            qd, ref = self.fingers.retarget("right", trk["local"][k])
            qp = mimic_project(qd)
            dex_q.append(qp)
            if trk["valid"][k]:
                dex_err.append(self.fingers.vector_error("right", qd, ref, mimic=False))
                dex_err_mimic.append(self.fingers.vector_error("right", qd, ref, mimic=True))
                dex_err_proj.append(self.fingers.vector_error("right", qp, ref, mimic=True))
        zeros = {n_: 0.0 for n_ in self.q_open}

        def mix(a, b, s):
            return {k_: (1 - s) * a.get(k_, 0.0) + s * b.get(k_, 0.0) for k_ in set(a) | set(b)}

        targets_R, hand_q, lift_need = [], [], []
        for i in range(n):
            ph, s = PHASES[phase[i]], u[i]
            sm = C.min_jerk(s)
            if ph == "idle":
                T, hq = self.H_idle["right"], zeros
            elif ph == "approach":
                Th, kidx = human_target(t_h[i])
                T = corrected(Th, off_a0, off_a1, sm)
                dq = {k_: v for k_, v in dex_q[kidx].items() if k_ in self.q_open}
                hq = mix(mix(zeros, dq, C.min_jerk(min(1.0, s / 0.25))), self.q_open,
                         C.min_jerk(max(0.0, (s - 0.6) / 0.4)))
            elif ph == "descend":
                T, hq = blend_pose(H_pre, Hg, sm), self.q_open
            elif ph == "close":
                T, hq = Hg, mix(self.q_open, self.q_cmd, sm)
            elif ph == "lift":
                T, hq = blend_pose(Hg, H_lift, sm), self.q_cmd
            elif ph == "transport":
                T = blend_pose(H_lift, H_preins, sm)
                T[2, 3] += 0.03 * np.sin(np.pi * s)
                hq = self.q_cmd
            elif ph == "insert":
                sd = C.min_jerk(min(1.0, s * (DUR["insert"] + DUR["settle"]) / DUR["insert"]))
                T, hq = blend_pose(H_preins, Hrel, sd), self.q_cmd
            elif ph == "release":
                # Two stages at the release pose. First every pad parts from the cube by the same ~7 mm (q_rel)
                # over RELEASE_PART of the phase, so the cube drops straight; then the hand opens fully. A single
                # cmd -> open blend parts the thumb and the fingers at different times, and in Isaac the late side
                # kicked the cube ~5 mm sideways and 10-12 deg onto a socket wall (full run 6: 4 of 13 clips).
                if slow_release:
                    if s < 0.7:
                        hq = mix(self.q_cmd, self.q_touch, s / 0.7)
                    elif s < 0.85:
                        hq = mix(self.q_touch, q_rel, C.min_jerk((s - 0.7) / 0.15))
                    else:
                        hq = mix(q_rel, self.q_open, C.min_jerk((s - 0.85) / 0.15))
                elif profile == "blend":
                    hq = mix(self.q_cmd, self.q_open, sm)
                elif s < RELEASE_PART:
                    hq = mix(self.q_cmd, q_rel, C.min_jerk(s / RELEASE_PART))
                else:
                    hq = mix(q_rel, self.q_open, C.min_jerk((s - RELEASE_PART) / (1 - RELEASE_PART)))
                T = Hrel
            elif ph == "retreat":
                T, hq = blend_pose(Hrel, H_ret, sm), self.q_open
            elif ph == "return":
                Th, kidx = human_target(t_h[i])
                T = corrected(Th, off_r0, off_r1, sm)
                hq = mix(self.q_open, zeros, sm)
            else:
                T, hq = self.H_idle["right"], zeros
            lift_need.append(self.clear_lift(T, hq, C_start_r if ph == "approach" else C_seat_used)
                             if ph in ("approach", "return") else 0.0)
            targets_R.append(T)
            hand_q.append(hq)
        # obstacle lift, smoothed (dilate then blur) so the free-space path stays continuous; it tapers to zero
        # at the segment ends, where the planned pre-grasp / retreat poses are already clear
        from scipy.ndimage import maximum_filter1d
        lift_need = gaussian_filter1d(maximum_filter1d(np.array(lift_need), 9), 3.0)
        for i in range(n):
            if PHASES[phase[i]] in ("approach", "return") and lift_need[i] > 1e-4:
                taper = np.sin(np.pi * np.clip(u[i], 0, 1)) ** 0.5
                targets_R[i] = lift_T(targets_R[i], lift_need[i] * taper)
        free_lift_max_mm = float(lift_need.max() * 1000)

        # arm IK, sequential. Seeds (and the null-space posture target, as Isaac Lab's
        # update_null_space_joint_targets does) come from a joint-space interpolation between the planned
        # keyframes, so every tick stays on the keyframes' IK branch. Transport is pure joint interpolation
        # (its Cartesian path only has to clear the scene); its FK becomes the recorded target.
        keys = plan.get("keys")
        if keys is None:
            raise RuntimeError("no feasible contact plan (IK)")
        kseq = {"idle": ("init", "init"), "approach": ("init", "pregrasp"), "descend": ("pregrasp", "grasp"),
                "close": ("grasp", "grasp"), "lift": ("grasp", "lift"), "transport": ("lift", "preinsert"),
                "insert": ("preinsert", "release"), "release": ("release", "release"),
                "retreat": ("release", "retreat"), "return": ("retreat", "init"), "hold": ("init", "init")}
        keys = dict(keys, init=self.q_init)
        Q, res, achieved = [], [], []
        q = self.q_init.copy()
        for i in range(n):
            ph, s_ = PHASES[phase[i]], u[i]
            ka, kb = kseq[ph]
            sm = C.min_jerk(min(1.0, s_ * (DUR["insert"] + DUR["settle"]) / DUR["insert"])) if ph == "insert" \
                else C.min_jerk(s_)
            q_seed = (1 - sm) * keys[ka] + sm * keys[kb]
            if ph == "transport":
                q = q_seed.copy()
                targets_R[i] = self.ik.eef(q, "right")
                r = {"right": (0.0, 0.0), "left": (0.0, 0.0)}
            else:
                self.ik.posture.set_target(q_seed[self.ik.ctrl_idx])
                seed = q if ph in ("approach", "return") else 0.5 * (q + q_seed)
                q, r = self.ik.solve(seed, {"right": targets_R[i], "left": self.H_idle["left"]}, iters=60)
            Q.append(q.copy())
            res.append([r["right"], r["left"]])
            achieved.append(self.ik.eef(q, "right"))
        self.ik.posture.set_target(self.q_init[self.ik.ctrl_idx])
        Q, res = np.array(Q), np.array(res)
        jump = np.degrees(np.abs(np.diff(Q[:, [self.ik.names.index(j) for j in C.ARM_JOINTS["right"]]], axis=0)))
        max_step_deg = float(jump.max())
        if max_step_deg > 15:
            flags.append(f"arm_joint_step>{max_step_deg:.0f}deg")
        self_clear = min(self.self_clearance(Q[i]) for i in range(0, n, 2))
        if self_clear < 0.0:   # Isaac's GR1T2 collides with itself (enabled_self_collisions): not replayable
            raise RuntimeError(f"self-collision along the trajectory ({self_clear * 1000:.1f} mm, right arm vs "
                               "torso / left arm)")

        # assemble joint targets in OUTPUT_JOINTS order
        names = self.ik.names
        out = np.zeros((n, len(C.OUTPUT_JOINTS)))
        for i in range(n):
            full = dict(zip(names, Q[i]))
            hq = dict(hand_q[i])
            for jn, (refj, mlt) in C.MIMIC.items():
                if refj in hq:
                    hq[jn] = mlt * hq[refj]
            for j, jn in enumerate(C.OUTPUT_JOINTS):
                out[i, j] = hq.get(jn, full.get(jn, 0.0)) if jn[:2] in ("L_", "R_") else full[jn]
        lo = np.array([self.robot.lower[self.robot.qidx[j]] for j in C.OUTPUT_JOINTS])
        hi = np.array([self.robot.upper[self.robot.qidx[j]] for j in C.OUTPUT_JOINTS])
        clipped = int(((out < lo - 1e-6) | (out > hi + 1e-6)).sum())
        out = np.clip(out, lo, hi)

        # diagnostics: clearances along the trajectory
        table_clear, cube_pen_free = [], []
        for i in range(n):
            hq = hand_q[i]
            pts = transform(achieved[i], self.hand.points("right", {k_: v for k_, v in hq.items()}))
            table_clear.append(pts[:, 2].min() - self.table_z_r)
            if PHASES[phase[i]] in ("idle", "approach", "descend"):
                cube_pen_free.append(C.box_sdf(pts, C_start_r, np.full(3, C.CUBE_HALF)).min())
        act_mask = np.isin(phase, [PH["approach"], PH["return"]])
        pos_res = res[:, 0, 0]
        rot_res = res[:, 0, 1]
        contact_mask = np.isin(phase, [PH[p] for p in ("descend", "close", "lift", "transport", "insert",
                                                         "release", "retreat")])
        de = np.array(dex_err) if dex_err else np.zeros((0, 2))
        dem = np.array(dex_err_mimic) if dex_err_mimic else np.zeros((0, 2))
        dep = np.array(dex_err_proj) if dex_err_proj else np.zeros((0, 2))
        metrics = dict(
            clip=name, n=n, duration_s=float(t_robot[-1]), human_valid_frac=trk["frac_valid"],
            ik_pos_res_mm=dict(mean=float(pos_res.mean() * 1000), p95=float(np.percentile(pos_res, 95) * 1000),
                               max=float(pos_res.max() * 1000),
                               contact_max=float(pos_res[contact_mask].max() * 1000),
                               approach_return_mean=float(pos_res[act_mask].mean() * 1000) if act_mask.any() else 0),
            ik_rot_res_deg=dict(mean=float(rot_res.mean()), p95=float(np.percentile(rot_res, 95)),
                                max=float(rot_res.max()), contact_max=float(rot_res[contact_mask].max())),
            ik_left_max_mm=float(res[:, 1, 0].max() * 1000),
            finger_dexpilot_err_mm=dict(
                all_vectors_mean=float(de[:, 0].mean() * 1000) if len(de) else None,
                wrist_tip_mean=float(de[:, 1].mean() * 1000) if len(de) else None,
                all_vectors_mean_with_mimic=float(dem[:, 0].mean() * 1000) if len(dem) else None,
                wrist_tip_mean_with_mimic=float(dem[:, 1].mean() * 1000) if len(dem) else None,
                all_vectors_mean_projected=float(dep[:, 0].mean() * 1000) if len(dep) else None,
                wrist_tip_mean_projected=float(dep[:, 1].mean() * 1000) if len(dep) else None,
                frames=int(len(de))),
            release_profile=profile,
            contact_plan=dict(grasp=plan.get("grasp"), waist_used=bool(plan.get("waist")),
                              grasp_symmetry=plan["k"],
                              inhand_source=("isaac replay (--inhand)" if self.inhand_override is not None
                                             else self.grasps[plan["gi"]]["delta_source"]), tilt_deg=plan["tilt"], seat_symmetry=plan["m"],
                              wrist_rotation_deg=plan["rot_deg"], feasible=plan["feasible"],
                              wrist_limit_margin_deg=plan.get("wrist_margin_deg"), score=plan.get("score"),
                              elbow_max_deg=plan.get("elbow_max_deg"), release_dz_mm=plan.get("release_dz", 0) * 1000,
                              ik_worst_mm_deg=[plan["ik_worst"][0] * 1000, plan["ik_worst"][1]],
                              candidates=n_cand, tried=len(tried),
                              descent_clear_mm=plan.get("descent_clear", float("nan")) * 1000,
                              grasp_base_clear_mm=plan.get("grasp_base_clear", float("nan")) * 1000,
                              transport_clear_mm=plan.get("transport_clear", float("nan")) * 1000,
                              table_clear_mm=plan["table_clear"] * 1000, base_clear_mm=plan["base_clear"] * 1000,
                              arm_table_clear_mm=plan.get("arm_table_clear", float("nan")) * 1000),
            min_hand_table_clear_mm=float(np.min(table_clear) * 1000),
            min_self_clear_mm=float(self_clear * 1000),
            min_hand_cube_clear_before_grasp_mm=float(np.min(cube_pen_free) * 1000),
            joint_limit_clips=clipped, max_arm_joint_step_deg=max_step_deg, free_space_lift_max_mm=free_lift_max_mm,
            flags=flags,
            runtime_s=time.time() - t0)
        if metrics["min_hand_cube_clear_before_grasp_mm"] < 0:
            flags.append("hand_touches_cube_before_grasp")
        expect_held = np.isin(phase, [PH["lift"], PH["transport"], PH["insert"]])
        npz = dict(
            t=t_robot, control_hz=np.float64(C.CONTROL_HZ), t_human=t_h,
            joint_names=np.array(C.OUTPUT_JOINTS), q=out.astype(np.float32),
            phase=phase.astype(np.int8), phase_names=np.array(PHASES), expect_held=expect_held,
            T_robot_base=self.T_rb, T_world_robot=C.T_world_robot(), T_world_base=C.T_world_sheet(self.base_xy_w, self.base_yaw_deg),
            base_yaw_deg=np.float64(self.base_yaw_deg),
            base_xy_world=np.array(self.base_xy_w), table_top_z_world=np.float64(C.TABLE_TOP_Z_W),
            cube_start_base=demo["cube_start"], cube_seat_target_base=C.inv_T(self.T_rb) @ C_seat_used,
            T_hand_cube=plan["Gk"], T_hand_cube_inhand_planned=self.inhand(plan) @ plan["Gk"],
            eef_target_right=np.array(targets_R).astype(np.float32),
            eef_achieved_right=np.array(achieved).astype(np.float32), ik_residual=res.astype(np.float32),
            grasp_symmetry=np.int64(plan["k"]), seat_symmetry=np.int64(plan["m"]),
            tilt_deg=np.float64(plan["tilt"]), flags=np.array(flags if flags else [""]),
            meta=np.array(json.dumps(dict(
                source_demo=name, robot_usd="Isaac/5.1 Robots/FourierIntelligence/GR-1/GR1T2_fourier_hand_6dof",
                env="Isaac-PickPlace-GR1T2-Abs-v0 scene (v2.3.2), JointPositionAction on joint_names",
                ik="Pink 3.1.0, Isaac Lab v2.3.2 GR1T2 tasks", fingers="dex-retargeting 0.4.6 DexPilot",
                grasp=plan.get("grasp"), squeeze_scale=self.squeeze_scale, release_profile=profile))),
        )
        return npz, metrics


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("demos", nargs="*", default=[os.path.join(C.ROOT, "demos", "trial_*")])
    ap.add_argument("--out", default=C.RETARGET)
    ap.add_argument("--inhand", default="",
                    help="Directory of Isaac replay outputs (<clip>/verify.json): re-plan each clip's insertion "
                         "with the in-hand cube pose the replay measured (inhand_T_hand_cube_measured).")
    ap.add_argument("--summary", default=None,
                    help="Batch summary path (default <out>/summary.json); '' to skip (one job task per clip).")
    ap.add_argument("--strict", action="store_true",
                    help="Job mode: a clip that cannot be planned (RuntimeError) is written as <out>/<clip>/"
                         "skipped.json and the run succeeds; any other exception exits non-zero.")
    ap.add_argument("--fingers", type=int, default=4, choices=(0, 4, 5),
                    help="Grasp library subset: 4 = thumb vs index + middle + ring (pinky tucked, as the human "
                         "demos), 5 = pinky on the same face too, 0 = all.")
    ap.add_argument("--release-variants", default="",
                    help="Comma list of release profiles (slow, blend, twostage). Each is written to "
                         "<out>/<clip>/variants/<profile>/gr1t2.npz; <out>/<clip>/gr1t2.npz is the first.")
    ap.add_argument("--squeeze-scale", type=float, default=1.0,
                    help="Scale the grasp's squeeze (command - touch). The bundle passes the template's SqueezeScale.")
    args = ap.parse_args()
    dirs = sorted(d for g in args.demos for d in glob.glob(g) if os.path.isdir(d))
    missing = [d for d in dirs if not os.path.isfile(os.path.join(d, "demo.npz"))]
    for d in missing:
        name = os.path.basename(os.path.normpath(d))
        os.makedirs(os.path.join(args.out, name), exist_ok=True)
        Path(os.path.join(args.out, name, "skipped.json")).write_text(
            json.dumps(dict(clip=name, skipped=True, reason="no demo.npz (Output A marked the clip unusable)"), indent=1),
            encoding="utf-8",
        )
        print(f"{name}: skipped (no demo.npz)")
    dirs = [d for d in dirs if d not in missing]
    rt = Retargeter(fingers=args.fingers, squeeze_scale=args.squeeze_scale)
    summary = []
    for d in dirs:
        name = os.path.basename(os.path.normpath(d))
        demo = dict(np.load(os.path.join(d, "demo.npz"), allow_pickle=False))
        rt.inhand_override = None
        if args.inhand:
            vj = os.path.join(args.inhand, name, "verify.json")
            prev = os.path.join(args.out, name, "gr1t2.npz")
            if os.path.isfile(vj) and os.path.isfile(prev):
                meas = json.loads(Path(vj).read_text(encoding="utf-8")).get("inhand_T_hand_cube_measured")
                if meas is not None:
                    Gk_prev = np.load(prev)["T_hand_cube"]
                    rt.inhand_override = np.array(meas) @ C.inv_T(Gk_prev)
        od = os.path.join(args.out, name)
        os.makedirs(od, exist_ok=True)
        for stale in ("gr1t2.npz", "retarget_report.json", "skipped.json"):
            if os.path.exists(os.path.join(od, stale)):
                os.remove(os.path.join(od, stale))
        variants = [v for v in args.release_variants.split(",") if v]
        for v in variants:
            if v not in RELEASE_PROFILES:
                raise SystemExit(f"unknown release profile {v!r}; choose from {RELEASE_PROFILES}")
        shutil.rmtree(os.path.join(od, "variants"), ignore_errors=True)
        try:
            rt.release_profile = variants[0] if variants else "auto"
            npz, met = rt.run(demo, name)
            for v in variants:
                rt.release_profile = v
                npz_v, met_v = (npz, met) if v == variants[0] else rt.run(demo, name)
                vd = os.path.join(od, "variants", v)
                os.makedirs(vd, exist_ok=True)
                np.savez_compressed(os.path.join(vd, "gr1t2.npz"), **npz_v)
                Path(os.path.join(vd, "retarget_report.json")).write_text(json.dumps(met_v, indent=1), encoding="utf-8")
            rt.release_profile = "auto"
        except RuntimeError as exc:   # planning found no feasible / valid solution: a result, not a crash
            print(f"{name}: SKIPPED {exc}")
            Path(os.path.join(od, "skipped.json")).write_text(
                json.dumps(dict(clip=name, skipped=True, reason=str(exc)), indent=1),
                encoding="utf-8",
            )
            summary.append(dict(clip=name, ok=False, error=str(exc)))
            continue
        except Exception as exc:  # noqa: BLE001 - one bad clip must not stop a local batch
            if args.strict:
                raise
            print(f"{name}: FAILED {exc!r}")
            summary.append(dict(clip=name, ok=False, error=repr(exc)))
            continue
        np.savez_compressed(os.path.join(od, "gr1t2.npz"), **npz)
        Path(os.path.join(od, "retarget_report.json")).write_text(json.dumps(met, indent=1), encoding="utf-8")
        cp = met["contact_plan"]
        fe = met["finger_dexpilot_err_mm"]
        print(f"{name}: {met['n']} steps {met['duration_s']:.1f}s | IK pos mean {met['ik_pos_res_mm']['mean']:.2f} "
              f"p95 {met['ik_pos_res_mm']['p95']:.2f} max {met['ik_pos_res_mm']['max']:.1f} mm "
              f"(contact max {met['ik_pos_res_mm']['contact_max']:.2f}) rot mean {met['ik_rot_res_deg']['mean']:.2f} "
              f"max {met['ik_rot_res_deg']['max']:.1f} deg | wrist turn {cp['wrist_rotation_deg']:.0f} deg "
              f"sym g{cp['grasp_symmetry']}/s{cp['seat_symmetry']} tilt {cp['tilt_deg']} feasible {cp['feasible']} | "
              f"dex wrist-tip {fe['wrist_tip_mean'] or float('nan'):.0f}/{fe['wrist_tip_mean_projected'] or float('nan'):.0f} mm "
              f"| clear table {met['min_hand_table_clear_mm']:.1f} "
              f"cube {met['min_hand_cube_clear_before_grasp_mm']:.1f} mm | {met['runtime_s']:.0f}s {met['flags']}")
        met["ok"] = True
        summary.append(met)
    summary_path = os.path.join(args.out, "summary.json") if args.summary is None else args.summary
    if summary_path:
        with open(summary_path, "w", encoding="utf-8") as fh:
            json.dump(dict(base_xy_world=rt.base_xy_w, base_yaw_deg=rt.base_yaw_deg, T_robot_base=rt.T_rb.tolist(),
                           clips=summary), fh, indent=1)


if __name__ == "__main__":
    main()
