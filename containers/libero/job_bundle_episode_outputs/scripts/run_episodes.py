"""Run a contiguous range of LIBERO episodes with lerobot-eval and report one set of
output values per episode.

lerobot-eval always starts counting at episode 0: the LIBERO start state, the seed and the
video file names all follow the position of an episode in the process. This script makes
them follow the episode number instead, so episode 12 is the same episode whether it runs
in a chunk of 0-49 or a chunk of 10-19:

- LIBERO start state: each simulator starts at `first episode + its index` instead of its
  index (`LiberoEnv.init_state_id`).
- Seed: the run starts at `base seed + first episode`, so episode k gets `base seed + k`.
- Outputs: every line names its episode with a task selector, for example
  `openjd_output_var: Success[12]=true`.

Everything after `--` is passed to lerobot-eval unchanged.
"""

import argparse
import hashlib
import json
import os
import sys

import numpy as np
from lerobot.envs.libero import LiberoEnv

# Read from the environment because lerobot-eval steps the simulators in subprocesses.
# They import this file again, which applies the two patches below, and they inherit
# the environment.
OFFSET_ENV = "LIBERO_EPISODE_OFFSET"
BASE_SEED_ENV = "LIBERO_BASE_SEED"
STATE_LOG_ENV = "LIBERO_START_STATE_LOG"

_init = LiberoEnv.__init__
_reset = LiberoEnv.reset


def init_with_offset(self, *args, **kwargs):
    _init(self, *args, **kwargs)
    self.init_state_id += int(os.environ.get(OFFSET_ENV, "0"))


def reset_and_record(self, seed=None, **kwargs):
    """Record which start state a new episode uses. lerobot-eval seeds each new episode."""
    state = None
    if seed is not None and self.init_states and self._init_states is not None:
        state = self.init_state_id % len(self._init_states)
    result = _reset(self, seed=seed, **kwargs)
    log_path = os.environ.get(STATE_LOG_ENV)
    if state is not None and log_path:
        record = {
            "episode": int(seed) - int(os.environ[BASE_SEED_ENV]),
            "init_state": state,
            "init_state_count": len(self._init_states),
            "seed": int(seed),
            "state_sha1": hashlib.sha1(np.asarray(self._init_states[state]).tobytes()).hexdigest()[:12],
        }
        with open(log_path, "a") as f:
            f.write(json.dumps(record) + "\n")
        print(f"start_state: {json.dumps(record)}", flush=True)
    return result


LiberoEnv.__init__ = init_with_offset
LiberoEnv.reset = reset_and_record


def parse_range(text):
    """'10-19' -> (10, 19) and '7' -> (7, 7). A chunk must be one contiguous range."""
    first, dash, last = text.partition("-")
    try:
        first = int(first)
        last = int(last) if dash else first
        if last < first:
            raise ValueError
    except ValueError:
        sys.exit(f"Episodes must be one contiguous range such as 10-19, got {text!r}")
    return first, last


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--episodes", required=True, help="Contiguous range, for example 10-19")
    parser.add_argument("--suite", required=True)
    parser.add_argument("--task-id", type=int, required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--base-seed", type=int, default=1000)
    args, eval_args = parser.parse_known_args()
    first, last = parse_range(args.episodes)
    count = last - first + 1

    output_dir = os.path.abspath(args.output_dir)
    os.makedirs(output_dir, exist_ok=True)
    state_log = os.path.join(output_dir, "start_states.jsonl")
    # Start empty so a retried chunk doesn't mix records from an earlier attempt.
    open(state_log, "w").close()
    os.environ[OFFSET_ENV] = str(first)
    os.environ[BASE_SEED_ENV] = str(args.base_seed)
    os.environ[STATE_LOG_ENV] = state_log

    from lerobot.scripts.lerobot_eval import main as lerobot_eval

    eval_dir = os.path.join(output_dir, "eval")
    sys.argv = [
        "lerobot-eval",
        "--env.type=libero",
        f"--env.task={args.suite}",
        f"--env.task_ids=[{args.task_id}]",
        "--env.max_parallel_tasks=1",
        f"--eval.n_episodes={count}",
        f"--seed={args.base_seed + first}",
        f"--output_dir={eval_dir}",
        *[a for a in eval_args if a != "--"],
    ]
    lerobot_eval()

    with open(os.path.join(eval_dir, "eval_info.json")) as f:
        metrics = json.load(f)["per_task"][0]["metrics"]
    with open(state_log) as f:
        states = {r["episode"]: r for r in map(json.loads, f)}
    # lerobot-eval names a video by the episode's position in this process.
    videos = {
        first + int(os.path.splitext(path)[0].rsplit("_", 1)[1]): os.path.abspath(path)
        for path in metrics.get("video_paths", [])
    }

    if len(metrics["successes"]) != count:
        sys.exit(f"Expected {count} episode results, got {len(metrics['successes'])}")
    for episode in range(first, last + 1):
        state = states.get(episode)
        if state is None or state["init_state"] != episode % state["init_state_count"]:
            sys.exit(f"Episode {episode} did not start from LIBERO start state {episode}: {state}")

    for i in range(count):
        episode = first + i
        print(f"openjd_output_var: Success[{episode}]={json.dumps(bool(metrics['successes'][i]))}")
        print(f"openjd_output_var: SumReward[{episode}]={float(metrics['sum_rewards'][i])}")
        print(f"openjd_output_var: MaxReward[{episode}]={float(metrics['max_rewards'][i])}")
        print(f"openjd_output_var: InitState[{episode}]={states[episode]['init_state']}")
        # lerobot-eval records a video for the first 10 episodes of a process only. An
        # episode without one reports no Video line, and its value is an empty list.
        if episode in videos:
            print(f"openjd_output_var: Video[{episode}]={json.dumps(videos[episode])}")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
