# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""Convert NVIDIA's GR1T2_fourier_hand_6dof.usd (the asset Isaac Lab's GR1T2 tasks spawn) to a URDF.

Isaac Lab builds its Pink IK URDF at runtime with Isaac Sim's USD->URDF exporter, which needs Isaac Sim. This
script reproduces the kinematics from the same USD with plain pxr so the retarget runs without Isaac Sim:

- link names follow the exporter: ``GR1T2_fourier_hand_6dof_<link>``, plus a world link ``base_link`` attached
  by ``FixedJoint`` (the USD's fixed root joint), so Isaac Lab's Pink frame names work unchanged;
- each revolute joint: origin = body0 * localPose0, child frame = joint frame (localPose1 must be identity,
  checked), axis from ``physics:axis``, limits converted from degrees;
- PhysX mimic joints (finger intermediates, thumb distal) become URDF ``<mimic>`` with
  multiplier = -gearing, offset = -offset (PhysX: q + gearing * q_ref + offset = 0);
- each link's PhysX collision shapes (convex hulls of the authored meshes, plus cylinders) are exported in the
  link frame as STL hulls, for clearance checks and the MuJoCo sanity model.

The forward kinematics are cross-checked against the USD's authored link poses (error printed).

Usage: python scripts/retarget_usd_to_urdf.py <GR1T2_fourier_hand_6dof.usd> <out_dir>
"""

import os
import sys
import xml.etree.ElementTree as ET

import numpy as np
import trimesh
from pxr import Usd, UsdGeom, UsdPhysics
from scipy.spatial.transform import Rotation as R

PREFIX = "GR1T2_fourier_hand_6dof_"
AXIS = {"X": (1, 0, 0), "Y": (0, 1, 0), "Z": (0, 0, 1)}


def mat(pos, quat_wxyz):
    T = np.eye(4)
    q = quat_wxyz
    T[:3, :3] = R.from_quat([q.imaginary[0], q.imaginary[1], q.imaginary[2], q.real]).as_matrix()
    T[:3, 3] = [pos[0], pos[1], pos[2]]
    return T


def world(xc, prim):
    return np.array(xc.GetLocalToWorldTransform(prim)).T


def rpy(T):
    return R.from_matrix(T[:3, :3]).as_euler("xyz")


def fmt(v):
    return " ".join(f"{x:.9g}" for x in v)


def main(usd_path, out_dir):
    os.makedirs(os.path.join(out_dir, "meshes"), exist_ok=True)
    stage = Usd.Stage.Open(usd_path)
    root = stage.GetDefaultPrim()
    xc = UsdGeom.XformCache()
    links = {p.GetName(): p for p in root.GetChildren() if p.HasAPI(UsdPhysics.RigidBodyAPI)}
    robot = ET.Element("robot", name=root.GetName())
    ET.SubElement(robot, "link", name="base_link")

    # links + collision hulls
    hull_count = 0
    for name, prim in links.items():
        link = ET.SubElement(robot, "link", name=PREFIX + name)
        mass = UsdPhysics.MassAPI(prim).GetMassAttr().Get() if prim.HasAPI(UsdPhysics.MassAPI) else None
        inertial = ET.SubElement(link, "inertial")
        ET.SubElement(inertial, "mass", value=f"{(mass or 0.01):.6g}")
        ET.SubElement(inertial, "inertia", ixx="1e-4", iyy="1e-4", izz="1e-4", ixy="0", ixz="0", iyz="0")
        Tl_inv = np.linalg.inv(world(xc, prim))
        verts = []
        for d in Usd.PrimRange(prim, Usd.TraverseInstanceProxies()):
            if not d.HasAPI(UsdPhysics.CollisionAPI):
                continue
            Tm = Tl_inv @ world(xc, d)
            if d.IsA(UsdGeom.Mesh):
                pts = np.array(UsdGeom.Mesh(d).GetPointsAttr().Get(), float)
            elif d.IsA(UsdGeom.Cylinder):
                c = UsdGeom.Cylinder(d)
                r, h, ax = c.GetRadiusAttr().Get(), c.GetHeightAttr().Get(), c.GetAxisAttr().Get()
                cyl = trimesh.creation.cylinder(radius=r, height=h, sections=24)
                if ax == "X":
                    cyl.apply_transform(trimesh.transformations.rotation_matrix(np.pi / 2, [0, 1, 0]))
                elif ax == "Y":
                    cyl.apply_transform(trimesh.transformations.rotation_matrix(np.pi / 2, [1, 0, 0]))
                pts = cyl.vertices
            else:
                continue
            verts.append((Tm[:3, :3] @ pts.T).T + Tm[:3, 3])
        if verts:
            hull = trimesh.Trimesh(np.vstack(verts)).convex_hull
            fn = f"meshes/{name}_collision.stl"
            hull.export(os.path.join(out_dir, fn))
            hull_count += 1
            for tag in ("collision", "visual"):
                g = ET.SubElement(ET.SubElement(link, tag), "geometry")
                ET.SubElement(g, "mesh", filename=fn)

    # joints
    worst = 0.0
    for p in Usd.PrimRange(root):
        if not p.IsA(UsdPhysics.Joint):
            continue
        j = UsdPhysics.Joint(p)
        b0 = j.GetBody0Rel().GetTargets()
        b1 = j.GetBody1Rel().GetTargets()
        T0 = mat(j.GetLocalPos0Attr().Get(), j.GetLocalRot0Attr().Get())
        T1 = mat(j.GetLocalPos1Attr().Get(), j.GetLocalRot1Attr().Get())
        child = PREFIX + b1[0].name
        if p.IsA(UsdPhysics.FixedJoint) and not b0:
            e = ET.SubElement(robot, "joint", name=p.GetName(), type="fixed")
            ET.SubElement(e, "origin", xyz="0 0 0", rpy="0 0 0")
            ET.SubElement(e, "parent", link="base_link")
            ET.SubElement(e, "child", link=child)
            continue
        assert p.IsA(UsdPhysics.RevoluteJoint), p.GetPath()
        assert np.allclose(T1, np.eye(4), atol=1e-6), f"{p.GetName()}: localPose1 not identity"
        # cross-check: body0_world * T0 == body1_world * T1 (USD authored at q = 0)
        W0 = world(xc, stage.GetPrimAtPath(b0[0]))
        W1 = world(xc, stage.GetPrimAtPath(b1[0]))
        worst = max(worst, np.abs(W0 @ T0 - W1 @ T1)[:3, 3].max())
        rj = UsdPhysics.RevoluteJoint(p)
        e = ET.SubElement(robot, "joint", name=p.GetName(), type="revolute")
        ET.SubElement(e, "origin", xyz=fmt(T0[:3, 3]), rpy=fmt(rpy(T0)))
        ET.SubElement(e, "parent", link=PREFIX + b0[0].name)
        ET.SubElement(e, "child", link=child)
        ET.SubElement(e, "axis", xyz=fmt(AXIS[rj.GetAxisAttr().Get()]))
        lo, hi = np.radians(rj.GetLowerLimitAttr().Get()), np.radians(rj.GetUpperLimitAttr().Get())
        mf = p.GetAttribute("drive:angular:physics:maxForce").Get() if p.HasAttribute(
            "drive:angular:physics:maxForce") else 100.0
        ET.SubElement(e, "limit", lower=f"{lo:.9g}", upper=f"{hi:.9g}",
                      effort=f"{min(float(mf), 1e4):.6g}", velocity="10")
        for ax in ("rotX", "rotY", "rotZ"):
            ref = p.GetRelationship(f"physxMimicJoint:{ax}:referenceJoint")
            if ref and ref.GetTargets():
                gear = p.GetAttribute(f"physxMimicJoint:{ax}:gearing").Get()
                off = p.GetAttribute(f"physxMimicJoint:{ax}:offset").Get() or 0.0
                ET.SubElement(e, "mimic", joint=ref.GetTargets()[0].name,
                              multiplier=f"{-gear:.9g}", offset=f"{-off:.9g}")
    ET.indent(robot)
    out = os.path.join(out_dir, root.GetName() + ".urdf")
    ET.ElementTree(robot).write(out, xml_declaration=True, encoding="utf-8")
    print(f"wrote {out}: {len(links)} links, {hull_count} collision hulls, "
          f"max joint-frame mismatch vs USD {worst * 1000:.4f} mm")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
