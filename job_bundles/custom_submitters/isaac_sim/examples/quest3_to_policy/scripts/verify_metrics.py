#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""Seat / grasp / penetration metrics for a GR1T2 trophy replay. numpy only, no Isaac imports, so the same code
scores every Isaac Lab replay (replay_gr1t2.py, batch_replay.py) and evaluation, and can be tested offline.

A replay log is a dict of arrays (all poses 4x4, world frame), N = recorded control steps:
    t (N,), T_cube (N,4,4), T_base (N,4,4), T_rhand (N,4,4) right_hand_pitch_link,
    link_names (L,), T_links (N,L,4,4) hand links, q_target (N,J), q_actual (N,J), phase (N,), expect_held (N,)
Geometry (trophy_scene/hulls.npz):
    base_hull_{i}_planes (F,4) outward unit normals n and offsets b (n.x <= b inside), base frame
    link_hull_<link> (V,3) collision-hull vertices in the link frame
    cube_edge, rest_T_base_cube (4,4)
"""

from __future__ import annotations

import itertools
import os

import numpy as np

# Success criterion (seat tolerance). The workload's SeatPosTolMm / SeatRotTolDeg parameters set these through
# the environment; the defaults are the trophy task's 2 mm / 3 deg.
SEAT_POS_TOL_M = float(os.environ.get("PAI_SEAT_POS_TOL_MM") or 2.0) / 1000.0
SEAT_ROT_TOL_DEG = float(os.environ.get("PAI_SEAT_ROT_TOL_DEG") or 3.0)
HOLD_POS_TOL_M = 0.010
HOLD_ROT_TOL_DEG = 10.0
FINGER_CONTACT_M = 0.002
FINGERS = {"thumb": ["R_thumb_distal_link", "R_thumb_proximal_link"],
           "index": ["R_index_intermediate_link", "R_index_proximal_link"],
           "middle": ["R_middle_intermediate_link", "R_middle_proximal_link"],
           "ring": ["R_ring_intermediate_link", "R_ring_proximal_link"],
           "pinky": ["R_pinky_intermediate_link", "R_pinky_proximal_link"],
           "palm": ["right_hand_pitch_link"]}


def inv_T(T):
    Ti = np.eye(4)
    Ti[:3, :3] = T[:3, :3].T
    Ti[:3, 3] = -T[:3, :3].T @ T[:3, 3]
    return Ti


def rot_angle_deg(Rm):
    c = (np.trace(Rm) - 1.0) / 2.0
    return float(np.degrees(np.arccos(np.clip(c, -1.0, 1.0))))


def cube_symmetries():
    out = []
    for perm in itertools.permutations(range(3)):
        for signs in itertools.product((1, -1), repeat=3):
            M = np.zeros((3, 3))
            for i, (j, s) in enumerate(zip(perm, signs)):
                M[i, j] = s
            if np.linalg.det(M) > 0:
                out.append(M)
    return out


SYMS = cube_symmetries()


def seat_error(T_base_cube, T_rest):
    """(pos_m, rot_deg, sym): distance of the cube (base frame) to the nearest of its 24 symmetric seats."""
    pos = float(np.linalg.norm(T_base_cube[:3, 3] - T_rest[:3, 3]))
    R0 = T_rest[:3, :3]
    angs = [rot_angle_deg(T_base_cube[:3, :3].T @ R0 @ S) for S in SYMS]
    k = int(np.argmin(angs))
    return pos, float(angs[k]), k


def cube_surface_points(half, n=7):
    g = np.linspace(-half, half, n)
    pts = []
    for ax in range(3):
        for s in (-half, half):
            a, b = np.meshgrid(g, g)
            p = np.zeros((a.size, 3))
            p[:, ax] = s
            p[:, (ax + 1) % 3] = a.ravel()
            p[:, (ax + 2) % 3] = b.ravel()
            pts.append(p)
    return np.unique(np.vstack(pts).round(9), axis=0)


def box_sdf(points, T_box, half):
    p = (points - T_box[:3, 3]) @ T_box[:3, :3]
    q = np.abs(p) - half
    return np.linalg.norm(np.maximum(q, 0), axis=1) + np.minimum(np.max(q, axis=1), 0)


def hull_depth(points, planes):
    """Penetration depth (>= 0) of each point into a convex hull given as planes (n, b): n.x <= b inside."""
    d = points @ planes[:, :3].T - planes[:, 3]
    return np.maximum(0.0, -d.max(axis=1))


def cube_base_penetration(T_base_cube, half, base_planes, base_verts):
    """Max interpenetration (m) between the cube box and the base's convex pieces, both directions."""
    surf = (T_base_cube[:3, :3] @ cube_surface_points(half).T).T + T_base_cube[:3, 3]
    depth = 0.0
    for planes, verts in zip(base_planes, base_verts):
        depth = max(depth, float(hull_depth(surf, planes).max()))
        depth = max(depth, float(np.maximum(0.0, -box_sdf(verts, T_base_cube, half)).max()))
    return depth


def load_geometry(npz):
    g = dict(np.load(npz, allow_pickle=False))
    i = 0
    planes, verts = [], []
    while f"base_hull_{i}_planes" in g:
        planes.append(g[f"base_hull_{i}_planes"])
        verts.append(g[f"base_hull_{i}_verts"])
        i += 1
    links = {k[len("link_hull_"):]: v for k, v in g.items() if k.startswith("link_hull_")}
    return dict(base_planes=planes, base_verts=verts, links=links, half=float(g["cube_edge"]) / 2,
                rest=g["rest_T_base_cube"])


