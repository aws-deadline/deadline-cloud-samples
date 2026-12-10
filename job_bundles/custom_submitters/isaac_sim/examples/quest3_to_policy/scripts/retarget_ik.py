# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""Arm IK for GR1T2 with Pink, configured exactly like Isaac Lab v2.3.2's GR1T2 Pink IK action
(pickplace_gr1t2_env_cfg.py): FrameTasks on both ``*_hand_pitch_link`` frames, a DampingTask and Isaac Lab's
NullSpacePostureTask (imported from the installed isaaclab package), the daqp solver, only the 14 arm joints
controlled. Offline we iterate the same QP step until the targets converge instead of taking one step per control
tick, so the joint targets we export are the IK fixed point, and we report the residual.
"""

from __future__ import annotations

import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import pinocchio as pin  # noqa: E402
from pink import solve_ik  # noqa: E402
from pink.tasks import DampingTask, FrameTask  # noqa: E402
from scipy.spatial.transform import Rotation as R  # noqa: E402

import retarget_common as C  # noqa: E402
# Isaac Lab's Pink tasks, from the installed isaaclab package (BSD-3-Clause). Importing the submodules
# directly needs only pinocchio and pin-pink, not Isaac Sim. Isaac Lab 3.0 takes the posture task's settings
# as one configuration object instead of keyword arguments; the math is unchanged from v2.3.2.
from types import SimpleNamespace  # noqa: E402

from isaaclab.controllers.pink_ik.null_space_posture_task import NullSpacePostureTask  # noqa: E402
from isaaclab.controllers.pink_ik.pink_kinematics_configuration import PinkKinematicsConfiguration  # noqa: E402


def robot_anatomical_frames(robot: C.Robot):
    """R_link_anat per side: the anatomical hand frame (retarget_common.hand_frame_from_keypoints) expressed in
    the *_hand_pitch_link frame, built from the robot's own wrist + finger-base joint origins, so the human hand
    frame maps onto the robot hand by anatomy rather than by an axis convention."""
    robot.fk(robot.q_from({}))
    out = {}
    for side, s in (("left", "L"), ("right", "R")):
        Tl = C.inv_T(robot.T(C.EEF[side]))
        kp = np.zeros((21, 3))
        for i, f in ((5, "index"), (9, "middle"), (13, "ring"), (17, "pinky")):
            kp[i] = (Tl @ robot.T(C.PREFIX + f"{s}_{f}_proximal_link"))[:3, 3]
        out[side] = C.hand_frame_from_keypoints(kp, side)
    return out


class ArmIK:
    def __init__(self, robot: C.Robot | None = None, waist: bool = False):
        """waist=False: Isaac-PickPlace-GR1T2-Abs-v0 (14 arm joints). waist=True: as
        Isaac-PickPlace-GR1T2-WaistEnabled-Abs-v0, the 3 waist joints are controlled too."""
        self.robot = robot or C.Robot()
        self.waist = waist
        controlled = C.ARM_JOINTS["left"] + C.ARM_JOINTS["right"] + (C.WAIST_JOINTS if waist else [])
        self.cfg = PinkKinematicsConfiguration(controlled_joint_names=controlled, urdf_path=C.URDF,
                                               mesh_path=C.MESH_DIR)
        self.names = self.cfg.all_joint_names_pinocchio_order
        P = C.PINK
        self.frame_tasks = {
            side: FrameTask(C.EEF[side], position_cost=P["position_cost"], orientation_cost=P["orientation_cost"],
                            lm_damping=P["lm_damping"], gain=P["gain"])
            for side in ("left", "right")
        }
        self.posture = NullSpacePostureTask(SimpleNamespace(
            cost=P["posture_cost"], lm_damping=P["posture_lm_damping"], gain=1.0,
            controlled_frames=[C.EEF["left"], C.EEF["right"]],
            controlled_joints=C.ARM_JOINTS["left"][:4] + C.ARM_JOINTS["right"][:4] + C.WAIST_JOINTS))
        q0 = np.zeros(len(self.names))
        for n, v in C.INIT_JOINT_POS.items():
            q0[self.names.index(n)] = v
        self.q_init = q0
        self.tasks = [self.frame_tasks["left"], self.frame_tasks["right"], DampingTask(cost=P["damping_cost"]),
                      self.posture]
        self.ctrl_idx = list(self.cfg._controlled_joint_indices)  # pinocchio order of the reduced model's v
        # As in PinkIKController.__init__: the posture target lives in the controlled (reduced) model's q.
        self.posture.set_target(q0[self.ctrl_idx])

    def eef(self, q, side):
        self.cfg.update(q)
        return self.cfg.get_transform_frame_to_world(C.EEF[side]).homogeneous

    def solve(self, q, targets, dt=1.0 / C.CONTROL_HZ, iters=40, tol=1e-5):
        """targets: side -> 4x4 pose of the hand pitch link in the robot frame. Returns (q, residuals) with
        residuals[side] = (pos_err_m, rot_err_deg)."""
        q = q.copy()
        for side, T in targets.items():
            self.frame_tasks[side].set_target(pin.SE3(T[:3, :3], T[:3, 3]))
        for _ in range(iters):
            self.cfg.update(q)
            try:
                v = solve_ik(self.cfg, self.tasks, dt, solver=C.PINK["solver"], safety_break=False)
            except Exception:  # noqa: BLE001 - QP/SVD failure: keep q, as Isaac Lab's controller does
                break
            if v is None or not np.all(np.isfinite(v)):
                break
            dq = v * dt
            q[self.ctrl_idx] += dq
            q = np.clip(q, self.cfg.full_model.lowerPositionLimit, self.cfg.full_model.upperPositionLimit)
            if np.abs(dq).max() < tol:
                break
        res = {}
        self.cfg.update(q)
        for side, T in targets.items():
            A = self.cfg.get_transform_frame_to_world(C.EEF[side]).homogeneous
            res[side] = (float(np.linalg.norm(A[:3, 3] - T[:3, 3])),
                         float(np.degrees(R.from_matrix(A[:3, :3].T @ T[:3, :3]).magnitude())))
        return q, res
