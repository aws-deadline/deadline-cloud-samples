# LIBERO policy evaluation, one task per episode (draft)

A variant of the [LIBERO policy evaluation](../README.md) job bundle that makes every episode its own
task and reports each episode's result as typed output values instead of files to parse. Choose it to
try output variables for Steps, a draft addition to
[Open Job Description](https://github.com/OpenJobDescription/openjd-specifications/wiki), on a real
evaluation.

> **This bundle is a draft.** It needs an Open Job Description runtime that implements draft RFC 0012
> (output variables for Steps) and the draft `CONTROL_FLOW` extension that the RFC belongs to. The
> released `openjd` CLI (0.8.0) rejects the template with
> `Unsupported extension names: CONTROL_FLOW, ENV_PARAMS`. The bundle has not been submitted to AWS
> Deadline Cloud. To evaluate a policy on Deadline Cloud, use the [`job_bundle`](../job_bundle/)
> next to this one.

## Features

- **One task per episode.** `Suite`, `TaskId` and `Episode` are task parameters. `Episode` has the
  type `CHUNK[INT]`. The runtime passes the script a range of episodes, such as `10-19`, and one
  `lerobot-eval` process runs the range, `BatchSize` episodes at a time in parallel.
- **Output values for each episode.** The `Eval` step declares `outputVariables`. The script prints
  one line for each episode and variable, and names the episode in brackets:

  ```text
  openjd_output_var: Success[12]=true
  openjd_output_var: SumReward[12]=1.0
  openjd_output_var: Video[12]="/path/to/output/libero_spatial/task_0/episodes_10-19/eval/videos/libero_spatial_0/eval_episode_2.mp4"
  ```

- **A value that can be missing.** `Video` is a `LIST[PATH]` with `collect: APPEND`. An episode with
  a video reports one path. An episode without one reports no `Video` line, and its value is the
  empty list `[]`.
- **Job outputs.** `jobOutputDefinitions` computes `SuccessRate`, `AvgSumReward` and `EpisodeCount`
  from the per-episode values. The job doesn't have an aggregation step.
- **Episodes that don't depend on chunking.** Episode `k` uses LIBERO start state `k` and seed
  `1000 + k`, whichever chunk runs it. Plain `lerobot-eval` starts every process at start state 0.

## Prerequisites

- The libero-eval-gpu image from the [parent sample's Setup](../README.md#setup).
- An Open Job Description runtime that implements draft RFC 0012, with its `openjd` command
  available inside the image. The template lists the extensions it uses: `EXPR`, `ENV_PARAMS`,
  `CONTROL_FLOW` and `TASK_CHUNKING`.
- A GPU for the default `Device=cuda`, or `-p Device=cpu` to run the policy on the CPU. The runs
  described here used the CPU. This bundle has not run on a GPU yet.

## How it works

1. The runtime splits the episodes of each suite and LIBERO task into chunks of `EpisodesPerChunk`
   and runs the step's script once for each chunk.
2. The script calls [`scripts/run_episodes.py`](scripts/run_episodes.py) with the chunk's range. It
   starts `lerobot-eval` in the same process after changing two things: each simulator begins at
   LIBERO start state `first episode + its index`, and the seed begins at `1000 + first episode`.
3. Each time an episode starts, `run_episodes.py` records the start state it used in
   `start_states.jsonl` and in the log. The chunk fails if an episode started from another state.
4. When `lerobot-eval` finishes, `run_episodes.py` reads `eval_info.json` and prints the
   `openjd_output_var` lines. The runtime checks each value against its declaration, and it keeps
   the values only if the chunk succeeds.

`lerobot-eval` names a video by the episode's position in its process, so the video of episode 12
in chunk `10-19` is `eval_episode_2.mp4`. The `Video` output value is what ties a file to its episode.

## Run

Run the job inside the image, with this directory mounted and the runtime's `openjd` on the `PATH`.
The command below mounts a Linux `openjd` binary of the runtime into the container. It evaluates
`lerobot/smolvla_libero` on one LIBERO task, 4 episodes in chunks of 2, on the CPU:

```console
cd containers/libero/job_bundle_episode_outputs
OPENJD=<path-to-openjd-binary>

docker run --rm -v "$PWD:/work" -w /work -v "$OPENJD:/usr/local/bin/openjd:ro" \
  libero-eval-gpu:0.6.1-mj3.3.7 \
  openjd run template.yaml \
    -p PolicyPath=lerobot/smolvla_libero -p ControlMode=relative -p EpisodeLength=0 \
    -p CameraFlags=camera_mapping -p Device=cpu \
    -p 'Suites=["libero_spatial"]' -p TaskIds=0 -p Episodes=4 -p EpisodesPerChunk=2
```

The job writes its files to `output/` in this directory. The image's user is root, so with rootful
Docker those files belong to root. On a 48-core CPU host the command took about 3 minutes.

For a larger run, 2 LIBERO tasks with 20 episodes each in chunks of 10, change the last line to
`-p 'Suites=["libero_spatial"]' -p TaskIds=0-1 -p Episodes=20 -p EpisodesPerChunk=10`. The log
below is from such a job, started with a different `docker` command and its own `OutputDir`. It
shows the start state of each episode, then the values the runtime keeps. The time stamps are left
out, and `...` marks skipped lines:

```text
Episode(CHUNK[INT]) = 10-19
...
start_state: {"episode": 12, "init_state": 12, "init_state_count": 50, "seed": 1012, "state_sha1": "57a641cd4148"}
...
Output Success[12] = true
Output SumReward[12] = 1.0
Output MaxReward[12] = 1.0
Output InitState[12] = 12
...
Job output SuccessRate = 65.0 %
Job output AvgSumReward = 0.65
Job output EpisodeCount = 40
```

That job took 6.5 minutes on a 48-core CPU host: 4 chunks of about 100 seconds each.

To see an episode without a video, run all 20 episodes of a LIBERO task in one chunk with
`-p EpisodesPerChunk=20`. `lerobot-eval` records the first 10 episodes of a process, so episodes 10
to 19 report `Output Video[10] = []`.

## Parameters and outputs

The parameters match the [parent sample](../README.md#parameters-and-outputs), with these differences:

| Parameter | Default | Meaning |
|---|---|---|
| `Suites` | all four | LIBERO suites to run, as a list |
| `Episodes` | `10` | Episodes per LIBERO task. Episode `k` uses start state `k` |
| `EpisodesPerChunk` | `10` | Episodes that one `lerobot-eval` process runs |
| `Device` | `cuda` | `cpu` runs the policy without a GPU |

The bundle has no `DockerImage`, `MinSuccessRate` or `RunName` parameter and no `Aggregate` step.

Output variables of the `Eval` step, one value per episode:

| Name | Type | Meaning |
|---|---|---|
| `Success` | `BOOL` | Whether the episode succeeded |
| `SumReward` | `FLOAT` | Sum of the rewards over the episode |
| `MaxReward` | `FLOAT` | Largest single reward in the episode |
| `InitState` | `INT` | Index of the LIBERO start state the episode used |
| `Video` | `LIST[PATH]` | Video of the episode, or `[]` when none was recorded |

Job outputs:

| Name | Type | Meaning |
|---|---|---|
| `SuccessRate` | `FLOAT`, in `%` | Share of episodes that succeeded |
| `AvgSumReward` | `FLOAT` | Mean of `SumReward` over all episodes |
| `EpisodeCount` | `INT` | Number of episodes |

Files:

```text
output/<suite>/task_<n>/episodes_<first>-<last>/
├── eval/eval_info.json      per-episode results, from lerobot-eval
├── eval/videos/...          rollout videos of the chunk's first 10 episodes
└── start_states.jsonl       the LIBERO start state each episode used
```

## Limits

- **Chunks are contiguous ranges.** `run_episodes.py` runs `first` to `last` and fails on any other
  selection.
- **Videos depend on the chunk size.** Only the first 10 episodes of a chunk have one.
- **A failed chunk has no output values.** `run_episodes.py` prints the values after `lerobot-eval`
  returns. If `lerobot-eval` fails, the script prints none. Episodes that finished before the
  failure have no values either.
- **Scores can differ between chunk sizes.** The start state and the simulator seed follow the
  episode. `lerobot-eval` also seeds its other random generators once for each process, from the
  chunk's first episode. An episode can end differently when it runs in a different chunk. In the
  larger CPU run, 2 of the 40 episodes changed result between chunks of 10 and chunks of 20.
- **LIBERO has 50 start states for each task.** `Episodes` stops at 50.

For how CPU and GPU scores differ, see [Comparing scores](../README.md#comparing-scores) in the
parent sample. For image licensing and cost, see its
[Security, cost, and cleanup](../README.md#security-cost-and-cleanup) section.

## Related resources

- [LIBERO policy evaluation](../README.md), the bundle that runs on Deadline Cloud today
- [Task chunking job bundles](../../../job_bundles/task_chunking/), for `CHUNK[INT]` without output variables
- [Open Job Description specification](https://github.com/OpenJobDescription/openjd-specifications/wiki)
