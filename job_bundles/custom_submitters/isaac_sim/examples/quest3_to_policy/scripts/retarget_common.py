"""Shared constants, robot model and geometry for the GR1T2 trophy retarget (Output B).

Frames
------
world   Isaac Lab env frame of Isaac-PickPlace-GR1T2-Abs-v0 (v2.3.2 pickplace_gr1t2_env_cfg.py): Z up, the
        packing table at (0, 0.55, 0), the robot root at (0, 0, 0.93) yawed +90 deg, so the robot faces +Y.
robot   the GR1T2 root prim (= URDF ``base_link``). +X forward, +Y left, +Z up.
sheet   the capture sheet = trophy base frame in Stage A (bottom center of the hex base). +X right, +Y away from the
        person, +Z up, so it is the world frame translated onto the table top: the person and the robot face the
        same way.
"""

from __future__ import annotations

import json
import os

import numpy as np
from scipy.spatial.transform import Rotation as R
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RETARGET = os.path.join(ROOT, "retarget")
URDF = os.path.join(RETARGET, "assets", "gr1t2", "GR1T2_fourier_hand_6dof.urdf")
MESH_DIR = os.path.join(RETARGET, "assets", "gr1t2")
HAND_URDF_DIR = os.path.join(RETARGET, "assets", "nvidia", "IsaacLab", "Mimic", "GR1T2_assets")
DEX_CFG_DIR = os.path.join(RETARGET, "_ref", "isaaclab-v2.3.2", "isaaclab", "isaaclab", "devices", "openxr",
                           "retargeters", "humanoid", "fourier", "data", "configs", "dex-retargeting")
# TROPHY_BUILD=<dir> selects another asset build (e.g. assets/build_chamfer); the bundle builder copies the chosen
# one to the bundle's assets/build, so jobs need no variable.
TROPHY = os.path.abspath(os.environ.get("TROPHY_BUILD") or os.path.join(ROOT, "assets", "build"))
PREFIX = "GR1T2_fourier_hand_6dof_"

# ---------------------------------------------------------------- placement --
ROBOT_POS_W = np.array([0.0, 0.0, 0.93])          # pickplace_gr1t2_env_cfg.py robot init_state
ROBOT_QUAT_W = np.array([0.7071, 0.0, 0.0, 0.7071])  # wxyz, yaw +90 deg
TABLE_POS_W = np.array([0.0, 0.55, 0.0])           # packing_table init_state
TABLE_TOP_Z_W = 0.994   # packing_table.usd: boundingCube collider top (measured from the USD)
TABLE_Y_RANGE_W = (0.169, 0.931)
# Trophy base (sheet origin) on the table, in world. Chosen by scripts/retarget_placement.py (worst-case IK
# residual over all spots); see retarget/placement.json. Default kept here so every script agrees.
BASE_XY_W_DEFAULT = (0.10, 0.36)
BASE_DROP_M = 0.001     # spawn the base 1 mm above the table and let it settle

CONTROL_HZ = 20.0       # Isaac-PickPlace-GR1T2: sim dt 1/120, decimation 6

ARM_JOINTS = {
    "left": ["left_shoulder_pitch_joint", "left_shoulder_roll_joint", "left_shoulder_yaw_joint",
             "left_elbow_pitch_joint", "left_wrist_yaw_joint", "left_wrist_roll_joint", "left_wrist_pitch_joint"],
    "right": ["right_shoulder_pitch_joint", "right_shoulder_roll_joint", "right_shoulder_yaw_joint",
              "right_elbow_pitch_joint", "right_wrist_yaw_joint", "right_wrist_roll_joint", "right_wrist_pitch_joint"],
}
# Same order as pickplace_gr1t2_env_cfg.py ActionsCfg.upper_body_ik.hand_joint_names (22 hand joints).
HAND_JOINTS_ISAACLAB = [
    "L_index_proximal_joint", "L_middle_proximal_joint", "L_pinky_proximal_joint", "L_ring_proximal_joint",
    "L_thumb_proximal_yaw_joint", "R_index_proximal_joint", "R_middle_proximal_joint", "R_pinky_proximal_joint",
    "R_ring_proximal_joint", "R_thumb_proximal_yaw_joint", "L_index_intermediate_joint",
    "L_middle_intermediate_joint", "L_pinky_intermediate_joint", "L_ring_intermediate_joint",
    "L_thumb_proximal_pitch_joint", "R_index_intermediate_joint", "R_middle_intermediate_joint",
    "R_pinky_intermediate_joint", "R_ring_intermediate_joint", "R_thumb_proximal_pitch_joint",
    "L_thumb_distal_joint", "R_thumb_distal_joint",
]
WAIST_JOINTS = ["waist_yaw_joint", "waist_pitch_joint", "waist_roll_joint"]
# Joint position targets written to gr1t2.npz: both arms, waist, both hands (all 22, mimic joints included so
# the replay's JointPositionAction can drive exactly these names).
OUTPUT_JOINTS = ARM_JOINTS["left"] + ARM_JOINTS["right"] + WAIST_JOINTS + HAND_JOINTS_ISAACLAB

