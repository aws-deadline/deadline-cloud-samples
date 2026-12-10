# Quest 3 capture to evaluated GR00T policy

One job that takes Meta Quest 3 hand-tracking demonstrations all the way to a humanoid robot
policy scored in simulation. It turns the takes into Fourier GR1T2 robot episodes verified in
Isaac Lab 3.0, generates more episodes from them, fine-tunes
[NVIDIA Isaac GR00T N1.7](https://huggingface.co/nvidia/GR00T-N1.7-3B), evaluates the policy closed loop
in Isaac Sim 6.2, and writes an HTML report. Choose it when you want a complete, runnable
real-to-sim-to-policy pipeline on AWS Deadline Cloud to adapt to your own task.

Beyond the farm, it doesn't need setup: by default the job writes synthetic Quest takes of the
sample task, so you don't need a headset for a first run. To record your own takes, see
[Use your own Quest takes](#use-your-own-quest-takes).

## Example output

| Quest 3 hand tracking | The GR1T2 robot in Isaac Sim | The fine-tuned policy, evaluated |
|---|---|---|
| ![A hand with tracked joints carries the cube toward the trophy base](.readme_images/quest3-hand-tracking.jpg) | ![The GR1T2 humanoid at the table with the cube and trophy base](.readme_images/gr1t2-in-isaac-sim.jpg) | ![The robot's view as the policy picks up the cube and places it in the base](.readme_images/policy-evaluation.gif) |

The sample task is to pick up a 46 mm cube from one of six spots and place it corner-down in the socket of a
hexagonal trophy base. The job's outputs include the annotated LeRobot datasets, each verified
episode's MP4 and robot trajectory, the fine-tuned checkpoint, per-episode evaluation videos and
`report/report/report.html`.

## Features

* A 16-step pipeline in one Open Job Description template, with each step's `dependsOn` listing
  every step whose outputs it reads. A step downloads only the outputs of its direct
  dependencies, so a step that reads two producers lists both.
* Fan-out where the work is parallel: one task per take, per clip, per recovery shard and per
  evaluation shard, on GPU and CPU workers in the same job.
* Isaac Lab 3.0 and Isaac Sim 6.2 from the `isaaclab` conda package in Deadline Cloud's managed
  `deadline-cloud-v2` channel.
* Licenses that you accept, never the job: two parameters that default to `false` gate every step
  that starts Isaac Sim or uses the GR00T model.
* An optional Hugging Face token read from AWS Secrets Manager on the worker and redacted in logs.

## How it works

| Step | Worker | What it does |
|---|---|---|
| robot: Prepare Robot Kit | CPU | Downloads the GR1T2 robot and hand files from their public sources (pinned by SHA-256 in `scripts/robot_assets.lock.json`) and derives the arm IK model. |
| annotate: Make Sample Sessions | CPU | With **Sessions folder** empty, writes synthetic takes to `OutputDir/sample_sessions`. Otherwise does nothing. |
| annotate: Structure Demonstrations | CPU, per take | Puts head and hand poses in the task frame and finds the grasp and release. Writes a tracking-quality score and a demonstration file. |
| annotate: Check Data Quality | CPU | A LeRobot v3.0 dataset of the takes and an HTML quality report. |
| augment: Retarget to Robot | CPU, per clip | Maps the hand motion to GR1T2 joint targets. The human take sets the timing and approach, and a planner adds the grasp, turn and insertion. |
| augment: Validate in Simulation | GPU, per clip | Replays each plan in Isaac Lab and keeps the ones that leave the cube in the socket at the end. |
| augment: Generate Synthetic Data | GPU, per clip | New cube start poses for each verified clip, re-planned and verified in Isaac Lab. |
| augment: Assemble Training Dataset | CPU | A LeRobot dataset of every verified episode. |
| recovery: Generate, Assemble, Merge | GPU then CPU | DART recovery episodes. Joints are perturbed before the grasp or after it, and an episode is kept when the robot recovers and places the cube in the socket. |
| train: Curate Data | CPU | Converts and merges the datasets for GR00T. |
| train: Fine-tune Foundation Model | GPU | Fine-tunes GR00T N1.7 on one GPU and exports `train/checkpoint/`. |
| evaluate: Evaluate Policy in Simulation | GPU, per shard | Runs the policy closed loop in Isaac Sim from held-out cube start poses. |
| evaluate: Summarize Evaluation, report: Report Results | CPU | `evaluate/eval_summary.json` and the HTML report. |

The steps run in a conda environment of `isaaclab=3.0` from `deadline-cloud-v2`. They add
the Python packages the conda package lacks into a cached venv (from PyPI, pinned in
`scripts/requirements/`), and the GR00T steps build a separate Python 3.12 venv for
[Isaac-GR00T](https://github.com/NVIDIA/Isaac-GR00T). The first task on a fresh worker spends
several minutes building them. Later tasks on the same worker reuse them.

The GR00T inputs are downloaded on the worker by `scripts/gr00t_fetch.py`, only in the Fine-tune
and Evaluate steps and only after the license check passes:

* the model checkpoint, `Gr00tModelId` at `Gr00tModelRevision`, from Hugging Face;
* the VLM backbone's config and tokenizer files (no weights), `Gr00tBackboneConfigId`. The job uses
  the ungated `Qwen/Qwen3-VL-2B-Instruct` files instead of the gated `nvidia/Cosmos-Reason2-2B`,
  because every backbone weight comes from the GR00T checkpoint;
* the Isaac-GR00T source at `IsaacGr00tCommit`, from GitHub.

Training and evaluation then run with the Hugging Face Hub offline. The fine-tuned checkpoint holds
only the tuned layers and records the base model and revision it needs.

## Prerequisites

* A Deadline Cloud farm and queue with job attachments, and a queue environment that creates conda
  environments from the `CondaPackages` and `CondaChannels` job parameters, such as the default
  conda queue environment that the Deadline Cloud console creates.
* A Linux service-managed fleet for the GPU steps:
  * NVIDIA GPUs with 24 GB or more (L4, A10G or L40S), 8 or more vCPUs, and at least
    64 GiB of memory. Fine-tune runs out of shared memory on 32 GiB workers.
  * The NVIDIA driver set to `latest` or `grid:r595`. Isaac Sim 6.2 doesn't run on the 580 driver
    series.
  * A maximum worker count of a few workers or more, so the per-clip and per-shard tasks run in
    parallel.
* CPU steps can run on the same fleet or on a cheaper CPU fleet in the same queue. They need
  Linux x86_64, 2 to 4 vCPUs and up to 16 GiB of memory.
* Outbound internet access from the workers to PyPI, GitHub, Hugging Face and NVIDIA's
  Omniverse asset server.
* The [Deadline Cloud CLI](https://docs.aws.amazon.com/deadline-cloud/latest/developerguide/submit-jobs-how.html)
  (`pip install deadline`), or the
  [Deadline Cloud for Isaac Sim](../../README.md) app.

### Licenses you must accept

The job never accepts a license on your behalf. Read the terms, and set each parameter to `true`
only if you accept them:

| Parameter | Terms | Steps that fail while it is `false` |
|---|---|---|
| `AcceptNvidiaOmniverseLicense` | [NVIDIA Omniverse License Agreement](https://docs.omniverse.nvidia.com/dev-guide/latest/common/NVIDIA_Omniverse_License_Agreement.html) for Isaac Sim and Omniverse Kit | Validate in Simulation, Generate Synthetic Data, Generate Recovery Data, Evaluate Policy in Simulation |
| `AcceptNvidiaGr00tModelLicense` | The license on the [nvidia/GR00T-N1.7-3B model card](https://huggingface.co/nvidia/GR00T-N1.7-3B). The model's backbone is `nvidia/Cosmos-Reason2-2B`. | Fine-tune Foundation Model, Evaluate Policy in Simulation |

A gated step exits with an error that links the terms before it starts Isaac Sim or downloads
anything. With `AcceptNvidiaOmniverseLicense=true` the steps that start Isaac Sim set
`OMNI_KIT_ACCEPT_EULA=YES`, and NVIDIA's usage data collection stays off. The fine-tuned checkpoint
is a derivative of the GR00T model and is subject to the same license (see the checkpoint's
`LICENSE-NOTE.md`). If you change `Gr00tModelId` or `Gr00tBackboneConfigId` to a gated
Hugging Face repository, accept its terms on Hugging Face with your own account and set
`HuggingFaceTokenSecret`.

The robot files that Prepare Robot Kit downloads are covered by NVIDIA's Isaac Sim asset terms
(the GR1T2 robot is by Fourier Intelligence) and Isaac Lab's BSD-3-Clause license. Each source and
license is listed in `scripts/robot_assets.lock.json`.

## Run or submit

Create a new, empty output folder with one file in it. Deadline Cloud uploads `OutputDir` with the
job, and an empty folder isn't uploaded at all, so later steps wouldn't receive earlier steps'
outputs.

```console
mkdir -p ~/quest3-to-policy/run1 && touch ~/quest3-to-policy/run1/.keep
```

After you read and accept both licenses, submit the quick run from the repository root:

```console
deadline bundle submit job_bundles/custom_submitters/isaac_sim/examples/quest3_to_policy \
  -p OutputDir="$HOME/quest3-to-policy/run1" \
  -p AcceptNvidiaOmniverseLicense=true \
  -p AcceptNvidiaGr00tModelLicense=true
```

Or open the bundle with `deadline bundle gui-submit`, or pick it in the app's **Submit** tab after
adding the `examples/` folder to its bundle folders. Download the results when the job finishes:

```console
deadline job download-output --job-id <job-id>
```

The app's **Job outputs** tab lists the datasets, the checkpoint, the evaluation summary and
every episode's trajectory. Connected to Isaac Sim, it replays a trajectory on a GR1T2 robot in your
open stage.

### Quick run and full run

The defaults are a quick run with four synthetic takes, two generated start poses per clip, a
1,500-step fine-tune and six evaluation episodes. It shows the whole pipeline working, but a policy trained
this briefly on this little data isn't expected to place the cube reliably. Its hand motions are
also jerky, so many quick-run episodes end with the evaluation's `explosion` category, where a finger
joint becomes unstable in the physics simulation. A fully trained policy moves smoothly enough that
such failures are rare. For a better policy, record more takes and scale up the data, training and evaluation:

| Parameter | Quick run (default) | Full run |
|---|---|---|
| `NumClips` | 4 | 48 |
| `augment_AugSamplesPerClip` | 2 | 28 |
| `recovery_DartShards` | 2 | 40 |
| `recovery_DartReachPerSource`, `recovery_DartCarryPerSource` | 1, 1 | 3, 4 |
| `recovery_DartAugPerClip` | 1 | 8 |
| `train_MaxSteps` | 1500 | 30000 |
| `train_StepTimeoutSeconds` | 43200 | 57600 |
| `evaluate_NumScenarioShards`, `evaluate_NumSeeds` | 2, 1 | 28, 2 |
| `evaluate_EpisodesPerShard` | 3 | 1 |

The full-run fine-tune takes several hours on one L4 GPU.

## Use your own Quest takes

Record takes with the [Quest 3 hand ingest](../quest3_hand_ingest/README.md) example's
`quest-capture` format, then set **Sessions folder** (`annotate_SessionsDir`) to the folder that
holds them and `NumClips` to the number of takes. For this task:

* Calibrate the task frame to the trophy base: origin at the bottom center of the base, +X to
  your right, +Y away from you, +Z up.
* Put the cube start spot in each take's folder name, such as `trial_07_spot3`. The sessions folder's
  `scene.json` maps the spot number to the cube's start position. Copy the one from a sample run
  (`OutputDir/sample_sessions/scene.json`), or write one with
  `python scripts/make_sample_sessions.py --task trophy --out <folder>`.
* Pick the cube up with your right hand, turn it corner-down and let go of it in the socket.

Check Data Quality flags takes with poor tracking in `annotate/qc_report/index.html`. They are
kept in the dataset but not retargeted. To train for a different object or robot, replace
`trophy_scene/`, `scripts/trophy_task/` and the grasp library, and keep the step structure.

## Parameters and outputs

The template groups its parameters by stage, and each has a description in the submit dialog. The
ones you are most likely to change:

| Parameter | Default | Meaning |
|---|---|---|
| `OutputDir` | | New folder with one file in it. Receives every step's outputs. |
| `annotate_SessionsDir` | empty | Your takes. Empty uses synthetic takes. |
| `NumClips` | 4 | Takes to process |
| `train_MaxSteps` | 1500 | Fine-tune optimizer steps |
| `train_TuneBackbone` | `none` | `visual` or `visual+top4` also fine-tunes vision layers (needs a 45 GB GPU, see `train_GpuMemoryMiB`) |
| `evaluate_NumScenarioShards`, `evaluate_NumSeeds`, `evaluate_EpisodesPerShard` | 2, 1, 3 | Evaluation size |
| `Gr00tModelId`, `Gr00tModelRevision` | `nvidia/GR00T-N1.7-3B` at a pinned commit | Base model |
| `HuggingFaceTokenSecret` | empty | Optional Secrets Manager secret with a Hugging Face token |
| `AcceptNvidiaOmniverseLicense`, `AcceptNvidiaGr00tModelLicense` | `false` | See [Licenses you must accept](#licenses-you-must-accept) |
| `CondaPackages`, `CondaChannels` | `isaaclab=3.0`, `deadline-cloud-v2` | Software environment |

Under `OutputDir`:

| Folder | Contents |
|---|---|
| `sample_sessions/` | The synthetic takes, when `annotate_SessionsDir` is empty |
| `robot_kit/` | The GR1T2 URDF, collision meshes and task files |
| `annotate/` | `dataset/` (LeRobot v3.0) and `qc_report/` |
| `augment/` | Retarget plans, verified replays with videos, `trajectories/*.trajectory.npz` and `dataset/` |
| `recovery/` | DART recovery episodes and `dataset/` |
| `train/` | `checkpoint/` (with `checkpoint.json` and `LICENSE-NOTE.md`) and `train_summary.json` |
| `evaluate/` | `eval_summary.json` and `eval_results/` (episode CSV and videos) |
| `report/` | `report/report.html`, with the evaluation videos it shows |

Each step also writes `logs/` (one log per phase) in its folder.

## Security, cost, and cleanup

* **Hugging Face token.** The default models aren't gated, and the job doesn't need a token for them. To use one,
  store it in AWS Secrets Manager as plain text or as JSON with an `HF_TOKEN` or `token` key, and set
  `HuggingFaceTokenSecret` to the secret's name or ARN. A job environment reads it with the queue
  role and exports it as `HF_TOKEN` with `openjd_redacted_env`, so it's redacted in the session
  logs. Only the fine-tune and evaluate steps read it, and each unsets it after its download.
  Other processes on the worker can still read it while the download runs.
  Allow the queue role to read the secret:

  ```json
  {
    "Effect": "Allow",
    "Action": "secretsmanager:GetSecretValue",
    "Resource": "arn:aws:secretsmanager:<region>:<account-id>:secret:<secret-name>-*"
  }
  ```

  For a secret encrypted with a customer managed key, also allow `kms:Decrypt` on that key.
* **Downloads.** Each download is pinned: robot files, tarballs and wheel URLs by SHA-256, other
  Python packages by version, the models and Isaac-GR00T by commit.
* **Cost.** The GPU steps are billed per worker-second. The quick run uses a few GPU workers for
  part of the job. The full run uses many more GPU hours, mostly in data generation, fine-tuning
  and evaluation. Set the fleet's maximum worker count to cap spend, and scale the fleet's
  minimum to 0 when you're done.
* **Cleanup.** Job outputs stay in the queue's job attachments bucket until you delete them. The
  cached environments and model downloads stay on each worker until the worker shuts down.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| A step fails at once with `ERROR: this step starts Isaac Sim ...` or `... the NVIDIA GR00T model ...` | The license parameter is `false`. Read the terms and resubmit with it set to `true`. |
| Later steps fail on missing inputs while earlier steps succeeded | `OutputDir` was empty at submission, so it wasn't uploaded. Add a file to it and resubmit. |
| GPU steps stay `NOT_COMPATIBLE` or never start | The fleet doesn't offer 64 GiB of memory, 8 vCPUs and a GPU. |
| Isaac Sim crashes as it starts | The fleet's NVIDIA driver is older than the 595 series. |
| `No space left on device` | A disk-heavy step used `/tmp` (a 16 GiB in-memory file system on service-managed workers). The job points `TMPDIR` and caches at disk. Check custom changes for hard-coded `/tmp` paths. |
| Fine-tune dies with `Bus error` in a DataLoader worker | Worker memory below 64 GiB |
| Validate in Simulation doesn't keep any clips (`"seated_stays": false` in `augment/replay_variants/<clip>/*/verify.json`) | Your takes don't reach the cube or the socket in the task frame. Check the calibration and the `scene.json` spots. |
| Evaluate fails with a sim-settings parity error | The training data's `meta/simulation.json` differs from the evaluation's settings. Evaluate always uses the default `Sim_BaseFriction` and `Sim_Mimic`, and `evaluate_SimSettingsFile` may come from another run. |
| The policy scores 0% | Run Evaluate with `evaluate_Mode=teacher_forced` and `evaluate_DiagnosticDir` set to the training clips (`augment/retarget/`). If those clips don't seat either, the simulator doesn't reproduce the data. |
| A GPU step fails with `ERROR_DEVICE_LOST` (exit 75) | Isaac Sim lost the GPU. The task fails, and Deadline Cloud's task retries rerun it. |

Each step writes `logs/<phase>.log` under its output folder, and the session logs in Deadline Cloud
Monitor show every command.

## Related resources

* [Deadline Cloud for Isaac Sim](../../README.md): submit this bundle and load its outputs in Isaac Sim.
* [Quest 3 hand tracking to LeRobot](../quest3_hand_ingest/README.md): the capture format and a CPU-only first job.
* [Isaac-GR00T](https://github.com/NVIDIA/Isaac-GR00T) and the [GR00T N1.7 model card](https://huggingface.co/nvidia/GR00T-N1.7-3B).
* [Isaac Lab](https://isaac-sim.github.io/IsaacLab/).
* [Deadline Cloud developer guide: job bundles](https://docs.aws.amazon.com/deadline-cloud/latest/developerguide/build-job-bundle.html).
