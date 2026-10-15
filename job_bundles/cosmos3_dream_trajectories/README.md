# Cosmos 3 dream trajectories

Turn conditioning images and language prompts into synthetic robot videos with NVIDIA Cosmos 3,
optionally recover the action trajectory for each video, and merge the results into a
LeRobot-layout dataset. One Deadline Cloud task handles one clip.

![Dream generates a video for each clip, Extract actions recovers a trajectory for each video, and Merge assembles the dataset](.readme_images/pipeline.svg)

This follows the NVIDIA DreamGen pipeline. A world model generates the video, an
inverse-dynamics model recovers the actions, and the result joins a real teleoperation
dataset. Deadline Cloud suits the generation half because each clip is independent and needs
no communication between workers. It does not suit the training half, which wants EFA and
NCCL across nodes. See [Work that belongs elsewhere](#work-that-belongs-elsewhere).

Read [Embodiment coverage](#embodiment-coverage) before you choose `ActionMode`. Video
generation works for any embodiment. Cosmos 3's inverse dynamics accepts only a fixed list,
so the default scene uses Agibot, which is on it. The SO-101 is not, and the sample includes a
scene and a documented path for that case.

## Example output

These images come from one run of the default Agibot scene on a service-managed `g6e.4xlarge`
(one L40S, 128 GiB). The job used 1 clip, 33 frames at 848x480 and 10 fps, 4 generation steps
and 4 action steps. The job took 7 minutes 24 seconds from first task to merged dataset.

![The schematic input frame on the left, then frames 8, 16 and 32 of the generated video, in which a photorealistic dual-arm robot closes its grippers on a cardboard box](.readme_images/output_frame_strip.jpg)

*The input frame is a flat schematic drawn by `make_example_clips.py`. Cosmos 3 replaces its
appearance with a photorealistic table, arms and box, then moves both grippers onto the box.*

![Animation with the input frame on the left and the 33-frame generated clip playing on the right](.readme_images/output_input_vs_dream.gif)

*The same clip as an animation: the input on the left and Cosmos 3's video on the right.*

![Line chart of 29 action dimensions over 32 steps, showing change from the first step, with the six dimensions that move most highlighted](.readme_images/output_actions.png)

*Step 2 recovered a 32 by 29 Agibot action trajectory from the generated video. Step 3 wrote
it to the LeRobot dataset as `data/chunk-000/episode_000000.parquet`, one row per step.*

The example used 4 denoising steps to reduce GPU time. The default of 30 produces more detailed video.

## What you get

* **Dependent fan-outs with a verifying merge.** Generation and action recovery are separate
  steps over the same `parameterSpace`, which lets either be re-run alone. The merge decides
  whether the job succeeded.
* **One model server per session, shared by that session's tasks.** Both GPU steps start
  `vllm serve --omni` in a step environment. Loading a 16B checkpoint takes minutes, so a
  per-task server would spend almost all its time starting up. This pattern comes from the
  [daemon-process environment](../job_env_daemon_process/) sample.
* **Runs on the standard conda queue environment.** Conda supplies Python, uv, ffmpeg and
  gcc. The `VllmOmni` step installs vLLM and vLLM-Omni with pip into a venv that the worker
  keeps for later sessions. See [Software](#software).
* **Guards that check artifacts rather than exit codes.** Each step verifies what it wrote.
  See [Step guards](#step-guards).
* **A worker-side capability check.** A service-managed fleet reports neither GPU memory nor an
  accelerator name as a capability, which leaves `hostRequirements` unable to request a
  48 GB GPU. The
  step environment reads the GPU it received and either adapts or fails.

## Prerequisites

| Requirement | Detail |
|---|---|
| Measured hardware | A service-managed `g6e.4xlarge` with one 48 GB L40S and 128 GiB of RAM, using `OffloadMode=never` and `WorkerMemoryMiB=131072`. Steps took 5m19s (Dream, including the conda environment, vLLM-Omni install and first weight download), 1m35s (Extract actions) and 17s (Merge). |
| Fleet | Linux, one GPU per worker, NVIDIA driver r580 or newer (the PyPI wheels target CUDA 13). An `l40s` (48 GB) keeps the model in GPU memory. A 24 GB `l4` or `a10g` needs layerwise offload, which costs host RAM. The [CUDA farm](../../cloudformation/farm_templates/cuda_farm/) template is a starting point. |
| Worker memory | 64 GiB or more for the GPU processes that vLLM-Omni starts, with scratch files kept out of `/tmp` because a service-managed worker mounts it as a 16 GiB tmpfs that counts against RAM. See [Offload trades GPU memory for host memory](#offload-trades-gpu-memory-for-host-memory). |
| Worker disk | About 70 GB free under `CacheDir`: roughly 20 GB for the venv and its uv cache, and 35 GB for the checkpoint. A `persistentVolumeConfiguration` keeps both across sessions. Without one, both go in `/var/tmp/cosmos3` on the root volume. |
| GPU quota | Zero in a new account. Raise the EC2 G and VT quota for On-Demand and for Spot separately before you deploy. |
| Queue | A conda queue environment that reads `CondaPackages` and `CondaChannels`, such as [the console default](../../queue_environments/conda_queue_env_from_console.yaml). It must be allowed to use `conda-forge`. |
| Network | Workers need outbound HTTPS to PyPI, Hugging Face and GitHub, where uv downloads its managed Python on first use. |
| Hugging Face token | Required. See [Model access](#model-access). |
| Local tools | `openjd-cli` and the `deadline` CLI. |

### Model access

A Hugging Face token is required even though `nvidia/Cosmos3-Nano` itself is ungated.
vLLM-Omni loads `nvidia/Cosmos-1.0-Guardrail` at startup, and that repository is gated under
the NVIDIA Open Model License, whose terms you accept yourself rather than the job. Accept them on
Hugging Face with the account the token belongs to, store the token in Secrets Manager, and pass the secret's ARN as `HfTokenSecretArn`. The queue role needs
`secretsmanager:GetSecretValue` on it.

The secret can be plaintext or the console's key/value JSON. For JSON, the `HfToken` job
environment uses the key whose name contains `token`, or the only key, and logs the key names
it saw. A plaintext value saved through a console field often arrives wrapped in double
quotes. Those quotes arrive in the Authorization header, and Hugging Face answers `Invalid
username or password`, which says nothing about quoting. The `HfToken` script removes
quotes and whitespace, then requires an `hf_` prefix. A malformed secret fails at session start
rather than mid-job.

### Queue role permission for the token

The queue role reads the secret, so add a policy like this to it. Secrets Manager appends a
random six-character suffix to every secret ARN, which the trailing `-*` matches:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "secretsmanager:GetSecretValue",
      "Resource": "arn:aws:secretsmanager:REGION:ACCOUNT:secret:NAME-*"
    }
  ]
}
```

If the secret is encrypted with a customer managed KMS key rather than the AWS managed
`aws/secretsmanager` key, the queue role also needs `kms:Decrypt` on that key.

Without this policy the job fails in about a minute, before any GPU work starts, with
`could not read SECRET; the queue role needs secretsmanager:GetSecretValue on it`.

## Job attachments and step dependencies

Each of these produced a job where every GPU task reported `SUCCEEDED` and the final step
failed on missing inputs. Neither is visible to `openjd check`, and each costs a full GPU run
to find.

**A step's dependencies are its download list, not only its ordering.** The worker runs a
second attachments download, logged as `Job Attachments Download for Step`, which fetches the
outputs of the steps this step depends on. That download covers direct dependencies only, not
the transitive closure. `3 - Merge` lists both producers:

```yaml
  dependencies:
  - dependsOn: 1 - Dream
  - dependsOn: 2 - Extract actions
```

Listing `2 - Extract actions` alone is the intuitive choice and it does not work. Step 2 reads
the videos and writes only action JSON, which leaves the videos out of its own uploads. The
merge session then has `actions/` and no `dreams/`. In the session log that step download was
6 files totalling 13.5 KB, against clips of about 320 KB each.

**An empty input directory is never uploaded.** `OutputDir` is `dataFlow: INOUT`, so each
task's copy includes its peers' uploads. If the directory is empty at submit time, the
submitter prints:

```text
Input directory '/path/to/cosmos3-out' is empty. Adding to referenced paths.
```

A referenced path is mapped but never synced, which stops any step's outputs from arriving
anywhere else. The default `OutputDir`, `work/`, contains a `.keep` for that reason. For any
other directory, put a file in it before submitting, and check that the submitter lists it
under "Locations for upload":

```console
mkdir -p ~/cosmos3-out && touch ~/cosmos3-out/.keep
```

## Software

vLLM and vLLM-Omni are published as PyPI wheels rather than conda packages. The job installs
them on top of the conda queue environment:

1. The queue environment creates a conda environment with `CondaPackages` from `CondaChannels`. The
   defaults are `python=3.12 uv ffmpeg pyarrow gcc` from `deadline-cloud-v2 conda-forge`.
   ffmpeg lets step 1 count decoded frames. pyarrow lets step 3 write parquet. gcc is the C
   compiler Triton needs on first use.
2. The `VllmOmni` step environment runs `scripts/install_vllm_omni.sh`, which `uv pip
   install`s `VllmPipPackages` into a venv under `CacheDir`. The venv is keyed by the package
   list and Python version, created under a `flock`, and marked complete only after the
   install and an `import vllm_omni` succeed. Its interpreter is a uv-managed Python stored in
   `CacheDir/python`, because a conda queue environment can build its environment inside the
   session directory, which is deleted when the session ends. Later sessions on the same
   worker reuse the venv. The conda
   environment itself is never modified, because the queue environment shares it between
   jobs.
3. The `Cosmos3Server` step environment starts `vllm serve --omni` from that venv.

Measured on a service-managed `g5.4xlarge`: building the conda environment took about 70
seconds, and the venv install took 16 seconds with a warm uv cache on the persistent volume
(263 packages).

The server logs `FlashInfer kernels are disabled: flashinfer-cubin is not installed and nvcc
... or ninja ... is missing` and uses its fallback kernels, which is how the example run
completed without nvcc. For a possible speedup, run `vllm
download-kernels` in the venv, or add `cuda-nvcc` and `ninja` to `CondaPackages`. Neither
option has been measured here.

The job runs directly on the worker host. Every native wheel in the vLLM 0.34.0 closure (torch 2.14,
torchvision, PyNvVideoCodec, xgrammar, llguidance and the rest) is tagged `manylinux_2_31`
or older, and Amazon Linux 2023 has glibc 2.34.

`/tmp` on a service-managed worker is a 16 GiB tmpfs that counts against RAM, and the
unpacked torch and vLLM closure is larger than that. The install points `TMPDIR`, `UV_CACHE_DIR`
and `PIP_CACHE_DIR` at the session directory and `CacheDir`. The server inherits the session
`TMPDIR`, and its Triton and inductor caches also go in the session directory.

### A server shared by a session's tasks

The server starts in the background with `setsid nohup` and keeps running after the `onEnter`
action returns. Every task in the session sends its requests to it on `127.0.0.1`. `onExit`
signals its process group, which stops vLLM's engine workers too, then prints the server log
tail. Sessions on one multi-GPU worker share its network namespace. Each session picks a free
port for that reason.

### Why generation and action recovery are separate steps

One step could do both per clip and start only one server. It is split for three reasons.

They fail for different reasons. A generation failure means a bad prompt, a bad conditioning
image, or a guardrail rejection. An action failure almost always means a wrong `DomainName` or
`RawActionDim`.

Re-running step 2 with a different embodiment setting costs one step rather than the whole
dataset.

Step 2 is close to an inverse-dynamics labelling job for real footage, though not one yet. It
locates its input through the `dreams/NAME.json` summaries that step 1 writes, so real video
needs either those summaries synthesized or that lookup replaced.

The cost is a second server start, because a dependent step is a new session.

### Weight caching

The checkpoint is about 35 GB and each GPU step is a separate session, which makes a two-step
job download it twice without a cache.

`install_vllm_omni.sh` publishes `HF_HOME=<CacheDir>/hf`. With `CacheDir` empty that is the
fleet's persistent volume (`DEADLINE_PERSISTENT_MOUNT`) when it has one, and otherwise
`/var/tmp/cosmos3` on the root volume. Both survive between sessions on one worker. Only the
persistent volume can survive worker replacement.

Earlier runs of this sample measured a persistent volume on a fleet that had scaled to zero
coming back **fresh and empty**, despite `lastUsedTtlHours` being 168. The cache helps a busy
fleet and does nothing for the first job after an idle period. Budget for a cold start on the
first job of the day. `serve_cosmos3.sh` logs which cache it used.

### Which endpoint, and why

`POST /v1/videos/sync` returns the MP4 in the response body. `POST /v1/videos` returns a job id
to poll. Inverse dynamics reports through the async endpoint because its result is an action
array rather than a video. The sample uses both endpoints. The
[Cosmos3-Nano model card](https://huggingface.co/nvidia/Cosmos3-Nano) documents both calls.

vLLM-Omni is not interchangeable either. Action generation exists only there. SGLang's
Cosmos 3 support states that action generation is unsupported, and the Diffusers pipeline
generates video only.

## Embodiment coverage

Cosmos 3 generates video for anything you condition it on. Its inverse dynamics accepts a
fixed set of embodiments, documented on the model card as general camera motion 9D,
autonomous vehicle 9D, egocentric motion 57D, single Franka Panda with RobotiQ gripper 10D,
dual Franka Panda 20D, Agibot 29D, UR 10D, Google robot 10D, WidowX 250 10D and UMI 9D.

Neither SO-101 nor SO-100 is on that list, and no parameter changes it. Running inverse
dynamics on SO-101 footage returns a trajectory in another embodiment's action space:
plausible numbers that no SO-101 can execute, in a file that resembles a dataset.

Each scene in this sample does a different job:

| Scene | `ActionMode` | `RawActionDim` | Result |
|---|---|---|---|
| `agibot` (default) | `inverse_dynamics` | 29 | Videos and 29-D action trajectories. All three steps run and the job produces a trainable dataset. |
| `av` | `inverse_dynamics` | 9 | Videos and 9-D action trajectories, for the autonomous-vehicle embodiment. |
| `so101` | `none` | n/a | Synthetic videos and metadata only. Step 1 has no embodiment restriction, and this output is DreamGen's stage 2, which an inverse-dynamics model consumes. |

The footage and the embodiment have to agree for the actions to mean anything. Requesting
Agibot actions over SO-101 footage returns a well-formed 29-D trajectory that no SO-101 can
execute. Each scene pairs with one embodiment rather than being interchangeable.
Verified: `domain_name: agibotworld` with `raw_action_dim: 29` and `action_mode:
inverse_dynamics` returns `shape=[32, 29]`, and every one of the 29 dimensions varies.

The SO-101 path produces a complete artifact rather than a degraded one. DreamGen trains a
separate IDM per embodiment instead of relying on the world model, and publishes
`seonghyeonye/IDM_so100` (Apache-2.0, ungated, not an NVIDIA repository) for this class of
arm. Wiring that in needs a second model and its dependencies, so it belongs in a sibling
sample. `meta/info.json` records `has_actions: false` and names the next step rather than
emitting a column of zeros that would resemble training data.

The SO-100 preceded the SO-101 and shares its 6-DoF topology, which makes that checkpoint a reasonable
starting point for SO-101 footage. It is SO-100-trained and its calibration differs, so treat
it as a starting point.

## Setup

Generate a runnable clip directory. The sample includes neither photographs nor third-party
assets. A standard-library script draws the conditioning frames procedurally.

```console
cd job_bundles/cosmos3_dream_trajectories
python3 scripts/make_example_clips.py --output-dir example_clips --clips 2
```

That writes `example_clips/clips.json` and `example_clips/frames/*.png`. For the
action-extraction path:

```console
python3 scripts/make_example_clips.py --output-dir av_clips --scene av --clips 2
```

Here are the generated conditioning frames:

| `agibot` (default) | `av` | `so101` |
|---|---|---|
| ![Schematic ego view of a dual-arm manipulator, both grippers converging on a box on a table](.readme_images/input_agibot_grasp_box.png) | ![Schematic ego-view road scene](.readme_images/input_av_ego.png) | ![Schematic tabletop scene with a two-link arm and a cube](.readme_images/input_so101_reach_cube.png) |
| `inverse_dynamics`, 29-D | `inverse_dynamics`, 9-D | `none` |

The `agibot` frame puts the embodiment's own grippers in shot, entering from the lower
corners with one object between them, which is what a chest or head camera on that robot
sees. Matching the footage to the embodiment is what makes the 29-D request coherent.

The frames are deliberately schematic, with enough structure for the world model to continue
and no redistributed assets.

### The conditioning frame sets the output's appearance

Cosmos 3 matches its output appearance to the appearance of the frame you give it. That makes
the conditioning frame the biggest lever on how the result looks, and it works in the opposite
direction to most expectations.

Measured on two runs of this sample, as mean absolute grayscale difference between the output's
first and seventeenth frames:

| Conditioning frame | Drift | What the model did |
|---|---|---|
| Schematic flat shapes, from the script above | 45.7 / 255 | Replaced the appearance. Output showed a wooden table, a curtain backdrop, a cabled arm, and a shaded cube with a contact shadow. |
| A MuJoCo render of the same class of arm | 5.0 / 255 | Kept the simulator's look and animated the arm only. |

A crude input produces the **more** photorealistic video. Where the frame provides no
appearance, the model supplies its own prior, and where the frame already looks rendered, it
continues in that rendered style.

Pick the input for the result you want:

* **A photograph of your own robot** gives photorealistic output of your actual hardware,
  scene and lighting. The DreamGen pipeline works this way, with GR00T-Dreams conditioning on
  real teleoperation frames. Use a photograph if you have one.
* **The schematic frames** give photorealistic output of a scene the model invents. The
  generator script draws them. The sample needs nothing from you to run.
* **A MuJoCo render** gives simulator-looking output of geometry you control. Render one from
  the `strands_robots` model that [MuJoCo sim-to-policy](../mujoco_sim_to_policy/) uses. Its
  value is conditioning on your robot's exact geometry rather than photorealism. It also chains
  these samples, with MuJoCo rendering the frame that Cosmos 3 animates and an IDM labelling
  the result.

Match `VideoSize` to the conditioning frame's resolution. The model card advises setting the
request's `size` to the input resolution, and nothing warns you when they disagree: passing
`640x384` with an `848x480` frame distorts the framing.

The generator writes 848x480, which is the usual 16-divisible approximation of 16:9 at 480p.
Exact 16:9 at that height is 854x480, and 854 divides by neither 8 nor 16, which patch-based
video models generally require. Prefer 848x480, 640x480 for 4:3, or 1280x720.

### Using NVIDIA's own example frames

The procedural frames let the sample run before you supply anything of your own. They are not what production
use looks like. NVIDIA's own examples condition on real camera data, and the model repository
includes those files:

| File in `nvidia/Cosmos3-Nano` | What it is |
|---|---|
| `assets/example_action_fd_agibotworld_first_frame.png` | A real camera frame from AgiBot, the embodiment this sample's default scene targets |
| `assets/example_action_id_av_0_input.mp4` | Real dashcam video, the input for the card's inverse-dynamics example |
| `assets/example_i2v_input.jpg` | A photograph, for plain image-to-video |

Fetch one rather than copying it here:

```console
huggingface-cli download nvidia/Cosmos3-Nano \
    assets/example_action_fd_agibotworld_first_frame.png \
    --local-dir ./nvidia_assets
```

This repository deliberately redistributes none of them. OpenMDW-1.1 covers "all related
artifacts (including associated data, documentation and software)" and would permit
redistribution if you retain the agreement and the notices of origin. Fetching avoids both of
the problems that creates. The AgiBot frame derives from a dataset NVIDIA's own model card lists under private
datasets, and the licence disclaims warranties of title and non-infringement while making you
"solely responsible for clearing rights of others". Downloading for your own use carries none
of that, because you accept the licence directly from NVIDIA.

A real frame is also the better input. The world model matches its output appearance to the
conditioning frame, so a real camera frame produces real-looking video of a real robot, which
is the DreamGen setup described above.

Pass the `example_clips` directory as `ClipDir`. Your own manifest uses the same structure:

```json
{
  "clips": [
    {
      "name": "warehouse_pick_01",
      "image": "frames/warehouse_01.png",
      "prompt": "A mobile manipulator picks a blue tote from a shelf.",
      "negative_prompt": "blurry, distorted, low quality"
    }
  ]
}
```

Relative `image` paths resolve against `ClipDir`.

Submit the directory rather than the manifest file. Job attachments uploads exactly what the
submitter declared, and the images are named inside the manifest's JSON where the submitter
cannot see them. An earlier version declared `ClipManifest` as a `FILE`. The manifest
uploaded, the images did not, and every task failed on a missing image after the step
environment had already paid the 35 GB download. Declaring the directory is what sends the
manifest and its images together. `scripts/test_cosmos3_scripts.py` asserts that the parameter
is still a `DIRECTORY`.

## Run or submit

`deadline bundle submit` reads this bundle's `parameter_values.yaml`, so only values without
defaults need passing.

```console
deadline bundle submit . \
    -p HfTokenSecretArn=arn:aws:secretsmanager:us-west-2:ACCOUNT:secret:NAME \
    -p ClipDir=example_clips \
    -p ClipCount=2
```

For the AV scene:

```console
deadline bundle submit . \
    -p HfTokenSecretArn=arn:aws:secretsmanager:us-west-2:ACCOUNT:secret:NAME \
    -p ClipDir=av_clips \
    -p ClipCount=2 \
    -p ActionMode=inverse_dynamics \
    -p DomainName=av -p RawActionDim=9 \
    -p ActionPrompt="You are an autonomous vehicle planning system."
```

### A verified configuration

These values produced a complete run on one `l40s` with a 64 GiB worker, with 5 of 5 tasks
succeeding. That run used an earlier container-based version of this sample with the same
vLLM-Omni server. The conda version completed with the settings in
[Example output](#example-output) on a `g6e.4xlarge`.

```console
    -p OffloadMode=never -p WorkerMemoryMiB=65536 \
    -p VideoSize=640x384 -p NumFrames=33 \
    -p ActionChunkSize=32 -p ActionImageSize=480
```

Watch two couplings in that list.

`NumFrames` and `ActionChunkSize` move together as `N + 1` and `N`. Step 2 asserts that the
returned chunk matches `ActionChunkSize`, so dropping `NumFrames` to 33 while leaving the
chunk at 60 fails that assertion after a full generation. The pairing is the constraint; 61
and 60, or 33 and 32, both work.

`OffloadMode` and `WorkerMemoryMiB` move together. See
[Offload trades GPU memory for host memory](#offload-trades-gpu-memory-for-host-memory).

Validate before submitting, and run the sample's tests after any edit:

```console
openjd check template.yaml
python3 -B -m unittest discover -s scripts -p 'test_*.py'
bash scripts/test_serve_cosmos3.sh
bash scripts/test_install_vllm_omni.sh
```

Run one task on a Linux host with a GPU, Python 3.12 and uv, outside a farm:

```console
openjd run template.yaml \
    --step '1 - Dream' --tasks ClipIndex=1 \
    -p HfTokenSecretArn=NAME \
    -p ClipDir=example_clips -p ClipCount=2
```

`ClipCount` has to equal the manifest's array length. A parameter space is fixed at submit
time, so a mismatch would drop clips off the end or index past it. Step 1 refuses to start and
reports the number it found.

## Offload trades GPU memory for host memory

`OffloadMode` auto and always pass `--enable-layerwise-offload`, which keeps the transformer
weights in host memory and streams them to the GPU. That reduces GPU memory and raises host
memory by roughly the size of the checkpoint. The total stays the same.

Measured on two runs with identical job parameters. On a `g6e.12xlarge` with 384 GiB the job
succeeded. On a `g6e.2xlarge` with 61 GiB usable, the diffusion worker was killed for memory
515 seconds into startup, and the parent reported only:

```text
EOFError
RuntimeError: Orchestrator initialization failed
```

That message names neither memory nor the instance. `WorkerMemoryMiB` stops the scheduler from
offering a worker that small, and `serve_cosmos3.sh` repeats the check on the worker and fails
in seconds for the cases `hostRequirements` cannot cover, such as a customer-managed fleet or
`openjd run`.

| `OffloadMode` | `WorkerMemoryMiB` | Smallest g6e | Note |
|---|---|---|---|
| `never` | `65536` | `2xlarge` | Weights stay on the GPU. Needs a 48 GB accelerator. Verified with the settings above. |
| `auto` or `always` | `131072` | `4xlarge` | Works on a 24 GB accelerator, at a cost in host RAM and speed. |

`WorkerMemoryMiB` also has to fit the fleet. On a fleet whose `memoryMiB` had a minimum of
65536 and no maximum, steps requiring 98304 or 131072 were marked `NOT_COMPATIBLE` at
submission, even though the fleet was running 128 GiB instances. Raise the fleet's
`memoryMiB` minimum to the value you request, or use `OffloadMode=never` with 65536 on an
`l40s`-only fleet.

GPU capacity for the larger sizes is often scarcer, which makes this a scheduling choice as
much as a memory one. Spot placement scores for `g6e.4xlarge` and `g6e.8xlarge` read 1 of 10
in us-east-2 and us-west-2 while this sample was tested, and on-demand `g6e.4xlarge` did not
place at all over 15 minutes while `g6e.2xlarge` started in about 2 minutes.

## Parameters and outputs

The parameters that change the result:

| Parameter | Default | Notes |
|---|---|---|
| `ClipDir` | none | Required. Directory holding the manifest and its images. A `DIRECTORY`, not a `FILE`. |
| `ClipManifestName` | `clips.json` | Manifest filename within `ClipDir`. |
| `ClipCount` | `1` | Task count of both fanned-out steps. Has to match the manifest's array length. |
| `ModelId` | `nvidia/Cosmos3-Nano` | 16B, about 35 GB. `Cosmos3-Super` needs more than one GPU. |
| `OffloadMode` | `auto` | `auto` enables offload below `GpuMemoryFloorMiB`. `never` fails the session instead. |
| `GpuMemoryFloorMiB` | `40000` | Between a 24 GB `l4` or `a10g` and a 48 GB `l40s`. |
| `WorkerMemoryMiB` | `131072` | Host RAM the GPU steps require. Coupled to `OffloadMode`. |
| `NumFrames` / `Fps` / `ActionChunkSize` | `61` / `10` / `60` | The constraint is `NumFrames = ActionChunkSize + 1`. 33 and 32 also work. |
| `ActionMode` | `inverse_dynamics` | `none` skips step 2's work and delivers videos only, which is the SO-101 path. |
| `ActionImageSize` | `480` | Only `256`, `480`, `704` and `720` are accepted, and the server rejects others per request, after generating the video. |
| `DomainName` | `agibotworld` | Embodiment domain, used only when `ActionMode=inverse_dynamics`. |
| `RawActionDim` | `29` | A property of the embodiment. |
| `OutputDir` | `work` | Shared work directory. Contains a `.keep`. |

Software parameters:

| Parameter | Default | Notes |
|---|---|---|
| `CondaPackages` | `python=3.12 uv ffmpeg pyarrow gcc` | Read by the conda queue environment. |
| `CondaChannels` | `deadline-cloud-v2 conda-forge` | Read by the conda queue environment. |
| `VllmPipPackages` | `vllm==0.34.0 vllm-omni==0.34.0` | Keep both at one version. |
| `CacheDir` | empty | Venv, uv cache and `HF_HOME`. Empty means the persistent volume, else `/var/tmp/cosmos3`. |
| `HfTokenSecretArn` | none | Required. Secrets Manager ARN of a plaintext `hf_` token, published as a redacted `HF_TOKEN`. |

`DomainName` is the parameter most likely to be wrong. Only two values appear in the model
card's own examples, `av` and `agibotworld`, and both are confirmed working here for
`inverse_dynamics`. The card documents the other embodiments by dimensionality rather than by
domain string, which leaves those domain names unverified. The server's rejection message is
the authoritative list, and step 2 prints it verbatim.

Outputs, all under `OutputDir`:

```text
dreams/NAME.mp4            generated clip
dreams/NAME.json           per-clip summary, the contract steps 2 and 3 read
actions/NAME.json          predicted action payload from the server
actions/NAME.meta.json     shape, dtype, embodiment settings, prompt
logs/                      per-task logs
lerobot/meta/info.json     dataset metadata
lerobot/meta/tasks.jsonl   instructions, each prefixed <DREAM>
lerobot/meta/episodes.jsonl
lerobot/data/chunk-000/episode_NNNNNN.parquet   or .json, see below
lerobot/videos/<VideoKey>/chunk-000/episode_NNNNNN.mp4
dream_summary.json         episode count, step count, data format
```

Task strings use a `<DREAM>` prefix, which keeps synthetic episodes separable from
teleoperated ones after the two are mixed. GR00T-Dreams does the same.

**Frame 0 of every clip is the conditioning image, not generated output.** The server returns
the conditioning frame followed by the generated frames, so `NumFrames=33` yields one input
frame and 32 generated ones. That is also why `NumFrames` and `ActionChunkSize` pair as
`N + 1` and `N`: 33 frames give 32 transitions, which is 32 actions.

This sample keeps that frame, which leaves two things for you to decide before training on the
result:

* The dataset video has one more frame than the action table has rows, 33 against 32. Row `i`
  pairs the observation at frame `i` with the action that moves to frame `i + 1`, so the last
  frame has no action.
* For a video-only dataset, frame 0 is your input image rather than model output. NVIDIA's own
  stitching example drops it with `frames[1:]`.

The merge step deliberately depends on nothing outside the standard library, and trimming an
MP4 would add an ffmpeg dependency to a step that currently has none, so the frame stays and
`dream_summary.json` records the count. Drop it in your own preprocessing if your trainer needs
generated-only frames.

The merge step writes parquet when `pyarrow` imports and JSON when it does not, and records
which in `dream_summary.json` and `meta/info.json`. LeRobot reads parquet. A JSON run needs a conversion pass
before training. The step says so in its output.

## Step guards

A task that reports `SUCCEEDED` after writing a truncated or empty artifact is the
characteristic failure of this class of job, and it costs the most because it appears much
later.

* Step 1 rejects a response body whose bytes 4 through 8 are not `ftyp`. A JSON error that
  arrived with a 200 would otherwise become a zero-frame video file.
* Step 1 fails below 8 KiB of output, and, when `ffprobe` is present, on a clip with fewer
  frames than requested. A missing `ffprobe` is acceptable. A present one that disagrees is
  not.
* Step 1 then checks that a summary recording its own `clip_index` exists. `dreams/` is
  shared, and peer clips' summaries arrive as synced inputs, so counting files would pass even
  when this task skipped its own summary.
* Step 2 compares the returned action shape against `ActionChunkSize` and `RawActionDim`, and
  fails on an all-zero trajectory or on NaN or inf. A wrong `RawActionDim` otherwise produces
  a plausible-looking dataset that no policy can consume.
* Step 3 fails unless every clip left a `.meta.json`, and fails on zero merged steps. Per-clip
  tasks cannot see whether the dataset as a whole is complete.
* The step environment prints the server's log tail on exit every time. When a task failed
  because the server stopped mid-request, that tail is the only record of the reason.

Each guard has a test that proves it reports a failure, not only that it passes. See
`scripts/test_cosmos3_scripts.py` and `scripts/test_serve_cosmos3.sh`.

## Work that belongs elsewhere

Multi-node training needs EFA, cross-node NCCL, placement groups and gang scheduling.
Deadline Cloud offers none of those, which rules that work out.

| Work | Where it belongs |
|---|---|
| Cosmos world-model post-training, 14B scale | SageMaker HyperPod or AWS Batch multi-node parallel. NVIDIA's own recipe uses 4 nodes of 8 GPUs. |
| GR00T embodiment fine-tuning | One node, but 40 GB or more of VRAM. One large-GPU instance rather than a fan-out. |
| Offline generation and augmentation at any scale | Here. One clip per task, thousands of tasks. |
| Inverse-dynamics labelling of real footage | Here, step 2 alone, with the input lookup adjusted. |
| Real-time policy serving | A SageMaker endpoint, with rollouts distributed here against it. |

## Security, cost, and cleanup

### Licensing

`nvidia/Cosmos3-Nano` is released under [OpenMDW 1.1](https://openmdw.ai/license/1-1/), which
permits any field of use and any commercial use, and states that it imposes nothing on
outputs. Attribution obligations apply if you redistribute the weights.

`nvidia/Cosmos-1.0-Guardrail`, which vLLM-Omni loads at startup, is gated under the
[NVIDIA Open Model License](https://www.nvidia.com/en-us/agreements/enterprise-software/nvidia-open-model-license/).
That license permits commercial use. It requires a "Built on NVIDIA Cosmos" notice in stated
circumstances, and it ends the grant if you circumvent a model's safety guardrails. This
sample omits any parameter for disabling guardrails, and both steps pass `guardrails=true`.

Check both of these if you repoint `ModelId`.

Cosmos-Predict2 and Cosmos-Predict2.5 checkpoints are under the NVIDIA Open Model License and
are gated. An unauthenticated fetch of their weights returns HTTP 401.

NVIDIA's published GR00T N1 and N1.5 checkpoints are under a non-commercial license. They are
ungated, so they download without complaint, which makes this an easy mistake. Do not use
them in a commercial workflow.

This sample redistributes nothing from NVIDIA. It installs public PyPI wheels and downloads
a public checkpoint at runtime, and includes neither assets nor MDL materials nor weights of
its own.

### Cost

Both GPU steps use a whole GPU for the length of the task, and the first session on a worker
also pays the wheel install and the 35 GB download. Keep the first run at `ClipCount=2`. Hosting the model on a
persistent SageMaker endpoint instead costs a flat 1.25x the matching EC2 rate with no idle
discount, which makes the worker cheaper for batch generation. Use an endpoint when you need a
policy server that rollouts call into.

### Secrets

The `HfToken` job environment reads `HfTokenSecretArn` once per session and publishes the
value with `openjd_redacted_env:`, which redacts it in session logs. Other processes on the worker can still read it. The redaction protects log output
only. The queue role needs `secretsmanager:GetSecretValue` on that secret.

### Network

The server binds to `127.0.0.1` on a per-session port. Nothing here is reachable off the
worker.

### Cleanup

The step environment's `onExit` signals the server's process group, including after a task
failed, and sends `SIGKILL` after 30 seconds. Delete `OutputDir`, and `CacheDir` (by default
`cosmos3/` on the persistent volume or `/var/tmp/cosmos3`) to reclaim that space. Scale the fleet to zero when you finish. GPU quota is consumed
by `maxWorkerCount` rather than by running workers.

## Troubleshooting

| Symptom | Cause |
|---|---|
| `secret does not look like a Hugging Face token` | The secret is empty, wrapped beyond repair, or not an `hf_` token. |
| `could not read SECRET; the queue role needs secretsmanager:GetSecretValue on it`, after an `AccessDeniedException` | The queue role has no policy for the secret. Add the one in [Queue role permission for the token](#queue-role-permission-for-the-token), in the secret's own Region. A customer managed KMS key also needs `kms:Decrypt`. |
| `uv is not on PATH` or `python3 is not on PATH` | The conda queue environment did not build `CondaPackages`, or the queue cannot use `conda-forge`. |
| `bin/vllm is missing after the install` | `VllmPipPackages` lacks `vllm`. |
| `vllm_omni does not import` | A version mismatch between `vllm` and `vllm-omni`, or a missing CUDA 13 driver. Keep both at one version. |
| `No space left on device` during the install | `CacheDir` or the session directory is full. The install needs about 20 GB. |
| `nvidia-smi reported no GPU` | The worker has no GPU. Check the fleet's accelerator configuration and the step's `hostRequirements`. |
| `1 - Dream` is `NOT_COMPATIBLE` right after submission | `WorkerMemoryMiB` exceeds what the fleet advertises. See [Offload trades GPU memory for host memory](#offload-trades-gpu-memory-for-host-memory). |
| `offload is enabled but this host has only N MiB of RAM` | Raise `WorkerMemoryMiB`, or set `OffloadMode=never` with a 48 GB accelerator. Task retries do not help: on a fleet with one idle worker, all 9 attempts of one test task went back to the same 64 GiB `g6.4xlarge`. |
| `EOFError` and `Orchestrator initialization failed` about 8 minutes in | The same cause, on a fleet whose workers predate that guard. See [Offload trades GPU memory for host memory](#offload-trades-gpu-memory-for-host-memory). |
| `all N GPUs on this worker are claimed by live sessions` | More concurrent sessions than GPUs, or a leaked claim under `<CacheDir>/hf/gpu-claims`. Check the step's `hostRequirements`. |
| `the server process (pid N) exited during startup` | Out of GPU memory, or out of host memory under offload. The message is followed by the server log tail. |
| `Cosmos 3 server did not become healthy within Ns` | A hang rather than an exit, because an exit is reported by pid. Often the first weight download. Raise `ServerBootTimeoutSeconds`. |
| `HF_HOME is unset` (a warning) | The server started without the `VllmOmni` step environment, as under a bare `openjd run --step` with a pre-installed vLLM. Weights go to the session directory. |
| `server returned action dim D but RawActionDim=X` | `RawActionDim` does not match the embodiment. |
| HTTP 400 naming `domain_name` | `DomainName` is not one this checkpoint knows. The server's message lists what it accepts. |
| `every one of N sampled action values is zero` | The request succeeded and the model predicted no motion. Check that the clip contains movement and that `ViewPoint` suits the footage. |
| `found M of N expected clips` | A step 2 task failed. Its log is in `logs/actions_NNNN.log`. |

## Related resources

* [CUDA farm CloudFormation template](../../cloudformation/farm_templates/cuda_farm/) for a
  GPU farm and queue.
* [Conda queue environments](../../queue_environments/) for the environment this sample
  expects.
* [MuJoCo sim-to-policy](../mujoco_sim_to_policy/) for the SO-100 and SO-101 sim-to-policy
  chain that consumes these videos, and for the `strands_robots` model.
* [Daemon-process environment](../job_env_daemon_process/) for the shared background-process
  pattern on its own.
* [NVIDIA GR00T-Dreams](https://github.com/NVIDIA/GR00T-Dreams) for the original DreamGen
  pipeline, whose stage 3 this sample's step 2 replaces with Cosmos 3's built-in inverse
  dynamics.
* [AWS Deadline Cloud developer guide](https://docs.aws.amazon.com/deadline-cloud/latest/developerguide/index.html)
