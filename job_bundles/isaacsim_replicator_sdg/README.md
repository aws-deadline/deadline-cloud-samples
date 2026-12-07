# Isaac Sim Replicator synthetic data generation

Domain-randomized synthetic perception data from
[NVIDIA Isaac Sim](https://developer.nvidia.com/isaac/sim)'s
[Replicator](https://docs.isaacsim.omniverse.nvidia.com/latest/replicator_tutorials/index.html),
generated in parallel across AWS Deadline Cloud workers:

```
 ┌──────────────────────────┐
 │      1. Generate         │        ┌──────────────┐
 │  ╭────────────────────╮  │        │  2. Merge    │
 │  │ shard 1  (seed S)  │  │        │  renumber    │
 │  │ shard 2  (seed S+1k)│ │ ─────▶ │  into one    │
 │  │   ...              │  │        │  dataset/    │
 │  │ shard N            │  │        │  + verify    │
 │  ╰────────────────────╯  │        └──────────────┘
 │     N PARALLEL TASKS     │
 └──────────────────────────┘
 └──────── shared OutputDir (job attachment) ────────┘
```

Each Generate task renders its own deterministically seeded slice of the dataset
into its own directory. Merge renumbers every shard's frames into one flat
`sdg/dataset/` with one global frame index, and **fails the job if the dataset
came up short or any two frames are identical**.

## Example output

One run with `SdgFrames=16 SdgShards=2 SdgObjects=8 Width=1280 Height=720` and
the other parameters at their defaults, on two GPU workers in about 10 minutes.

![An RGB frame of eight colored primitives on a gray floor, each outlined by its 2D bounding box and labeled cube, sphere, cylinder, cone, or torus](.readme_images/hero_boxes.jpg)

*One frame with its `bounding_box_2d_tight` boxes and class labels drawn over the RGB image.*

![Eight RGB frames in a grid, each with different object positions, colors, sizes, lighting, and camera angle](.readme_images/randomization_grid.jpg)

*Frames 0-7 of the dataset. Pose, color, scale, light direction, and viewpoint change every frame.*

![The same RGB frame beside its semantic segmentation mask, where each class is a flat color](.readme_images/rgb_and_segmentation.jpg)

*An RGB frame and its `semantic_segmentation` mask, recolored here to match the box colors above (floor in dark gray). The raw mask uses Replicator's palette, listed in `semantic_segmentation_labels_*.json`.*

## Highlights

* Running Isaac Sim 6.2 headless from the `isaacsim` conda package, with no
  container image.
* Sharding one Replicator dataset over many GPU workers with deterministic seeds.
* Warming up the renderer before capturing, so a cold worker does not write the
  same frame over and over.
* Rendering a USD stage you supply through job attachments.

## Prerequisites

1. **A queue with a conda queue environment** that installs the job's
   `CondaPackages` from its `CondaChannels`. The environment the Deadline Cloud
   console creates for a service-managed fleet does, as do the
   [conda queue environment samples](../../queue_environments/). The job sets
   `CondaPackages=isaacsim=6.2` and `CondaChannels=deadline-cloud-v2`. The
   `isaacsim` package is in the **`deadline-cloud-v2`** channel, not the legacy
   `deadline-cloud` channel. It bundles its own CPython and pip dependencies, so
   the environment needs nothing else.
2. **A Linux x86_64 GPU fleet with RT Cores and a 595 driver.** Isaac Sim's RTX
   renderer needs RT Cores, and NVIDIA
   [states](https://docs.isaacsim.omniverse.nvidia.com/latest/installation/requirements.html)
   that A100 and H100 are not supported, even headless. Use `a10g`, `l4`, or
   `l40s` accelerators (g5, g6, or g6e instances). **Set the accelerator runtime
   to `latest` or `grid:r595`.** Isaac Sim 6.2 does not run on `grid:r580`. Give
   workers at least 32 GiB of memory, or 64 GiB for heavy scenes: workers allow
   committing only about half their RAM. The
   [CUDA farm](../../cloudformation/farm_templates/cuda_farm/) template creates a
   suitable farm, queue, and fleet (its fleet uses runtime `latest`).
3. **The Deadline Cloud CLI**, with `deadline config` pointed at that farm and
   queue.
4. **The NVIDIA Omniverse License Agreement.** Read the
   [NVIDIA Omniverse License Agreement](https://docs.isaacsim.omniverse.nvidia.com/6.2.0/common/NVIDIA_Omniverse_License_Agreement.html)
   before setting `AcceptNvidiaOmniverseLicense=true`. The job does not accept it
   for you: with the default `false`, every Generate task fails before Isaac Sim
   starts.

## Run or submit

**A first run, to prove the farm works**, with two frames in one shard:

```bash
deadline bundle submit . \
    -p AcceptNvidiaOmniverseLicense=true \
    -p SdgFrames=2 -p SdgShards=1 -p SdgObjects=3
```

**A real dataset.** 10,000 frames of randomized primitives across 20 shards,
with depth added:

```bash
deadline bundle submit . \
    -p AcceptNvidiaOmniverseLicense=true \
    -p SdgFrames=10000 -p SdgShards=20 -p SdgObjects=12 \
    -p Width=1280 -p Height=720 \
    -p Annotators=rgb,bounding_box_2d_tight,semantic_segmentation,distance_to_camera
```

**Your own scene.** Export a flattened snapshot of the stage open in Isaac Sim,
hash it, and submit both. Run this in Isaac Sim's *Window > Script Editor*, with
the stage open. It must run in the Kit process that holds the stage.

```python
import hashlib, pathlib, tempfile
import omni.usd

stage = omni.usd.get_context().get_stage()
out = pathlib.Path(tempfile.mkdtemp()) / "scene.usda"
stage.Flatten().Export(str(out))        # folds in unsaved and session-layer edits
print(out, hashlib.sha256(out.read_bytes()).hexdigest())
```

Then, from a terminal:

```bash
deadline bundle submit . \
    -p AcceptNvidiaOmniverseLicense=true \
    -p SdgFrames=200 -p SdgShards=4 \
    -p SceneSource=usd \
    -p SceneUsd=/tmp/.../scene.usda \
    -p SceneUsdSha256=<the digest printed above> \
    -p SceneUsdClass=forklift
```

Fetch the results when the job finishes:

```bash
deadline job download-output --job-id <JOB_ID>
```

The CLI writes them to the bundle's `output/` directory, the `OutputDir` default.

### Run locally

On a Linux host with an RTX GPU and a 595 driver, the
[Open Job Description CLI](https://github.com/OpenJobDescription/openjd-cli) runs
one shard inside one of the sample conda queue environments:

```bash
openjd run template.yaml \
    --environment ../../queue_environments/conda_queue_env_inline.yaml \
    --step "1 - Generate" -tp ShardIndex=1 \
    -p AcceptNvidiaOmniverseLicense=true \
    -p CondaPackages=isaacsim=6.2 -p CondaChannels=deadline-cloud-v2 \
    -p SdgFrames=4 -p SdgShards=1
```

## Parameters and outputs

| Parameter | Default | Notes |
|---|---|---|
| `AcceptNvidiaOmniverseLicense` | `false` | Set to `true` to accept the NVIDIA Omniverse License Agreement. The job fails otherwise. |
| `CondaPackages` | `isaacsim=6.2` | Installed by the queue's conda queue environment. |
| `CondaChannels` | `deadline-cloud-v2` | The channel that has `isaacsim`. |
| `SdgFrames` | `256` | Total frames across all shards, split exactly. The first `SdgFrames % SdgShards` shards take one extra. |
| `SdgShards` | `4` | Parallel Generate tasks. Each repeats the Kit boot and renderer warm-up, so narrow shards spend most of their time starting. |
| `SdgBaseSeed` | `30001` | Shard N uses `SdgBaseSeed + (N-1)*1000`. |
| `SceneSource` | `primitives` | `primitives` or `usd`. See [Scenes](#scenes). |
| `SceneUsd` | _(empty)_ | Required when `SceneSource=usd`. See [Supplying your own stage](#supplying-your-own-stage). |
| `SceneUsdClass` | `asset` | Semantic class applied to `SceneUsd` when the stage declares none. |
| `SceneUsdSha256` | _(empty)_ | Optional. SHA-256 of the exported stage. Generate refuses to render anything else. |
| `SdgObjects` | `6` | Randomized foreground objects (primitives scene). |
| `Width` / `Height` | `640` / `480` | Render resolution. |
| `RtSubframes` | `8` | Render subframes per capture. Higher values remove ghosting between randomizations at linear cost. |
| `AntiAliasing` | `DLAA` | `DLAA` or `DLSS`. Isaac Sim 6.x cameras render with Real-Time 2.0, which denoises only through these. FXAA leaves heavy speckle, so it is not offered. |
| `Annotators` | `rgb,bounding_box_2d_tight,semantic_segmentation` | Comma-separated. Must include `rgb`. |
| `OutputDir` | `output` | The bundle includes `output/.keep`, because job attachments does not sync an `INOUT` directory that is empty at submit. |
| `StepTimeoutSeconds` | `3600` | Per-task wall clock. |

`BasicWriter` writes flat into each shard's directory:

```
output/
  sdg/
    sdg01/                                     <- one dir per shard, frames from 0
      rgb_0000.png
      semantic_segmentation_0000.png
      semantic_segmentation_labels_0000.json
      bounding_box_2d_tight_0000.npy
      bounding_box_2d_tight_labels_0000.json
      bounding_box_2d_tight_prim_paths_0000.json
    sdg01.json                                 <- per-shard summary and timings
    dataset/                                   <- Merge output, globally renumbered
      rgb_000000.png ...
  sdg_summary.json
  logs/sdg01.log
```

Per-frame size with the default annotators is roughly 0.2-0.45 MB at 640x480.
`distance_to_camera` adds about 1.2 MiB per frame and `normals` about 4.7 MiB.

`sdg_summary.json` is the one file to check. Merge fails the job when
`frames_collated` is below `expected_frames`, a shard is missing, or
`duplicate_frames` is not empty.

The same seed reproduces the same scene configuration, not bit-identical pixels:
DLSS and DLAA are temporal.

## How it works

* **Isaac Sim comes from conda.** The `isaacsim` package's activation sets
  `ISAACSIM_PATH` and puts its own `python` first on `PATH`. The job runs
  `python generate_sdg.py` and launches `isaacsim.SimulationApp` with its default
  experience. Generate fails early, naming the fix, when no such environment is
  active.
* **The renderer warms up before any randomizer exists.** omni.replicator.core's
  orchestrator waits for the renderer only while a stage `ASSETS_LOADING` event
  is pending. A procedural scene might not send that event. On a cold worker the
  first render compiles RTX shaders for about five minutes, and without a warm-up
  every trigger and capture fires before it: only the first capture is real and
  the rest repeat it. To prevent that, the script attaches an `rgb` annotator, takes one
  `rep.orchestrator.step()`, and calls `simulation_app.update()` until the
  annotator returns pixels. Only then does it register the randomizers.
  Stepping per frame without that warm-up is not a fix, because each step also
  returns before the first render.
* **Each frame is driven explicitly.** The randomizers listen for a `randomize`
  custom event. For each frame the script sends the event with
  `rep.utils.send_og_event()` and takes one `rep.orchestrator.step()`, which
  captures through the attached writer. With `rep.trigger.on_frame()` and
  `run_until_complete()`, Isaac Sim 6.2 applied the randomizers only before the
  first capture.
* **Repeated frames fail the job.** Generate compares every shard's rgb images
  and 2D boxes, and fails a primitives frame whose only label is the floor. Merge
  compares rgb images and 2D boxes across the dataset. Boxes are the stronger
  check, because DLAA and DLSS are temporal, so two renders of one scene can
  still differ in pixels.
* **Kit's output is kept when the script fails.** Kit buffers its own stdout, so the script
  passes `--/log/flushStandardStreamOutput=true` and exits with `os._exit()`
  rather than `SimulationApp.close()`, which can end the process with status 0.
  The Generate step also counts `rgb_*.png` files on disk rather than trusting an
  exit code.
* **Scratch space is on disk.** Service-managed fleet workers mount `/tmp` as a
  16 GiB tmpfs. A job environment points `TMPDIR`, `PIP_CACHE_DIR`, and
  `UV_CACHE_DIR` at the session directory instead.
* **Merge runs where Generate ran.** It has the same host requirements, so it
  reuses a worker that already has this job's conda environment. Its
  `dependsOn` is also the list of steps whose outputs job attachments downloads
  for it, and covers direct dependencies only.
* **Dome light intensity is fixed.** That attribute is typed `int`, and
  Replicator hands it a `TfPyObjWrapper` whatever distribution you build, which
  logs an error every frame. Brightness varies through the distant light instead.

### Scenes

**`primitives` (default)** builds the scene from `rep.create.*` primitives and
lights: cubes, spheres, cylinders, cones, and tori on a plane, with randomized
pose, scale, color, lighting, and camera orbit. It references no NVIDIA-authored
asset. Every randomizer is in [`scripts/sdg_scene.py`](scripts/sdg_scene.py).

**`usd`** renders a stage you supply through `SceneUsd`. The stage is referenced
into the Replicator scene rather than opened as the stage, so the camera orbit
and lighting randomization still apply and your materials are left alone.

> **Annotations come from semantic labels, not geometry.** A stage that never
> labels its prims renders perfectly, doesn't produce bounding boxes, and still
> reports success. For `SceneSource=usd`, a stage that doesn't declare semantics is
> labeled with `SceneUsdClass`.

### Supplying your own stage

Every layer and texture the stage depends on has to arrive with it. Job
attachments uploads only what the submitter declared, so build
`asset_references.yaml` from the dependency closure:

```python
from pxr import UsdUtils
layers, assets, unresolved = UsdUtils.ComputeAllDependencies("scene.usda")
assert not unresolved, unresolved
```

Export a flattened snapshot as shown in [Run or submit](#run-or-submit), rather
than sending the path you opened. Unsaved edits sit in a dirty root layer, and
Kit routes much of its interaction into the session layer, which is never saved.
`SceneUsdSha256` covers the stage file only; textures, MDL, and referenced layers
resolve to different paths on a worker.

Generate refuses two stages rather than rendering empty frames:

* **Dangling references.** The stage still opens and renders, so Generate runs
  `ComputeAllDependencies` and exits with the missing paths named.
* **`omniverse://` paths.** Workers can't reach a Nucleus server. Localize those
  layers at submit time (`UsdUtils.LocalizeAsset` or
  `UsdUtils.CreateNewUsdzPackage`), or set `ISAACSIM_ASSET_ROOT` to an HTTPS root
  or a local directory and reference assets from there.

## Security, cost, and cleanup

* The Generate step runs on GPU instances. A cold worker spends minutes
  installing `isaacsim` and compiling shaders before the first frame, so start
  with the two-frame run above.
* Service-managed fleets in a new account have a GPU quota of zero. Request an
  increase before creating the fleet.
* Delete downloaded `output/` contents before resubmitting large runs: `OutputDir`
  is `INOUT`, so whatever it holds is uploaded with the next job.

## Troubleshooting

| Symptom | Cause |
|---|---|
| `Set AcceptNvidiaOmniverseLicense to true ...` | The license parameter was left at `false`. |
| `no isaacsim conda environment is active` | The queue has no conda queue environment, or it did not install `CondaPackages`. |
| Kit or the RTX renderer fails to start | The fleet's GPU driver is older than the 595 branch. Set the accelerator runtime to `latest` or `grid:r595`. |
| `rgb_0001.png is identical to rgb_0000.png` | Captures ran before the renderer was ready. Check `logs/sdgNN.log` for the warm-up line. |
| `No space left on device` | Something wrote to `/tmp`; the job environment redirects `TMPDIR`, so check for tools that ignore it. |

## Known limitations

* **No COCO output.** Bounding boxes are written as `.npy` plus a labels JSON per
  frame.
* **The shader cache is per worker.** Each new worker pays the cold warm-up.
  `generate_sdg.py` uses `DEADLINE_PERSISTENT_MOUNT` for Kit's caches when a
  fleet persistent volume is mounted.

## Related resources

* [Isaac Sim Replicator tutorials](https://docs.isaacsim.omniverse.nvidia.com/latest/replicator_tutorials/index.html)
* [Conda queue environments](../../queue_environments/)
* [List available conda packages](../list_available_conda_packages/)