def compute_verify(log, geom, table_top_z, stride=1):
    T_cube, T_base, T_rh = log["T_cube"], log["T_base"], log["T_rhand"]
    n = len(T_cube)
    half = geom["half"]
    rest = geom["rest"]
    # seat, final + per step
    seat = [seat_error(inv_T(T_base[i]) @ T_cube[i], rest) for i in range(n)]
    pos_f, rot_f, sym_f = seat[-1]
    seated_now = np.array([p < SEAT_POS_TOL_M and r < SEAT_ROT_TOL_DEG for p, r, _ in seat])
    first_seated = int(np.argmax(seated_now)) if seated_now.any() else -1
    # grasp hold
    held = log["expect_held"].astype(bool)
    held_frac, first_slip, inhand = None, -1, None
    if held.any():
        idx = np.flatnonzero(held)
        ref = inv_T(T_rh[idx[0]]) @ T_cube[idx[0]]
        inhand = ref
        ok = []
        for i in idx:
            rel = inv_T(T_rh[i]) @ T_cube[i]
            dp = np.linalg.norm(rel[:3, 3] - ref[:3, 3])
            dr = rot_angle_deg(ref[:3, :3].T @ rel[:3, :3])
            ok.append(dp < HOLD_POS_TOL_M and dr < HOLD_ROT_TOL_DEG)
        ok = np.array(ok)
        held_frac = float(ok.mean())
        first_slip = int(idx[np.argmin(ok)]) if not ok.all() else -1
    # penetrations
    cube_base = max(cube_base_penetration(inv_T(T_base[i]) @ T_cube[i], half, geom["base_planes"],
                                          geom["base_verts"]) for i in range(0, n, stride))
    hand_cube, hand_base, hand_table = 0.0, 0.0, 0.0
    names = [str(x) for x in log["link_names"]]
    for i in range(0, n, stride):
        for j, ln in enumerate(names):
            V = geom["links"].get(ln)
            if V is None:
                continue
            Tl = log["T_links"][i, j]
            P = (Tl[:3, :3] @ V.T).T + Tl[:3, 3]
            hand_cube = max(hand_cube, float(np.maximum(0, -box_sdf(P, T_cube[i], half)).max()))
            Pb = (P - T_base[i][:3, 3]) @ T_base[i][:3, :3]
            for planes in geom["base_planes"]:
                hand_base = max(hand_base, float(hull_depth(Pb, planes).max()))
            hand_table = max(hand_table, float(np.maximum(0, table_top_z - P[:, 2]).max()))
    # per-finger contact fraction while the cube should be held: a finger is "in contact" when any hull vertex
    # of its links is within FINGER_CONTACT_M of the cube box
    finger_frac = {}
    idx_h = np.flatnonzero(log["expect_held"].astype(bool))
    for finger, links in FINGERS.items():
        js = [names.index(l) for l in links if l in names and l in geom["links"]]
        if not js or not len(idx_h):
            continue
        hit = 0
        for i in idx_h:
            dmin = min(float(box_sdf((log["T_links"][i, j][:3, :3] @ geom["links"][names[j]].T).T
                                     + log["T_links"][i, j][:3, 3], T_cube[i], half).min()) for j in js)
            hit += dmin < FINGER_CONTACT_M
        finger_frac[finger] = hit / len(idx_h)
    base_disp = float(np.linalg.norm(T_base[-1][:3, 3] - T_base[0][:3, 3]))
    base_rot = rot_angle_deg(T_base[0][:3, :3].T @ T_base[-1][:3, :3])
    track = None
    if "q_actual" in log and "q_target" in log:
        err = np.degrees(np.abs(log["q_actual"] - log["q_target"]))
        track = dict(rmse_deg=float(np.sqrt((err ** 2).mean())), max_deg=float(err.max()))
    cube_z = T_cube[:, 2, 3]
    return dict(
        seated=bool(seated_now[-1]),
        seat_final=dict(pos_mm=pos_f * 1000, rot_deg=rot_f, symmetry=sym_f,
                        tolerance=dict(pos_mm=SEAT_POS_TOL_M * 1000, rot_deg=SEAT_ROT_TOL_DEG)),
        seated_from_step=first_seated,
        seated_stays=bool(first_seated >= 0 and seated_now[first_seated:].all()),
        grasp_held_fraction=held_frac, first_slip_step=first_slip,
        finger_contact_fraction=finger_frac, finger_contact_threshold_mm=FINGER_CONTACT_M * 1000,
        hold_tolerance=dict(pos_mm=HOLD_POS_TOL_M * 1000, rot_deg=HOLD_ROT_TOL_DEG),
        inhand_T_hand_cube_measured=inhand.tolist() if inhand is not None else None,
        max_penetration_mm=dict(cube_base=cube_base * 1000, hand_cube=hand_cube * 1000,
                                hand_base=hand_base * 1000, hand_table=hand_table * 1000),
        cube_dropped_below_table=bool(cube_z.min() < table_top_z - 0.01),
        base_displacement=dict(mm=base_disp * 1000, deg=base_rot),
        joint_tracking=track, steps=int(n),
    )
