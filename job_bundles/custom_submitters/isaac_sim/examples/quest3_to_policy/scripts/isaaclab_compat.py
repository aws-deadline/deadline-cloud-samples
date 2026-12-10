# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""Isaac Lab 3.0 helpers for the pipeline's Isaac Lab scripts. Import after AppLauncher has started Kit.

* Quaternions: Isaac Lab 3.0 config ``rot`` fields, asset data and write methods use (x, y, z, w)
  (docs/source/isaaclab/migrating.rst, "Quaternion Format"). The scripts compute wxyz and convert at the
  Isaac Lab boundary with ``quat`` (wxyz -> xyzw) and ``pose_wxyz`` (Isaac Lab pose -> [pos, wxyz]).
* Data access: asset and sensor ``.data.*`` properties return ``ProxyArray`` ("ProxyArray Backend for Asset and
  Sensor Data"). ``tensor`` returns the torch view explicitly instead of relying on the deprecation bridge, which
  is scheduled for removal.
* Rendering: the RTX anti-aliasing mode is on the camera's ``renderer_cfg.global_settings``
  (isaaclab_physx.renderers.IsaacRtxRendererGlobalSettingsCfg).
"""

from __future__ import annotations


def quat(wxyz):
    """A (w, x, y, z) quaternion as the (x, y, z, w) tuple Isaac Lab's configs and write methods expect."""
    w, x, y, z = (float(v) for v in wxyz)
    return (x, y, z, w)


def pose_wxyz(pose):
    """A (..., 7) numpy pose from Isaac Lab ([pos, xyzw]) as [pos, wxyz]."""
    import numpy as np

    p = np.asarray(pose)
    return np.concatenate([p[..., :3], p[..., 6:7], p[..., 3:6]], axis=-1)


def tensor(x):
    """The torch tensor behind an Isaac Lab data property (ProxyArray), or ``x`` if it already is one."""
    return x.torch if isinstance(getattr(type(x), "torch", None), property) else x


def set_render_settings(env_cfg, mode, cameras=()):
    """Set the RTX anti-aliasing mode and the rest of the Isaac Lab 2.3 render look per camera. Returns where, for the log.

    FXAA, TAA, and Off become DLAA (see below).

    Isaac Lab 2.3's isaaclab.python.headless.rendering.kit turned off global illumination, reflections,
    translucency, ambient occlusion, and cached ray tracing, and used DLSS performance mode. Isaac Lab 3.0's
    turns them all on (and DLSS quality), which at 1 direct-lighting sample per pixel renders the ego camera
    noticeably brighter and speckled. So they are set back per camera through IsaacRtxRendererGlobalSettingsCfg
    (these are process-global RTX settings).
    """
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
    """The Isaac Lab 2.x default ground plane: the Isaac Sim grid environment tinted black.

    Isaac Lab 3.0 changed GroundPlaneCfg's default to an untinted checker plane
    (Environments/Grid/default_ground_plane_checker_v1), which changes what the ego camera sees.
    """
    from isaaclab.sim.spawners.from_files.from_files_cfg import GroundPlaneCfg
    from isaaclab.utils.assets import ISAAC_NUCLEUS_DIR

    return GroundPlaneCfg(usd_path=f"{ISAAC_NUCLEUS_DIR}/Environments/Grid/default_environment.usd", color=(0.0, 0.0, 0.0))


def set_default_root_pose(asset, pos, quat_wxyz):
    """Set a single-instance rigid object's default root pose (local env frame) and zero its default velocity.

    ``default_root_state`` is a computed, read-only copy, and the ``default_root_pose`` setter raises once the
    scene is primed, so this writes through the ``default_root_pose`` / ``default_root_vel`` torch views in place.
    """
    import torch

    data = asset.data
    p = tensor(data.default_root_pose)
    p[0, :3] = torch.as_tensor(pos, dtype=p.dtype, device=p.device)
    p[0, 3:7] = torch.as_tensor(quat(quat_wxyz), dtype=p.dtype, device=p.device)
    tensor(data.default_root_vel)[0] = 0.0