# PhysX mimic joints in the USD: q = MIMIC_MULT * q_ref (from physxMimicJoint:rotZ:gearing, offset 0)
MIMIC = {f"{s}_{f}_intermediate_joint": (f"{s}_{f}_proximal_joint", m)
         for s in "LR" for f, m in (("index", 1.128), ("middle", 1.128), ("ring", 1.128), ("pinky", 1.128))}
MIMIC.update({f"{s}_thumb_distal_joint": (f"{s}_thumb_proximal_pitch_joint", 0.974) for s in "LR"})

# Exact multipliers are read from the URDF at load time (load_mimic) and override these defaults.

# Initial joint positions, pickplace_gr1t2_env_cfg.py ObjectTableSceneCfg.robot.init_state.
INIT_JOINT_POS = {"right_elbow_pitch_joint": -1.5708, "left_elbow_pitch_joint": -1.5708}

# Pink tasks exactly as pickplace_gr1t2_env_cfg.py (v2.3.2) ActionsCfg.upper_body_ik.controller.
PINK = dict(position_cost=8.0, orientation_cost=1.0, lm_damping=12.0, gain=0.5, damping_cost=0.5,
            posture_cost=0.5, posture_lm_damping=1.0, solver="daqp")
EEF = {"left": PREFIX + "left_hand_pitch_link", "right": PREFIX + "right_hand_pitch_link"}

# ------------------------------------------------------------------ trophy ---
REST = json.loads(Path(os.path.join(TROPHY, "rest_pose.json")).read_text(encoding="utf-8"))
CUBE_EDGE = REST["cube_edge_m"]
CUBE_HALF = CUBE_EDGE / 2
BASE_TOP_Z = REST["base_height_m"]
BASE_HEX_R = 0.05


def quat_wxyz_to_mat(q):
    return R.from_quat([q[1], q[2], q[3], q[0]]).as_matrix()


def mat_to_quat_wxyz(Rm):
    x, y, z, w = R.from_matrix(Rm).as_quat()
    return np.array([w, x, y, z])


def make_T(Rm=None, p=None):
    T = np.eye(4)
    if Rm is not None:
        T[:3, :3] = Rm
    if p is not None:
        T[:3, 3] = p
    return T


def inv_T(T):
    Ti = np.eye(4)
    Ti[:3, :3] = T[:3, :3].T
    Ti[:3, 3] = -T[:3, :3].T @ T[:3, 3]
    return Ti


T_REST_BASE_CUBE = make_T(quat_wxyz_to_mat(REST["cube_quat_wxyz_in_base"]), REST["cube_center_in_base_m"])


def cube_symmetries():
    """The 24 proper rotations of a cube (signed permutation matrices with det +1)."""
    import itertools
    out = []
    for perm in itertools.permutations(range(3)):
        for signs in itertools.product((1, -1), repeat=3):
            M = np.zeros((3, 3))
            for i, (j, s) in enumerate(zip(perm, signs)):
                M[i, j] = s
            if np.linalg.det(M) > 0:
                out.append(M)
    assert len(out) == 24
    return out


SYMS = cube_symmetries()


def seat_error(T_base_cube):
    """(pos_err_m, rot_err_deg, sym_index): distance of a cube pose (in the base frame) to the nearest of the 24
    symmetric seated poses."""
    pos = np.linalg.norm(T_base_cube[:3, 3] - T_REST_BASE_CUBE[:3, 3])
    R0 = T_REST_BASE_CUBE[:3, :3]
    best = (1e9, -1)
    for i, S in enumerate(SYMS):
        ang = np.degrees(R.from_matrix(T_base_cube[:3, :3].T @ R0 @ S).magnitude())
        best = min(best, (ang, i))
    return pos, best[0], best[1]


def T_world_robot():
    return make_T(quat_wxyz_to_mat(ROBOT_QUAT_W), ROBOT_POS_W)


