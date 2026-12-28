# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""MuJoCo model of GR1T2 (built from the URDF retarget_usd_to_urdf.py derives from NVIDIA's GR1T2 USD, so same kinematics and the same convex
collision hulls PhysX uses) plus the trophy. retarget_clips.py uses it only for hull distances, never to simulate:
MuJoCo contact differs from PhysX, and the drive gains here are hand-tuned (not the USD's).
"""

from __future__ import annotations

import os
import sys
import xml.etree.ElementTree as ET

import numpy as np
from scipy.spatial.transform import Rotation as R

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import retarget_common as C  # noqa: E402


def _quat(rpy):
    x, y, z, w = R.from_euler("xyz", rpy).as_quat()
    return f"{w:.9g} {x:.9g} {y:.9g} {z:.9g}"


def build_xml():
    """The full robot, fixed at its Isaac Lab world pose, with the trophy base and the seated cube."""
    u = ET.parse(C.URDF).getroot()
    joints = {j.get("name"): j for j in u.iter("joint")}
    children = {}
    for j in joints.values():
        children.setdefault(j.find("parent").get("link"), []).append(j)
    links = {l.get("name"): l for l in u.iter("link")}

    meshes, actuators, equalities = [], [], []
    used_meshes = set()

    def body(link_name, indent):
        out = []
        l = links[link_name]
        mesh = l.find("collision/geometry/mesh")
        if mesh is not None:
            mname = link_name.replace(C.PREFIX, "")
            if mname not in used_meshes:
                used_meshes.add(mname)
                meshes.append(f'<mesh name="{mname}" file="{os.path.join(C.MESH_DIR, mesh.get("filename"))}"/>')
            grp = "1" if ("_hand_" in link_name or link_name[len(C.PREFIX):][:2] in ("L_", "R_")) else "2"
            out.append(f'{indent}<geom type="mesh" mesh="{mname}" class="robot" group="{grp}"/>')
        mass = float(l.find("inertial/mass").get("value")) if l.find("inertial/mass") is not None else 0.05
        out.append(f'{indent}<inertial pos="0 0 0" mass="{max(mass, 0.01):.4g}" diaginertia="1e-4 1e-4 1e-4"/>')
        for j in children.get(link_name, []):
            o = j.find("origin")
            xyz = o.get("xyz") if o is not None else "0 0 0"
            rpy = [float(v) for v in (o.get("rpy") if o is not None else "0 0 0").split()]
            child = j.find("child").get("link")
            out.append(f'{indent}<body name="{child}" pos="{xyz}" quat="{_quat(rpy)}">')
            if j.get("type") == "revolute":
                lim = j.find("limit")
                name = j.get("name")
                out.append(f'{indent}  <joint name="{name}" axis="{j.find("axis").get("xyz")}" '
                           f'range="{lim.get("lower")} {lim.get("upper")}" limited="true" armature="0.01" '
                           f'damping="{0.5 if name[:2] in ("L_", "R_") else 5.0}"/>')
                m = j.find("mimic")
                if m is not None:
                    equalities.append(f'<joint joint1="{name}" joint2="{m.get("joint")}" '
                                      f'polycoef="0 {m.get("multiplier")} 0 0 0" solref="0.005 1"/>')
                else:
                    kp = 60.0 if name[:2] in ("L_", "R_") else 2000.0
                    actuators.append(f'<position name="{name}" joint="{name}" kp="{kp}" '
                                     f'kv="{0.1 * np.sqrt(kp):.3g}" ctrlrange="{lim.get("lower")} {lim.get("upper")}" '
                                     f'forcerange="-{60 if name[:2] in ("L_", "R_") else 300} '
                                     f'{60 if name[:2] in ("L_", "R_") else 300}"/>')
            out += body(child, indent + "  ")
            out.append(f"{indent}</body>")
        return out

    Tw = C.T_world_robot()
    q = C.mat_to_quat_wxyz(Tw[:3, :3])
    robot = [f'<body name="robot" pos="{" ".join(map(str, Tw[:3, 3]))}" quat="{" ".join(map(str, q))}">']
    robot += body("base_link", "  ") + ["</body>"]

    # trophy
    Tws = C.T_world_sheet()
    bq = " ".join(map(str, C.mat_to_quat_wxyz(Tws[:3, :3])))
    hulls = C.REST["collision_hulls"]
    for i, f in enumerate(hulls):
        meshes.append(f'<mesh name="socket{i}" file="{os.path.join(C.TROPHY, f)}"/>')
    base_geoms = "".join(f'<geom type="mesh" mesh="socket{i}" class="trophy" rgba=".2 .2 .25 1"/>'
                         for i in range(len(hulls)))
    base_mass = 0.098
    base = (f'<body name="trophy_base" pos="{Tws[0, 3]} {Tws[1, 3]} {Tws[2, 3] + C.BASE_DROP_M}" quat="{bq}">'
            f'<freejoint name="base_free"/><inertial pos="0 0 0.02" mass="{base_mass}" '
            f'diaginertia="8e-5 8e-5 1.2e-4"/>{base_geoms}</body>')
    cube_T_world = Tws @ C.T_REST_BASE_CUBE
    cq = C.mat_to_quat_wxyz(cube_T_world[:3, :3])
    h = C.CUBE_HALF
    cube = (f'<body name="cube" pos="{" ".join(map(str, cube_T_world[:3, 3]))}" quat="{" ".join(map(str, cq))}">'
            f'<freejoint name="cube_free"/><geom type="box" size="{h} {h} {h}" mass="0.037" class="trophy" '
            f'rgba="1 .6 .1 1"/></body>')
    return f"""<mujoco model="gr1t2_trophy_check">
  <compiler angle="radian" autolimits="true"/>
  <option timestep="0.002" cone="elliptic" impratio="10" gravity="0 0 -9.81"/>
  <size memory="200M"/>
  <visual><global offwidth="1280" offheight="960"/></visual>
  <default>
    <default class="robot"><geom friction="1.0 0.01 0.001" condim="4" solref="0.004 1" rgba=".75 .75 .8 1"/></default>
    <default class="trophy"><geom friction="0.6 0.01 0.001" condim="4" solref="0.004 1"/></default>
  </default>
  <asset>{"".join(meshes)}</asset>
  <worldbody>
    <light pos="0 0 3" dir="0 0 -1" diffuse=".8 .8 .8"/>
    <geom name="floor" type="plane" size="3 3 .1" rgba=".3 .3 .3 1"/>
    {base}
    {cube}
    {chr(10).join(robot)}
  </worldbody>
  <equality>{"".join(equalities)}</equality>
  <actuator>{"".join(actuators)}</actuator>
</mujoco>"""
