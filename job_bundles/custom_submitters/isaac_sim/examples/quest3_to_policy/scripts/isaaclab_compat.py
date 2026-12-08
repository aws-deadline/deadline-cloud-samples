"""Isaac Lab 2.x / 3.x differences that the pipeline's Isaac Lab scripts touch.

Import after AppLauncher has started Kit. Every helper is a no-op on Isaac Lab 2.x, so the scripts keep the
2.x behavior on the current stack and get the 3.0 behavior on Isaac Lab 3.0 + Isaac Sim 6.2.

* Quaternions: Isaac Lab 3.0 switched config ``rot`` fields, asset data and write methods from (w, x, y, z) to
  (x, y, z, w) (docs/source/isaaclab/migrating.rst, "Quaternion Format"). The scripts keep computing wxyz and
  convert at the Isaac Lab boundary with ``quat`` (wxyz -> Isaac Lab order) and ``pose_wxyz`` (Isaac Lab pose
  -> [pos, wxyz]).
* Data access: asset and sensor ``.data.*`` properties return ``ProxyArray`` in 3.0 ("ProxyArray Backend for
  Asset and Sensor Data"). ``tensor`` returns the torch view explicitly instead of relying on the deprecation
  bridge, which is scheduled for removal.
* Rendering: ``SimulationCfg.render`` / ``RenderCfg`` were removed in 3.0; the RTX anti-aliasing mode moved to
  the camera's ``renderer_cfg.global_settings`` (isaaclab_physx.renderers.IsaacRtxRendererGlobalSettingsCfg).
"""

from __future__ import annotations

_XYZW = None


def quat_xyzw():
    """True when this Isaac Lab orders quaternions (x, y, z, w), i.e. Isaac Lab 3.0 and later."""
    global _XYZW
    if _XYZW is None:
        # The default identity of InitialStateCfg.rot is (1, 0, 0, 0) in 2.x and (0, 0, 0, 1) in 3.0.
        from isaaclab.assets import AssetBaseCfg

        _XYZW = float(AssetBaseCfg.InitialStateCfg().rot[3]) == 1.0
    return _XYZW


def quat(wxyz):
    """A (w, x, y, z) quaternion in the order this Isaac Lab's configs and write methods expect."""
    w, x, y, z = (float(v) for v in wxyz)
    return (x, y, z, w) if quat_xyzw() else (w, x, y, z)


def pose_wxyz(pose):
    """A (..., 7) numpy pose from Isaac Lab ([pos, quat] in this Isaac Lab's order) as [pos, wxyz]."""
    import numpy as np

    p = np.asarray(pose)
    if not quat_xyzw():
        return p
    return np.concatenate([p[..., :3], p[..., 6:7], p[..., 3:6]], axis=-1)


def tensor(x):
    """The torch tensor behind an Isaac Lab data property (ProxyArray in 3.0, already a tensor in 2.x)."""
    return x.torch if isinstance(getattr(type(x), "torch", None), property) else x


def set_render_settings(env_cfg, mode, cameras=()):
    """Set the RTX anti-aliasing mode, and on Isaac Lab 3.0 the rest of the 2.x render look. Returns where, for the log.

    On 3.0, FXAA, TAA, and Off become DLAA (see below).

    Isaac Lab 2.3's isaaclab.python.headless.rendering.kit turned off global illumination, reflections,
    translucency, ambient occlusion, and cached ray tracing, and used DLSS performance mode. Isaac Lab 3.0's
    turns them all on (and DLSS quality), which at 1 direct-lighting sample per pixel renders the ego camera
    noticeably brighter and speckled. The policy was trained on 2.x frames, so 3.0 sets them back per camera
    through IsaacRtxRendererGlobalSettingsCfg (these are process-global RTX settings).
    """
    import isaaclab.sim as sim_utils

    if hasattr(env_cfg.sim, "render"):   # Isaac Lab 2.x: SimulationCfg.render
        env_cfg.sim.render = sim_utils.RenderCfg(antialiasing_mode=mode)
        return "sim.render"
    from isaaclab_physx.renderers import IsaacRtxRendererCfg

    n = 0
    for cam in cameras:
        if cam is None:
            continue
        if getattr(cam.renderer_cfg, "global_settings", None) is None:
            cam.renderer_cfg = IsaacRtxRendererCfg()
        g = cam.renderer_cfg.global_settings
        # Isaac Sim 6.x renders cameras with the Real-Time 2.0 (path-traced) mode, which only denoises through a
        # DLSS-family mode: FXAA, TAA, or Off leave 1-sample-per-pixel speckle on every frame. DLAA (no
        # upscaling) matched the 2.x frames' noise level on the trophy replay (high-pass mean 3.70 vs 3.77).
        g.antialiasing_mode = mode if mode in ("DLSS", "DLAA") else "DLAA"
        g.enable_global_illumination = False
        g.enable_reflections = False
        g.enable_translucency = False
        g.enable_ambient_occlusion = False
        g.enable_cached_raytracing = False
        g.dlss_mode = 0
        g.subpixel_mode = 0
        n += 1
    aa = mode if mode in ("DLSS", "DLAA") else f"DLAA (for {mode})"
    return f"renderer_cfg.global_settings (2.x render look, anti-aliasing {aa}) on {n} camera(s)"


