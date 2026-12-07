#!/usr/bin/env python3
"""Headless Isaac Sim Replicator synthetic data generation for one Deadline Cloud task.

One invocation produces one shard of a larger dataset: `--frames` frames,
deterministically seeded from `--seed`. Run it with the `python` of the isaacsim
conda package, which the queue's conda queue environment puts on PATH.

The renderer is warmed up before any randomizer exists. omni.replicator.core's
orchestrator waits for the renderer only while a stage ASSETS_LOADING event is
pending, and a procedural scene may never send one. Without the warm-up, every
trigger and capture fires before the first render (a cold worker spends ~300 s
compiling RTX shaders), so only the first capture is written and every later
one repeats it or is dropped. After the warm-up, each frame is driven
explicitly: send the randomize event, then take one orchestrator step.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import shutil
import sys
import time
from pathlib import Path
from typing import NoReturn

ANNOTATOR_CHOICES = (
    "rgb",
    "bounding_box_2d_tight",
    "bounding_box_2d_loose",
    "bounding_box_3d",
    "semantic_segmentation",
    "instance_segmentation",
    "instance_id_segmentation",
    "distance_to_camera",
    "distance_to_image_plane",
    "normals",
    "camera_params",
)

# SimulationApp's `anti_aliasing` values (/rtx/post/aa/op). Real-Time 2.0, the
# Isaac Sim 6.x camera renderer, denoises only through these two.
ANTI_ALIASING = {"DLSS": 3, "DLAA": 4}

WARM_UP_TIMEOUT_SECONDS = 1200


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output-dir", required=True,
                   help="Shared OutputDir. This script writes under <dir>/sdg/.")
    p.add_argument("--frames", type=int, required=True,
                   help="Frames this shard produces.")
    p.add_argument("--frame-offset", type=int, required=True,
                   help="Global index of this shard's first frame, recorded in the summary.")
    p.add_argument("--seed", type=int, required=True)
    p.add_argument("--shard-label", required=True,
                   help="e.g. sdg01. Used for the shard directory and summary filename.")
    p.add_argument("--width", type=int, default=640)
    p.add_argument("--height", type=int, default=480)
    p.add_argument("--rt-subframes", type=int, default=8,
                   help="Render subframes per capture. Must be >= 2 when "
                        "randomized materials load late, higher to remove ghosting.")
    p.add_argument("--anti-aliasing", default="DLAA", choices=tuple(ANTI_ALIASING))
    p.add_argument("--annotators", default="rgb,bounding_box_2d_tight,semantic_segmentation",
                   help="Comma-separated. See ANNOTATOR_CHOICES.")
    # Keep in step with SceneSource's allowedValues in template.yaml.
    # scripts/tests/test_job_bundle_consistency.py guards the pair.
    p.add_argument("--scene-source", default="primitives", choices=("primitives", "usd"))
    p.add_argument("--scene-usd", default="",
                   help="Stage to reference in. Required for --scene-source usd.")
    p.add_argument("--scene-usd-class", default="asset",
                   help="Semantic class applied when the stage carries none.")
    p.add_argument("--scene-usd-sha256", default="",
                   help="SHA-256 of the stage the submitter exported. Empty skips the check.")
    p.add_argument("--objects", type=int, default=6,
                   help="Randomized foreground objects in the primitives scene.")
    return p.parse_args()


def configure_caches() -> None:
    """Point Omniverse's caches at the fleet persistent volume when one is mounted.

    A cold shader cache costs minutes per worker; a warm one, seconds.
    """
    root = os.environ.get("DEADLINE_PERSISTENT_MOUNT")
    if not root:
        print("[sdg] no persistent volume, the shader cache is per worker")
        return
    cache = Path(root) / "isaacsim-sdg-cache"
    for sub, var in (("ov", "OV_CACHE_DIR"),
                     ("shaders", "__GL_SHADER_DISK_CACHE_PATH"),
                     ("cuda", "CUDA_CACHE_PATH")):
        d = cache / sub
        d.mkdir(parents=True, exist_ok=True)
        os.environ[var] = str(d)
    print(f"[sdg] caches -> {cache}")


def warm_up(simulation_app, rep, camera, resolution) -> float:
    """Render until the renderer delivers a frame, before any randomizer exists.

    An annotator receives data only while the orchestrator schedules a capture,
    so take one orchestrator step, then pump Kit's update loop until the rgb
    annotator returns pixels. Calling rep.orchestrator.step() per frame is not a
    substitute: it also returns before the first render.
    """
    started = time.time()
    render_product = rep.create.render_product(camera, resolution)
    rgb = rep.AnnotatorRegistry.get_annotator("rgb")
    rgb.attach([render_product])
    rep.orchestrator.step(rt_subframes=1)
    while getattr(rgb.get_data(), "size", 0) == 0:
        if time.time() - started > WARM_UP_TIMEOUT_SECONDS:
            raise RuntimeError(f"the renderer produced no frame in {WARM_UP_TIMEOUT_SECONDS}s")
        simulation_app.update()
    rgb.detach()
    rep.orchestrator.wait_until_complete()
    render_product.destroy()
    return time.time() - started


def wait_for_files(simulation_app, shard_dir: Path, frames: int, timeout: float = 120) -> None:
    """BasicWriter writes asynchronously, so give the last frames time to land."""
    expected = [shard_dir / f"rgb_{i:04d}.png" for i in range(frames)]
    deadline = time.time() + timeout
    while time.time() < deadline and not all(p.is_file() for p in expected):
        simulation_app.update()
        time.sleep(1)


def _labels(npy: Path, annotator: str) -> dict:
    path = npy.with_name(npy.name.replace(f"{annotator}_", f"{annotator}_labels_")).with_suffix(".json")
    return json.loads(path.read_text()) if path.is_file() else {}


def describe_frames(np, shard_dir: Path) -> None:
    """Log each frame's labeled 2D boxes and each shape's world position.

    A scene whose randomizers never ran, or whose shapes are out of view, then
    shows up in the task log rather than only as a failed comparison.
    """
    for path in sorted(shard_dir.glob("bounding_box_2d_tight_[0-9]*.npy")):
        labels = _labels(path, "bounding_box_2d_tight")
        boxes = [
            f"{labels.get(str(b['semanticId']), {}).get('class', b['semanticId'])}"
            f"@({b['x_min']},{b['y_min']},{b['x_max']},{b['y_max']})"
            for b in np.load(path)
        ]
        print(f"[sdg] {path.name}: {len(boxes)} boxes {boxes}", flush=True)
    for path in sorted(shard_dir.glob("bounding_box_3d_[0-9]*.npy")):
        labels = _labels(path, "bounding_box_3d")
        # USD transforms are row-major with the translation in the last row.
        positions = [
            f"{labels.get(str(b['semanticId']), {}).get('class', b['semanticId'])}"
            f"@({b['transform'][3][0]:.2f},{b['transform'][3][1]:.2f},{b['transform'][3][2]:.2f})"
            for b in np.load(path)
        ]
        print(f"[sdg] {path.name}: world positions {positions}", flush=True)


def frames_without_shapes(shard_dir: Path) -> list[str]:
    """Name every primitives frame whose 2D boxes label nothing but the floor.

    The camera is aimed at the shapes, so a frame without them means the shapes
    are unlabeled or the randomizers placed them out of view.
    """
    problems = []
    for path in sorted(shard_dir.glob("bounding_box_2d_tight_labels_[0-9]*.json")):
        classes = {v.get("class") for v in json.loads(path.read_text()).values()}
        if not classes - {"floor", "BACKGROUND", "UNLABELLED"}:
            problems.append(f"{path.name} labels no shape, only {sorted(c for c in classes if c)}")
    return problems


def duplicate_frames(shard_dir: Path) -> list[str]:
    """Name every frame whose RGB image or 2D boxes repeat an earlier frame's.

    Each frame is a new randomization, so a repeat means captures wrote the same
    scene state, which is what the warm-up race produces. The boxes are the
    stronger check: DLSS and DLAA are temporal, so two renders of one scene can
    still differ by a few pixels.
    """
    problems = []
    for pattern in ("rgb_*.png", "bounding_box_2d_tight_[0-9]*.npy"):
        seen: dict[str, str] = {}
        for path in sorted(shard_dir.glob(pattern)):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest in seen:
                problems.append(f"{path.name} is identical to {seen[digest]}")
            else:
                seen[digest] = path.name
    return problems


def render(simulation_app, args, annotators, shard_dir: Path) -> dict:
    import carb.settings
    import numpy as np
    import omni.replicator.core as rep

    from sdg_scene import RANDOMIZE_EVENT, build_scene  # bundled alongside this file

    settings = carb.settings.get_settings()
    # isaacsim.core.throttling turns on /app/asyncRendering and never turns it
    # back off, which silently drops captured frames.
    settings.set("/exts/isaacsim.core.throttling/enable_async", False)
    settings.set("/app/asyncRendering", False)
    settings.set("/omni/replicator/captureOnPlay", False)
    settings.set("/omni/replicator/RTSubframes", args.rt_subframes)

    # Seed every RNG the randomizers draw from.
    random.seed(args.seed)
    np.random.seed(args.seed)
    rep.set_global_seed(args.seed)
    rep.orchestrator.set_capture_on_play(False)

    camera, add_randomizers = build_scene(
        rep, args.scene_source, args.objects,
        scene_usd=args.scene_usd, scene_usd_class=args.scene_usd_class,
        scene_usd_sha256=args.scene_usd_sha256,
    )
    warm_up_seconds = warm_up(simulation_app, rep, camera, (args.width, args.height))
    print(f"[sdg] renderer warmed up in {warm_up_seconds:.1f}s", flush=True)
    add_randomizers()
    render_product = rep.create.render_product(camera, (args.width, args.height),
                                               name=args.shard_label)

    writer_kwargs = {"output_dir": str(shard_dir), "frame_padding": 4}
    for name in annotators:
        writer_kwargs[name] = True
    # Always written, for the per-frame world positions in the task log, and
    # removed afterwards unless it was requested.
    writer_kwargs["bounding_box_3d"] = True
    if "semantic_segmentation" in annotators:
        writer_kwargs["colorize_semantic_segmentation"] = True
    if "instance_segmentation" in annotators:
        writer_kwargs["colorize_instance_segmentation"] = True
    writer = rep.WriterRegistry.get("BasicWriter")
    writer.initialize(**writer_kwargs)
    writer.attach([render_product])
    print(f"[sdg] BasicWriter -> {shard_dir} annotators={annotators}", flush=True)

    # Drive each frame explicitly: randomize, then one orchestrator step, which
    # captures through the attached writer. Safe only after warm_up(): before
    # the first render, step() returns early and every capture repeats one scene.
    capture_started = time.time()
    marker_every = max(1, args.frames // 10)
    for i in range(args.frames):
        rep.utils.send_og_event(RANDOMIZE_EVENT)
        rep.orchestrator.step(rt_subframes=args.rt_subframes, delta_time=0.0)
        if (i + 1) % marker_every == 0 or i + 1 == args.frames:
            print(f"openjd_progress: {100.0 * (i + 1) / args.frames:.1f}", flush=True)
    # Drain before detaching: detaching first discards queued writes.
    rep.orchestrator.wait_until_complete()
    rep.BackendDispatch.wait_until_done()
    wait_for_files(simulation_app, shard_dir, args.frames)
    capture_seconds = time.time() - capture_started
    writer.detach()
    try:
        describe_frames(np, shard_dir)
    except Exception as exc:  # noqa: BLE001  (diagnostics only)
        print(f"[sdg] could not describe frames: {exc}", flush=True)
    if "bounding_box_3d" not in annotators:
        for path in shard_dir.glob("bounding_box_3d_*"):
            path.unlink()
    return {"warm_up_seconds": round(warm_up_seconds, 1),
            "capture_seconds": round(capture_seconds, 1)}


def main() -> NoReturn:
    args = parse_args()
    annotators = [a.strip() for a in args.annotators.split(",") if a.strip()]
    unknown = [a for a in annotators if a not in ANNOTATOR_CHOICES]
    if unknown:
        raise SystemExit(f"Unknown annotator(s): {unknown}\nValid: {list(ANNOTATOR_CHOICES)}")
    if "rgb" not in annotators:
        raise SystemExit("Annotators must include rgb: the job counts and compares rgb frames.")

    sdg_dir = Path(args.output_dir) / "sdg"
    sdg_dir.mkdir(parents=True, exist_ok=True)
    # Cleared, not reused. OutputDir is INOUT, so it can carry a previous run's
    # downloaded frames, and mixing them in would corrupt the counts. Only this
    # shard writes here.
    shard_dir = sdg_dir / args.shard_label
    shutil.rmtree(shard_dir, ignore_errors=True)
    shard_dir.mkdir(parents=True)

    configure_caches()
    print(f"[sdg] shard={args.shard_label} frames={args.frames} "
          f"offset={args.frame_offset} seed={args.seed}", flush=True)

    boot_started = time.time()
    from isaacsim import SimulationApp  # must precede omni imports

    simulation_app = SimulationApp({
        "headless": True,
        "width": args.width,
        "height": args.height,
        "anti_aliasing": ANTI_ALIASING[args.anti_aliasing],
        # Kit buffers its own stdout, and os._exit() below would drop it.
        "extra_args": ["--/log/flushStandardStreamOutput=true"],
    })
    boot_seconds = time.time() - boot_started
    print(f"[sdg] kit boot {boot_seconds:.1f}s", flush=True)

    # After Kit starts, an uncaught exception can hang interpreter shutdown and
    # SimulationApp.close() can end the process with status 0, so exit directly.
    timings: dict = {}  # always replaced below; os._exit() in the handler never returns
    try:
        timings = render(simulation_app, args, annotators, shard_dir)
    except (Exception, SystemExit) as exc:  # SystemExit comes from the scene checks
        import traceback
        traceback.print_exc()
        print(f"[sdg] FAIL: {exc}", file=sys.stderr, flush=True)
        sys.stdout.flush()
        os._exit(1)

    written = len(list(shard_dir.glob("rgb_*.png")))
    problems = []
    if written != args.frames:
        problems.append(f"wrote {written} rgb frames, expected {args.frames}")
    problems += duplicate_frames(shard_dir)
    if args.scene_source == "primitives":
        problems += frames_without_shapes(shard_dir)

    summary = {
        "shard": args.shard_label,
        "frames": written,
        "shard_dir": args.shard_label,
        "frame_offset": args.frame_offset,
        "seed": args.seed,
        "scene_source": args.scene_source,
        "resolution": [args.width, args.height],
        "rt_subframes": args.rt_subframes,
        "anti_aliasing": args.anti_aliasing,
        "annotators": annotators,
        "kit_boot_seconds": round(boot_seconds, 1),
        **timings,
        # A cold worker compiles RTX shaders during the warm-up render.
        "shader_cache": "warm" if timings["warm_up_seconds"] < 60 else "cold",
    }
    print(f"[sdg] {json.dumps(summary)}", flush=True)
    if problems:
        print("[sdg] FAIL:\n  " + "\n  ".join(problems), file=sys.stderr, flush=True)
        sys.stdout.flush()
        os._exit(1)
    (sdg_dir / f"{args.shard_label}.json").write_text(json.dumps(summary, indent=2) + "\n")
    sys.stdout.flush()
    sys.stderr.flush()
    # Skip SimulationApp.close(): it can tear the process down with its own exit
    # status. The session ends with the task anyway.
    os._exit(0)


if __name__ == "__main__":
    main()
