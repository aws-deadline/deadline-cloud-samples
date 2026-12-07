#!/usr/bin/env python3
"""Scene construction for the Replicator SDG sample.

Two sources:

``primitives`` (default)
    Built entirely from ``rep.create.*`` primitives and lights. It references no
    NVIDIA-authored asset, so nothing in the scene falls under NVIDIA's content
    terms.

``usd``
    A stage the submitter supplies through job attachments, referenced into the
    Replicator scene.

Static prims, lights and the camera are created first and the randomizers
separately, through the function :func:`build_scene` returns, so the caller can
warm up the renderer before any randomizer exists. All randomizers run on one
custom event that the caller sends before each frame.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

SEMANTIC_CLASSES = ("cube", "sphere", "cylinder", "cone", "torus")

#: Sent once per captured frame. An explicit event, rather than
#: rep.trigger.on_frame with run_until_complete, because on Isaac Sim 6.2 the
#: on_frame randomizers applied only before the first capture.
RANDOMIZE_EVENT = "randomize"


def _lights(rep):
    """A dome and a distant light, created once. build_scene re-aims the distant light per frame."""
    # The dome's intensity is fixed: it is typed `int` in this USD schema, and
    # Replicator hands a randomized value to it as a TfPyObjWrapper, which logs a
    # type-mismatch error every frame.
    rep.create.light(light_type="Dome", intensity=750)
    return rep.create.light(light_type="Distant", intensity=2500, rotation=(-45, 0, 0))


def _primitives_scene(rep, object_count: int):
    """Labeled primitives in one group, plus a function that randomizes the group."""
    # A matte backdrop so segmentation has an unambiguous background class.
    rep.create.plane(scale=(12, 12, 1), position=(0, 0, 0), semantics=[("class", "floor")])

    factories = {
        "cube": rep.create.cube,
        "sphere": rep.create.sphere,
        "cylinder": rep.create.cylinder,
        "cone": rep.create.cone,
        "torus": rep.create.torus,
    }
    shapes = []
    for i in range(object_count):
        kind = SEMANTIC_CLASSES[i % len(SEMANTIC_CLASSES)]
        shapes.append(factories[kind](
            position=(0.0, 0.0, 0.5), scale=0.3, semantics=[("class", kind)]
        ))
    group = rep.create.group(shapes)

    def randomize() -> None:
        # Pose and color are re-rolled per frame. Positions stay inside the
        # region the camera is aimed at, so every frame labels some shapes.
        with group:
            rep.modify.pose(
                position=rep.distribution.uniform((-1.0, -1.0, 0.15), (1.0, 1.0, 0.8)),
                rotation=rep.distribution.uniform((0, 0, 0), (360, 360, 360)),
                scale=rep.distribution.uniform(0.2, 0.4),
            )
            rep.randomizer.color(
                colors=rep.distribution.uniform((0.0, 0.0, 0.0), (1.0, 1.0, 1.0))
            )

    return randomize


def _assert_references_resolve(scene_usd: Path) -> None:
    """Refuse to render a stage whose references do not resolve.

    This guard is the whole reason the ``usd`` source is safe to automate. USD
    opens a stage with dangling references without error: the referencing prims
    exist locally, so a prim count still passes, the renderer still runs, and
    the job writes a dataset of empty frames and reports SUCCEEDED. Job
    attachments makes that easy to hit, because it only uploads what the
    submitter declared and relocates everything it does upload -- so a layer the
    closure missed, or a reference authored relative to the wrong directory,
    dangles on the worker while resolving fine on the workstation.

    ``ComputeAllDependencies`` returns the unresolved paths separately, which is
    exactly the signal needed. Fail here, where the message names the missing
    file, rather than after N shards of rendering nothing.
    """
    try:
        from pxr import UsdUtils
    except ImportError:  # pragma: no cover - pxr is always present inside Kit
        print("[sdg] WARNING: pxr unavailable, skipping reference check")
        return

    _layers, _assets, unresolved = UsdUtils.ComputeAllDependencies(str(scene_usd))
    if unresolved:
        raise SystemExit(
            f"scene-usd={scene_usd} has {len(unresolved)} unresolved "
            f"reference(s):\n  " + "\n  ".join(str(u) for u in unresolved) + "\n"
            "The stage would open and render empty frames. Include every "
            "dependency in asset_references.yaml, or point the missing layers at "
            "ISAACSIM_ASSET_ROOT. Note that omniverse:// paths never "
            "resolve on a worker -- there is no Nucleus."
        )


def stage_sha256(scene_usd: Path) -> str:
    """SHA-256 of the stage file's bytes.

    Shared with the submitter: whatever produces ``SceneUsdSha256`` must use this
    same definition, which is why it is a module-level public function rather
    than inlined into the check below.
    """
    digest = hashlib.sha256()
    with open(scene_usd, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _assert_stage_hash(scene_usd: Path, expected: str) -> None:
    """Prove the worker is rendering the stage the submitter meant to send.

    Job attachments already guarantees the bytes survive the round trip -- its
    content-addressed store would not resolve a corrupted file. What this adds is
    *provenance*, and it exists because of how a submitter has to capture an open
    stage.

    The file on disk is not what the user is looking at. Unsaved edits sit in a
    dirty root layer, and Kit routes a great deal of interaction into the session
    layer, which is never saved with the stage at all. So a submitter must export
    a flattened snapshot of the composed stage rather than sending the path of the
    file the user opened. ``Usd.Stage.Flatten`` captures both (verified: an
    unsaved size edit and a session-layer-only transform both survive the
    flatten). This check is what makes that export verifiable instead of merely
    intended -- the submitter records the hash of what it exported, and the worker
    refuses anything else.

    SCOPE, stated precisely: this covers the stage description only. It does not
    hash the external closure -- textures, MDL, referenced layers -- because those
    legitimately resolve to different paths on a worker than on a workstation, and
    assets under ISAACSIM_ASSET_ROOT are *meant* to resolve locally rather than
    travel with the job. Absent dependencies are caught by
    :func:`_assert_references_resolve` instead.

    Optional by design: an empty expected value skips the check, so hand-built
    submissions and the primitives source are unaffected.
    """
    if not expected:
        return

    expected = expected.strip().lower()
    if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
        raise SystemExit(
            f"scene-usd-sha256 is not a SHA-256 hex digest: {expected!r}. "
            "Expected 64 hex characters, or an empty value to skip the check."
        )

    actual = stage_sha256(scene_usd)
    if actual != expected:
        raise SystemExit(
            f"scene-usd hash mismatch for {scene_usd.name}.\n"
            f"  expected {expected}\n"
            f"  actual   {actual}\n"
            "The worker is not rendering the stage the submitter exported. Most "
            "likely the stage was edited or re-exported after the hash was taken, "
            "so resubmit from the current scene. Refusing rather than rendering a "
            "dataset that misrepresents its own provenance."
        )
    print(f"[sdg] stage hash verified: {actual[:16]}...")


def _has_semantics(scene_usd: Path) -> bool:
    """True when the stage already labels geometry for Replicator's annotators."""
    try:
        from pxr import Usd
    except ImportError:  # pragma: no cover
        return False

    stage = Usd.Stage.Open(str(scene_usd))
    if stage is None:
        raise SystemExit(f"scene-usd={scene_usd} will not open as a USD stage")
    for prim in stage.Traverse():
        # Both the modern UsdSemantics labels and the older Semantics schema
        # satisfy the annotators; checking applied schema names covers both
        # without importing a schema module that may not exist in every build.
        if any("semantic" in s.lower() for s in prim.GetAppliedSchemas()):
            return True
    return False