def ground_plane_cfg():
    """The 2.x default ground plane: the Isaac Sim grid environment tinted black.

    Isaac Lab 3.0 changed GroundPlaneCfg's default to an untinted checker plane
    (Environments/Grid/default_ground_plane_checker_v1), which changes what the ego camera sees.
    """
    from isaaclab.sim.spawners.from_files.from_files_cfg import GroundPlaneCfg

    if quat_xyzw():   # Isaac Lab 3.0
        from isaaclab.utils.assets import ISAAC_NUCLEUS_DIR

        return GroundPlaneCfg(
            usd_path=isaac_asset(f"{ISAAC_NUCLEUS_DIR}/Environments/Grid/default_environment.usd"), color=(0.0, 0.0, 0.0)
        )
    return GroundPlaneCfg()


def physx_props(spawn, slot, make):
    """The PhysX properties cfg in ``spawn.<slot>`` (e.g. ``articulation_props``), created with ``make()`` if unset.

    Isaac Lab 3.0 asset cfgs can hold a list of per-backend schema fragments in one slot, for example GR1T2's
    ``articulation_props=[PhysxArticulationCfg(...), NewtonArticulationCfg(...)]`` (migrating.rst, "schema
    fragments"); this returns the PhysX one, so callers can set PhysX fields on either version.
    """
    v = getattr(spawn, slot)
    if v is None:
        v = make()
        setattr(spawn, slot, v)
        return v
    if isinstance(v, (list, tuple)):
        for frag in v:
            if type(frag).__name__.startswith("Physx"):
                return frag
        v = list(v) + [make()]
        setattr(spawn, slot, v)
        return v[-1]
    if isinstance(v, dict):
        raise TypeError(f"spawn.{slot} is a per-prim-path mapping; set its PhysX fragment explicitly")
    return v


def material_properties(asset):
    """Per-shape (static friction, dynamic friction, restitution) from the PhysX tensor API, as a torch tensor.

    3.0 renamed ``root_physx_view`` to ``root_view`` (the old name is a deprecated alias) and its
    ``get_material_properties()`` returns a warp array (migrating.rst, ``root_physx_view`` example).
    """
    import torch

    view = getattr(asset, "root_view", None)
    if view is None:
        view = asset.root_physx_view
    m = view.get_material_properties()
    if not isinstance(m, torch.Tensor):
        import warp as wp

        m = wp.to_torch(m)
    return m


def set_default_root_pose(asset, pos, quat_wxyz):
    """Set a single-instance rigid object's default root pose (local env frame) and zero its default velocity.

    Isaac Lab 2.x: write ``data.default_root_state`` (13 values). Isaac Lab 3.0: ``default_root_state`` is a
    computed, read-only copy, and the ``default_root_pose`` setter raises once the scene is primed, so write
    through the ``default_root_pose`` / ``default_root_vel`` torch views in place ((x, y, z, w) quaternion).
    """
    import torch

    data = asset.data
    if quat_xyzw():
        p = tensor(data.default_root_pose)
        p[0, :3] = torch.as_tensor(pos, dtype=p.dtype, device=p.device)
        p[0, 3:7] = torch.as_tensor(quat(quat_wxyz), dtype=p.dtype, device=p.device)
        tensor(data.default_root_vel)[0] = 0.0
        return
    st = data.default_root_state.clone()
    st[0, :3] = torch.as_tensor(pos, dtype=st.dtype, device=st.device)
    st[0, 3:7] = torch.as_tensor(quat_wxyz, dtype=st.dtype, device=st.device)
    st[0, 7:] = 0.0
    data.default_root_state[:] = st


def isaac_asset(path):
    """``path`` with the Isaac Sim asset root version replaced by ``PAI_ISAAC_ASSET_VERSION`` (e.g. 5.1), if set.

    Isaac Lab 3.0 resolves assets under the Isaac Sim 6.2 asset root, whose robot USDs can differ from the 5.1 ones
    the 2.x pipeline used. Setting the variable loads the same relative asset from the older root.
    """
    import os
    import re

    want = os.environ.get("PAI_ISAAC_ASSET_VERSION", "").strip()
    if not want or not isinstance(path, str):
        return path
    return re.sub(r"/Assets/Isaac/[0-9]+\.[0-9]+/", f"/Assets/Isaac/{want}/", path)
