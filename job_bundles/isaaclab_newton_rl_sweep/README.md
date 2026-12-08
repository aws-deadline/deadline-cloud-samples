# Isaac Lab Newton RL sweep

Train a reinforcement learning policy with [Isaac Lab](https://isaac-sim.github.io/IsaacLab/) 3.0 on
the [Newton](https://github.com/newton-physics/newton) physics backend, sweeping PPO hyperparameters
in parallel across GPU workers, then rank every run and publish the best policy. One submitted job.

Both steps run in the `isaaclab` 3.0 conda package (Isaac Lab 3.0 with Isaac Sim 6.2) from the
Deadline Cloud managed `deadline-cloud-v2` channel, installed by your queue's conda queue
environment. No container image to build or host.

## Example output

![Cartpoles on a checkered floor, each holding its pole upright after swinging it up from a random starting angle](.readme_images/policy_rollout.gif)

*The winning policy from the run below (`lr 0.0005`, `entropy 0.001`, 150 iterations), played back
for one 300-step episode in 16 environments and rendered with Isaac Sim RTX. Cropped to the front
rows. See [Render a rollout of the best policy](#render-a-rollout-of-the-best-policy) to make your
own.*

![Mean reward and mean episode length against PPO iteration for all six grid runs, with the best run highlighted in blue](.readme_images/training_curves.png)

*Training curves for all six runs at the defaults (`MaxIterations=150`, `NumEnvs=1024`,
`SeedsPerConfig=1`), read from the TensorBoard event files in `OutputDir/runs/`. Every run hits
the 300-step episode cap by about iteration 50.*

![The report.html page: a ranked table of the six runs with a bar for each run's mean reward](.readme_images/report.png)

*`report.html` from the same job, as the `Aggregate` step writes it.*

```
Step 1  TrainSweep                        Step 2  Aggregate
  parameterSpace: lr x entropy x seed       dependsOn: TrainSweep
  ┌──────────────────────────────┐
  │ lr=0.001  ent=0.001  seed=1  │ ─┐
  │ lr=0.001  ent=0.005  seed=1  │  │
  │ lr=0.0005 ent=0.001  seed=1  │  │  parallel        results.csv
  │ lr=0.0005 ent=0.005  seed=1  │  ├──  across  ──▶   report.html
  │ lr=0.0001 ent=0.001  seed=1  │  │  workers         best_policy/
  │ lr=0.0001 ent=0.005  seed=1  │ ─┘
  └──────────────────────────────┘
  └──────────── OutputDir (job attachment output) ────────────┘
```

## Declared parameter space and reduce step

**A declared parameter space instead of a hand-rolled grid.** The `parameterSpace` block below
produces the task list, and the service schedules it:

```yaml
taskParameterDefinitions:
- name: LearningRate
  type: FLOAT
  range: [0.001, 0.0005, 0.0001]
- name: EntropyCoef
  type: FLOAT
  range: [0.001, 0.005]
- name: Seed
  type: INT
  range: "1-{{Param.SeedsPerConfig}}"
combination: "LearningRate * EntropyCoef * Seed"
```

The usual batch-array equivalent needs a grid-expansion script, a manifest uploaded to object storage,
index arithmetic inside the job to map an array index back to a combination, and a separate command
to collect results once everything finishes. Here the combinations are visible in the template, each
one is an independently retryable task, and `dependsOn` replaces the manual reduce.

How much of the sweep actually runs at once is a property of the fleet, not the job. On a fleet that
scales to one worker these six tasks run back to back; the scheduler spreads them as workers become
available, and nothing in the bundle changes either way.

**`dependsOn` as a reduce.** The aggregate step depends on `TrainSweep`, so it starts only when
every training task has finished. `dependsOn` is also the step's job attachments download list, and
it covers direct dependencies only. Listing `TrainSweep` there downloads every run's outputs to the
aggregate session.

For a linear robotics pipeline, see [MuJoCo sim-to-policy](../mujoco_sim_to_policy/). It generates
data, then finetunes an imitation-learning policy and renders it. This sample is the fan-out and reduce
counterpart, and it trains with reinforcement learning rather than imitation.

## Prerequisites

* A Deadline Cloud farm and queue with **job attachments configured**. The sample passes its scripts
  in, and its results back out, through job attachments.
* A **conda queue environment** on the queue that honors `CondaPackages` and `CondaChannels`, such as
  the default one the console creates or one from [`queue_environments/`](../../queue_environments/).
  The job sets `CondaPackages=isaaclab=3.0` and `CondaChannels=deadline-cloud-v2`. Keep
  `deadline-cloud-v2` named explicitly: on fleets created before the v2 alias existed,
  `deadline-cloud` can resolve to the legacy channel, which has no `isaaclab` package.
* A **Linux service-managed fleet with GPU workers and at least 64 GiB of memory**. Both steps
  require `amount.worker.memory >= 65536`, and the training step requires `amount.worker.gpu >= 1`.
  A fleet matches only if its whole capability range fits inside the step's, so set the fleet's
  minimum memory to 64 GiB or more.
* The fleet's GPU driver must be **`latest` or `grid:r595`**. Isaac Sim 6.2 does not run on the
  `grid:r580` driver branch.
* Workers need **outbound internet access** to NVIDIA's public asset bucket, from which Isaac Lab
  loads task assets at startup.
* The [Deadline Cloud CLI](https://pypi.org/project/deadline/) to submit, and optionally
  [`openjd-cli`](https://pypi.org/project/openjd-cli/) to validate locally.

The machine you submit from doesn't need a GPU.

## How it works

The queue's conda environment installs `isaaclab=3.0` once per worker session, and both steps run in
it: the package includes Isaac Sim 6.2, `rsl_rl`, Newton, Warp and TensorBoard. A job environment
points `TMPDIR`, the pip and uv caches, and the Warp kernel cache into the session directory,
because `/tmp` on a service-managed fleet worker is a 16 GiB tmpfs that counts against memory.

Before the first training task, a step environment runs `scripts/report_environment.py`, which
prints the Isaac Lab, Warp, Newton and PyTorch versions and fails if Warp doesn't find a CUDA device.
Without that check, Warp falls back to the CPU silently and the sweep's timings become meaningless.

Each training task runs `isaaclab train` with the `newton_mjwarp` preset and the task's
hyperparameters as Hydra overrides, writing into its own `runs/<slug>/` directory. Isaac Lab loads
the task's assets from Isaac Sim's default asset root over HTTPS.

### Camera-based training is out of scope

This sample trains from state observations without camera sensors.
A camera-conditioned policy needs Isaac Sim's RTX renderer, which in Isaac Sim 6.x is Real-Time
2.0: use DLSS or DLAA for antialiasing, since FXAA leaves heavy speckle. Checkpoints trained on
Isaac Lab 2.x are not a valid test of a 3.0 environment. Train and evaluate on 3.0.

## Run or submit

This job installs and runs NVIDIA Isaac Sim, so it does not start until you accept the NVIDIA
Omniverse License Agreement. Read the
[agreement](https://docs.isaacsim.omniverse.nvidia.com/6.2.0/common/NVIDIA_Omniverse_License_Agreement.html)
first, then set `AcceptNvidiaOmniverseLicense` to `true`. With the default `false`, every training
task fails with a message saying so.

```console
deadline bundle submit . -p AcceptNvidiaOmniverseLicense=true
```

Useful variants:

```console
# A larger, statistically meaningful sweep: 6 combinations x 3 seeds = 18 tasks.
deadline bundle submit . -p AcceptNvidiaOmniverseLicense=true -p SeedsPerConfig=3

# A fast smoke test. Finishes in a couple of minutes per task.
deadline bundle submit . -p AcceptNvidiaOmniverseLicense=true -p MaxIterations=5 -p NumEnvs=16

# Rank on episode length instead of reward.
deadline bundle submit . -p AcceptNvidiaOmniverseLicense=true -p RankMetric=Train/mean_episode_length
```

Validate the template and see the task list it expands to, without a farm:

```console
openjd check template.yaml
openjd summary template.yaml
openjd summary template.yaml -p SeedsPerConfig=3
```

At defaults `openjd summary` reports 7 tasks: 6 training tasks plus the aggregate.

### Render a rollout of the best policy

The sweep itself doesn't render. To record a video of the best policy, run `isaaclab play` in
the same conda environment on a GPU worker, with the job's `best_policy/` directory as input. The
`--video` option needs MoviePy 1.x and imageio-ffmpeg, which the `isaaclab` package doesn't
include, so install them beside the environment:

```bash
export OMNI_KIT_ACCEPT_EULA=YES   # only after accepting the NVIDIA Omniverse License Agreement
python -m pip install --target "$PWD/video-libs" "moviepy>=1.0.3,<2.0.0.dev0" imageio-ffmpeg
export PYTHONPATH="$PWD/video-libs"
mkdir -p logs/rsl_rl/cartpole_direct/best && cp best_policy/model_149.pt logs/rsl_rl/cartpole_direct/best/
isaaclab play --rl_library rsl_rl --task Isaac-Cartpole-Direct --num_envs 16 \
  --checkpoint logs/rsl_rl/cartpole_direct/best/model_149.pt --video --video_length 300
```

`isaaclab play` writes the clip to `logs/rsl_rl/cartpole_direct/best/videos/play/`. On an A10G worker this took
about 4 minutes, most of it Kit startup.

## Parameters and outputs

| Parameter | Default | Purpose |
|---|---|---|
| `ScriptsDir` | `scripts` | Environment report and aggregator. |
| `OutputDir` | `output` | All results. Flows back as a job attachment. |
| `Task` | `Isaac-Cartpole-Direct` | Gym id to train. |
| `NumEnvs` | `1024` | Parallel environments per run. The main throughput lever. |
| `MaxIterations` | `150` | PPO iterations per run. |
| `SeedsPerConfig` | `1` | Seeds per combination. Total tasks are 6 times this. |
| `RankMetric` | `Train/mean_reward` | TensorBoard tag used to rank runs. |
| `AcceptNvidiaOmniverseLicense` | `false` | Set to `true` to accept the NVIDIA Omniverse License Agreement. Required to run. |
| `CondaPackages` | `isaaclab=3.0` | Packages for the conda queue environment. |
| `CondaChannels` | `deadline-cloud-v2` | Channels for `CondaPackages`. |

Outputs under `OutputDir`:

```
runs/lr0.0005_ent0.001_seed1/
    config.json                                  hyperparameters, written before training starts
    logs/rsl_rl/cartpole_direct/<ts>_run/
        events.out.tfevents.*                    TensorBoard scalars
        model_0.pt  model_50.pt  model_59.pt     checkpoints at save_interval
        params/agent.yaml  params/env.yaml       the fully resolved configuration
results.csv                                      one ranked row per run
report.html                                      the same table with a bar chart, self-contained
best_policy/
    model_*.pt                                   the winning run's checkpoints
    metadata.json                                the hyperparameters and metrics that won
```

`<ts>` is a timestamp: `--run_name` is a *suffix* that rsl_rl appends to the run's start time, so the
directory is named like `2026-10-22_16-20-20_run`. The aggregator walks the tree rather than assuming
the name.

A run that doesn't produce metrics is reported as `no-metrics` and ranked last rather than failing the
aggregate step, so one diverged task does not cost you the other results.

A run at the defaults (`MaxIterations=150`, `NumEnvs=1024`) on A10G and L4 workers, ranked
by `Train/mean_reward`:

| rank | run | mean_reward | mean_episode_length | total_fps |
|---|---|---|---|---|
| 1 | `lr0.0005_ent0.001_seed1` | 4.9460 | 300.00 | 95,940 |
| 2 | `lr0.0001_ent0.001_seed1` | 4.9135 | 297.59 | 105,061 |
| 3 | `lr0.001_ent0.001_seed1` | 4.9117 | 297.60 | 97,157 |
| 4 | `lr0.0001_ent0.005_seed1` | 4.9107 | 298.02 | 95,622 |
| 5 | `lr0.001_ent0.005_seed1` | 4.8431 | 294.39 | 103,087 |
| 6 | `lr0.0005_ent0.005_seed1` | 4.7518 | 288.44 | 100,079 |

That spread is not a finding. Cartpole is solved well before 150 iterations, so episode length sits
at or near its 300-step cap and every configuration scores about the same; the gaps are within
single-seed noise. Raise `SeedsPerConfig` to separate a hyperparameter effect from seed variance, or point
`Task` at a task that is not already solved.

### Changing the task

`Task` accepts any Isaac Lab gym id. Hyperparameter names are specific to the `rsl_rl` PPO
configuration (`agent.algorithm.learning_rate`, `agent.algorithm.entropy_coef`). Another RL library,
selected with `--rl_library`, exposes a different configuration tree.

## Security, cost, and cleanup

**Cost.** Six GPU tasks at defaults plus one short aggregate task. Measured on g5.4xlarge (A10G) and
gr6.4xlarge (L4) workers, each training task took 1.5 to 2.5 minutes, and the whole job took 6 minutes
on six workers. Per session, the conda queue environment took about 80 seconds to create the
`isaaclab` environment on a worker that had not run it before (about 10 seconds on one that had),
and the first PPO iteration takes about 25 seconds longer than the rest while Warp compiles its CUDA
kernels. Raising `SeedsPerConfig` multiplies GPU time linearly.

**A persistent volume removes most of the repeated setup.** On a fleet with
`persistentVolumeConfiguration`, point `WARP_CACHE_PATH` and the conda environment cache at the mount
and both costs are paid once.

**Licensing.** Isaac Lab is BSD-3-Clause; Newton, Warp, and MuJoCo Warp are Apache-2.0. The `isaaclab`
conda package also contains NVIDIA Isaac Sim, which is governed by the
[NVIDIA Omniverse License Agreement](https://docs.isaacsim.omniverse.nvidia.com/6.2.0/common/NVIDIA_Omniverse_License_Agreement.html).
The template does not accept that agreement for you: you accept it by setting
`AcceptNvidiaOmniverseLicense` to `true`. Task assets load at runtime from NVIDIA's public bucket under
NVIDIA's terms. This sample redistributes no NVIDIA software or assets.

**Cleanup.** Everything the job writes lands under `OutputDir` in job attachments. Delete the job and
its attachments when you are done. The job creates resources only inside the farm.