def _usd_scene(
    rep, scene_usd: str, semantic_class: str, expected_sha256: str = ""
):
    """Reference a submitted stage into the Replicator scene.

    Referenced rather than opened. Opening it as *the* stage would mean
    authoring this sample's camera, lights and randomization graph into someone
    else's stage and inheriting whatever it already defines; referencing keeps
    the two separate and keeps the camera orbit and lighting randomization in
    ``build_scene`` applying unchanged.
    """
    if not scene_usd:
        raise SystemExit(
            "scene-source=usd requires --scene-usd. Set the SceneUsd job "
            "parameter to the stage you want rendered."
        )

    path = Path(scene_usd)
    if not path.is_file():
        raise SystemExit(
            f"scene-usd={path} not found on the worker. It is a dataFlow: IN "
            "PATH parameter, so job attachments should have delivered it -- "
            "check that it was declared in asset_references.yaml."
        )

    _assert_stage_hash(path, expected_sha256)
    _assert_references_resolve(path)

    if _has_semantics(path):
        print(f"[sdg] {path.name} carries its own semantics, leaving them alone")
        prop = rep.create.from_usd(str(path))
    else:
        print(
            f"[sdg] {path.name} declares no semantics, labeling it "
            f"class={semantic_class!r} so the annotators emit labels"
        )
        prop = rep.create.from_usd(str(path), semantics=[("class", semantic_class)])

    def randomize() -> None:
        # Pose only. Materials are left untouched: this is the submitter's own
        # asset, and recoloring it would corrupt the thing they asked to render.
        with prop:
            rep.modify.pose(
                position=rep.distribution.uniform((-0.3, -0.3, 0.0), (0.3, 0.3, 0.1)),
                rotation=rep.distribution.uniform((0, 0, -180), (0, 0, 180)),
            )

    return randomize


def build_scene(
    rep,
    scene_source: str,
    object_count: int,
    scene_usd: str = "",
    scene_usd_class: str = "asset",
    scene_usd_sha256: str = "",
):
    """Create the static scene, lights and camera.

    Returns ``(camera, add_randomizers)``. Call ``add_randomizers()`` after the
    renderer has warmed up and before capturing. It registers the scene, light
    and camera randomizers on the custom event ``RANDOMIZE_EVENT``, which the
    caller sends once before each captured frame.
    """
    if scene_source == "primitives":
        randomize_scene = _primitives_scene(rep, object_count)
    elif scene_source == "usd":
        randomize_scene = _usd_scene(rep, scene_usd, scene_usd_class, scene_usd_sha256)
    else:
        raise SystemExit(f"Unknown scene source: {scene_source}")

    distant = _lights(rep)
    camera = rep.create.camera(
        focal_length=24.0, position=(3.0, 3.0, 2.5), look_at=(0.0, 0.0, 0.4), name="SdgCam"
    )

    def add_randomizers() -> None:
        with rep.trigger.on_custom_event(event_name=RANDOMIZE_EVENT):
            randomize_scene()
            with distant:
                rep.modify.pose(rotation=rep.distribution.uniform((-70, -180, 0), (-20, 180, 0)))
            # Orbit the camera, always aimed at the shapes: viewpoint variation is
            # the cheapest and most effective axis of randomization.
            with camera:
                rep.modify.pose(
                    position=rep.distribution.uniform((-3.5, -3.5, 1.8), (3.5, 3.5, 3.5)),
                    look_at=(0.0, 0.0, 0.4),
                )

    return camera, add_randomizers