def T_world_sheet(base_xy_w=None, base_yaw_deg=None):
    """Trophy base (= sheet) frame in the world: on the table top at (bx, by), yawed about +Z."""
    pl = load_placement()
    bx, by = base_xy_w if base_xy_w is not None else pl["base_xy_world"]
    yaw = base_yaw_deg if base_yaw_deg is not None else (pl.get("base_yaw_deg", 0.0) if base_xy_w is None else 0.0)
    return make_T(R.from_euler("z", yaw, degrees=True).as_matrix(), [bx, by, TABLE_TOP_Z_W])


def T_robot_sheet(base_xy_w=None, base_yaw_deg=None):
    return inv_T(T_world_robot()) @ T_world_sheet(base_xy_w, base_yaw_deg)


def load_placement():
    # RETARGET_PLACEMENT=<json> overrides retarget/placement.json (candidate placements under retarget/_dev/)
    p = os.environ.get("RETARGET_PLACEMENT") or os.path.join(RETARGET, "placement.json")
    if os.path.exists(p):
        return json.loads(Path(p).read_text(encoding="utf-8"))
    return {"base_xy_world": list(BASE_XY_W_DEFAULT), "base_yaw_deg": 0.0}


# ------------------------------------------------------------- robot model ---
class Robot:
    """Pinocchio model of the full GR1T2 URDF, plus collision hull vertices per link."""

    def __init__(self, urdf=URDF):
        import pinocchio as pin
        import trimesh
        import xml.etree.ElementTree as ET
        self.pin = pin
        self.model = pin.buildModelFromUrdf(urdf)
        self.data = self.model.createData()
        self.names = [self.model.names[i] for i in range(1, self.model.njoints)]
        self.qidx = {n: self.model.idx_qs[self.model.getJointId(n)] for n in self.names}
        self.lower = self.model.lowerPositionLimit.copy()
        self.upper = self.model.upperPositionLimit.copy()
        self.mimic = {}
        for j in ET.parse(urdf).getroot().iter("joint"):
            m = j.find("mimic")
            if m is not None:
                self.mimic[j.get("name")] = (m.get("joint"), float(m.get("multiplier")))
        self.hulls = {}
        for link in ET.parse(urdf).getroot().iter("link"):
            c = link.find("collision/geometry/mesh")
            if c is not None:
                self.hulls[link.get("name")] = trimesh.load(os.path.join(os.path.dirname(urdf), c.get("filename")))

    def q_from(self, d):
        q = self.pin.neutral(self.model)
        for n, v in d.items():
            q[self.qidx[n]] = v
        return q

    def apply_mimic(self, q):
        q = q.copy()
        for n, (ref, m) in self.mimic.items():
            q[self.qidx[n]] = m * q[self.qidx[ref]]
        return q

    def fk(self, q):
        self.pin.forwardKinematics(self.model, self.data, q)
        self.pin.updateFramePlacements(self.model, self.data)

    def T(self, frame):
        return self.data.oMf[self.model.getFrameId(frame)].homogeneous.copy()

    def link_points(self, links=None):
        """Hull vertices of each link in the robot frame, after fk()."""
        out = {}
        for name, h in self.hulls.items():
            if links is not None and name not in links:
                continue
            T = self.T(name)
            out[name] = (T[:3, :3] @ h.vertices.T).T + T[:3, 3]
        return out


def box_sdf(points, T_box, half):
    """Signed distance of points (N,3) to an axis-aligned box (half extents) posed at T_box."""
    p = (points - T_box[:3, 3]) @ T_box[:3, :3]
    q = np.abs(p) - half
    outside = np.linalg.norm(np.maximum(q, 0), axis=1)
    inside = np.minimum(np.max(q, axis=1), 0)
    return outside + inside


def min_jerk(s):
    s = np.clip(s, 0.0, 1.0)
    return 10 * s ** 3 - 15 * s ** 4 + 6 * s ** 5


def hand_frame_from_keypoints(kp, side):
    """Anatomical hand frame from 21 MANO-order keypoints (wrist, thumb1-4, index1-4, middle1-4, ring1-4,
    little1-4): x = toward the fingers (wrist -> middle MCP), z = out of the BACK of the hand, y = z cross x.
    Same construction for both hands, so the frame is right-handed for each."""
    w, idx, mid, pky = kp[0], kp[5], kp[9], kp[17]
    x = mid - w
    x /= np.linalg.norm(x)
    a, b = idx - w, pky - w
    n = np.cross(b, a) if side == "right" else np.cross(a, b)   # dorsal normal
    z = n - x * (n @ x)
    z /= np.linalg.norm(z)
    y = np.cross(z, x)
    return np.stack([x, y, z], axis=1)
