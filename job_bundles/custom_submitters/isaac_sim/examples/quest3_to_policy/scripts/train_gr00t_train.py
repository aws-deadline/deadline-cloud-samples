#!/usr/bin/env python3
"""train_gr00t step 2 (Fine-tune): fine-tune a GR00T N1.7 base model (default nvidia/GR00T-N1.7-3B @ 2fc962b,
downloaded by gr00t_fetch.py) on Curate's merged dataset mixture on ONE GPU, then export a compact checkpoint (with checkpoint.json)
and train_summary.json, and publish the training metrics through the step harness (PAI_METRICS_FILE -> EMF).

Ported from a standalone fine-tune script (identical training; deltas for this workload:
--base-model-id/--base-revision instead of constants, checkpoint.json, harness metrics, a generic LICENSE-NOTE).

Same pipeline as Isaac-GR00T 1b4a642's gr00t/experiment/launch_finetune.py (identical config construction, its
``experiment.run``, Gr00tTrainer, data pipeline and augmentations), with these deliberate deltas, all recorded in
train_summary.json:

  * offline: train_gr00t_offline.install() (no Hub; backbone built config-only, every weight from the GR00T checkpoint);
  * memory, so it fits a 24 GB A10G / L4 (the fleet can also hand out a 48 GB L40S; same settings):
      - frozen VLM backbone (tune_llm = tune_visual = False, the launch_finetune default) held in bf16
        (load_bf16=True; launch_finetune keeps it fp32): 3.7 GB instead of 7.3 GB;
      - paged 8-bit AdamW (bitsandbytes) instead of fp32 AdamW for the 1.62 B trainable action-head parameters
        (projector + DiT + VL self-attention): 3.2 GB of optimizer state instead of 13 GB;
      - bf16 autocast (Isaac-GR00T default), PYTORCH_CUDA_ALLOC_CONF=expandable_segments;
      - per-step batch x gradient accumulation = global batch (default 12 x 1, the NVIDIA blog recipe);
      - gradient checkpointing is NOT used: at 1b4a642 the DiT never calls torch.utils.checkpoint (its
        gradient_checkpointing flag is unused) and the frozen backbone stores no activations, so HF's flag would
        only wrap the frozen Qwen3-VL in checkpointing for nothing. Peak memory is measured and reported instead;
  * no full-model checkpoints during training (10 GB each): the trained action head is exported every
    --export-every steps and at the end as a bf16 DELTA checkpoint (action_head.safetensors + processor +
    config), loaded on top of the base weights (train_gr00t_offline.load_model);
  * --random-init: build the same architecture from the checkpoint's config.json with random weights (no weight
    read) for a memory/throughput dry run.
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import shutil
import sys
import time
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

EMBODIMENT_TAG = "ROBOCASA_GR1_TABLETOP"
DEFAULT_MODEL_ID = "nvidia/GR00T-N1.7-3B"
DEFAULT_REVISION = "2fc962b973bccdd5d8ce4f67cc63b264d6886495"
STATE = {"model": None, "log": [], "t0": None, "peak": {}, "gpu": {}, "params": {}, "step_times": [],
         "host": {"peak_used_gib": 0.0}}


def log(msg):
    print(f"[train] {msg}", flush=True)


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--dataset", required=True,
                   help="Prepared v2.1 dataset dir (step 1); comma-separated for several (sampled by length).")
    p.add_argument("--base-model", required=True, help="Base GR00T N1.7 checkpoint dir (downloaded by gr00t_fetch.py).")
    p.add_argument("--base-model-id", default=DEFAULT_MODEL_ID, help="Recorded in checkpoint.json + BASE_WEIGHTS.json.")
    p.add_argument("--base-revision", default=DEFAULT_REVISION, help="Recorded in checkpoint.json + BASE_WEIGHTS.json.")
    p.add_argument("--output-dir", required=True, help="Job OutputDir: checkpoint/, train_summary.json, train_log.jsonl")
    p.add_argument("--scratch-dir", required=True, help="Trainer output_dir (not uploaded).")
    p.add_argument("--max-steps", type=int, default=20000)
    p.add_argument("--batch-size", type=int, default=12, help="Per-step (per-GPU) batch.")
    p.add_argument("--grad-accum", type=int, default=1)
    p.add_argument("--learning-rate", type=float, default=1e-4)
    p.add_argument("--optim", default="paged_adamw_8bit")
    p.add_argument("--tune-vlln", default="true", choices=["true", "false"])
    p.add_argument("--tune-diffusion", default="true", choices=["true", "false"])
    p.add_argument("--backbone-bf16", default="true", choices=["true", "false"])
    p.add_argument("--export-every", type=int, default=5000)
    p.add_argument("--dataloader-workers", type=int, default=4)
    p.add_argument("--tune-visual", default="false", choices=["true", "false"],
                   help="Also fine-tune the VLM's vision tower (Qwen3-VL visual incl. its merger), fp32 master weights.")
    p.add_argument("--tune-top-llm-layers", type=int, default=0,
                   help="Also fine-tune the top N LLM layers of the (truncated) language model.")
    p.add_argument("--probe-steps", type=int, default=0,
                   help="Memory probe: train this many steps, write <output-dir>/probe.json (peak memory), export "
                        "nothing. The bundle uses it to pick the largest tuning set that fits the GPU.")
    p.add_argument("--state-dropout", type=float, default=0.2, help="config.model.state_dropout_prob")
    p.add_argument("--absolute-actions", action="store_true",
                   help="config.model.use_relative_action = False: arm/hand actions ABSOLUTE instead of state + delta "
                        "(the processor saves the flag, so inference decodes the same way).")
    p.add_argument("--no-augment", action="store_true",
                   help="Training images get the eval transform (no random crop / augmentation).")
    p.add_argument("--random-init", action="store_true")
    p.add_argument("--seed", type=int, default=42)
    return p.parse_args()


# ------------------------------------------------------------------ patches --

def patch_pipeline(args):
    import torch
    from transformers import AutoConfig

    import gr00t.model.gr00t_n1d7.setup as setup_mod

    if args.no_augment:
        import gr00t.model.gr00t_n1d7.processing_gr00t_n1d7 as proc_mod

        cls = proc_mod.Gr00tN1d7Processor
        real_init = cls.__init__

        def _init(self, *a, **k):
            real_init(self, *a, **k)
            if getattr(self, "eval_image_transform", None) is not None:
                self.train_image_transform = self.eval_image_transform
                log("no-augment: training images use the eval image transform")

        cls.__init__ = _init
    from gr00t.model.gr00t_n1d7.gr00t_n1d7 import Gr00tN1d7

    if args.random_init:
        class _RandomInit:
            @staticmethod
            def from_pretrained(path, *a, transformers_loading_kwargs=None, output_loading_info=False, **kw):
                cfg = AutoConfig.from_pretrained(path, local_files_only=True)
                for k, v in kw.items():
                    if hasattr(cfg, k) and k not in ("local_files_only", "trust_remote_code", "revision"):
                        setattr(cfg, k, v)
                log("RANDOM INIT: architecture from config.json, no weights read")
                m = Gr00tN1d7(cfg, transformers_loading_kwargs=transformers_loading_kwargs or {})
                return (m, {"missing_keys": [], "unexpected_keys": [], "mismatched_keys": []}) \
                    if output_loading_info else m
        setup_mod.AutoModel = _RandomInit

    real_create = setup_mod.Gr00tN1d7Pipeline._create_model

    def _create_model(self):
        model = real_create(self)
        bb = model.backbone
        # lm_head is never used (GR00T reads hidden states) but Qwen3Backbone leaves it trainable.
        for p in bb.model.lm_head.parameters():
            p.requires_grad_(False)
        # Isaac-GR00T's set_trainable_parameters leaves every backbone parameter outside language_model / visual
        # trainable (e.g. embeddings); only the requested sets may train.
        top = args.tune_top_llm_layers
        n_layers = len(bb.model.language_model.layers)
        keep_llm = set(f"language_model.layers.{i}." for i in range(n_layers - top, n_layers)) if top else set()
        for n, p in bb.named_parameters():   # substring match: HF nests these as model[.model].visual / .language_model
            want = (args.tune_visual == "true" and ".visual." in f".{n}") or any(k in n for k in keep_llm)
            p.requires_grad_(bool(want))
        trainable_bb = [n for n, p in bb.named_parameters() if p.requires_grad]
        if (args.tune_visual == "true" or top) and not trainable_bb:
            raise RuntimeError("backbone tuning requested but no backbone parameter matched; names: "
                               f"{[n for n, _ in bb.named_parameters()][:8]}")
        STATE["backbone_trainable"] = trainable_bb
        if args.backbone_bf16 == "true":
            bb.to(torch.bfloat16)
        for p in list(model.action_head.parameters()) + [q for q in bb.parameters() if q.requires_grad]:
            if p.requires_grad and p.dtype != torch.float32:
                p.data = p.data.float()
        if args.tune_visual == "true" or top:
            log(f"backbone tuned: visual={args.tune_visual}, top LLM layers={top} of {n_layers}: "
                f"{len(trainable_bb)} tensors, {sum(p.numel() for p in bb.parameters() if p.requires_grad):,} params")
        n_tr = sum(p.numel() for p in model.parameters() if p.requires_grad)
        n_all = sum(p.numel() for p in model.parameters())
        STATE["params"] = dict(total=n_all, trainable=n_tr, backbone_dtype=str(next(bb.parameters()).dtype),
                               trainable_dtype="float32")
        log(f"params: {n_all:,} total, {n_tr:,} trainable; backbone {STATE['params']['backbone_dtype']}")
        STATE["model"] = model
        return model

    setup_mod.Gr00tN1d7Pipeline._create_model = _create_model

    import gr00t.experiment.experiment as exp_mod

    def _save_model(self, *a, **k):
        log("trainer.save_model skipped: the delta checkpoint is exported instead")

    exp_mod.Gr00tTrainer.save_model = _save_model
    return exp_mod


def host_used_gib():
    """Container memory in use, GiB: the cgroup's (v2, then v1), else MemTotal - MemAvailable."""
    for path in ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes"):
        try:
            with open(path) as fh:
                return int(fh.read().strip()) / 2 ** 30
        except (OSError, ValueError):
            pass
    try:
        info = {}
        with open("/proc/meminfo") as fh:
            for line in fh:
                k, v = line.split(":", 1)
                info[k] = int(v.split()[0])
        return (info["MemTotal"] - info["MemAvailable"]) / 2 ** 20
    except (OSError, KeyError, ValueError):
        return None


def host_peak_gib():
    """Peak container memory, GiB: cgroup v2 memory.peak / v1 max_usage, else the sampled peak."""
    for path in ("/sys/fs/cgroup/memory.peak", "/sys/fs/cgroup/memory/memory.max_usage_in_bytes"):
        try:
            with open(path) as fh:
                return round(max(int(fh.read().strip()) / 2 ** 30, STATE["host"]["peak_used_gib"]), 2)
        except (OSError, ValueError):
            pass
    return round(STATE["host"]["peak_used_gib"], 2) or None


def process_rss_peak_gib():
    import resource

    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(rss / (2 ** 30 if sys.platform == "darwin" else 2 ** 20), 2)


def sample_host():
    used = host_used_gib()
    if used is not None:
        STATE["host"]["peak_used_gib"] = max(STATE["host"]["peak_used_gib"], used)


def make_callback(args):
    import torch
    from transformers import TrainerCallback

    class Cb(TrainerCallback):
        def on_train_begin(self, a, state, control, **kw):
            STATE["t0"] = time.time()
            if torch.cuda.is_available():
                prop = torch.cuda.get_device_properties(0)
                STATE["gpu"] = dict(name=prop.name, total_memory_gib=round(prop.total_memory / 2 ** 30, 2))
                torch.cuda.reset_peak_memory_stats()
            log(f"GPU: {STATE['gpu']}")

        def on_step_end(self, a, state, control, **kw):
            STATE["step_times"].append(time.time())
            if state.global_step % 10 == 0:
                sample_host()
            # HF's DefaultFlowCallback (runs before this one) asks for a full checkpoint at the last step; the
            # 10 GB HF checkpoint is replaced by the delta export, so veto every save.
            control.should_save = False
            if torch.cuda.is_available() and (state.global_step in (1, 2, 5, 10, 50) or state.global_step % 500 == 0):
                STATE["peak"] = dict(allocated_gib=round(torch.cuda.max_memory_allocated() / 2 ** 30, 2),
                                     reserved_gib=round(torch.cuda.max_memory_reserved() / 2 ** 30, 2),
                                     at_step=state.global_step)
                log(f"step {state.global_step}: peak memory {STATE['peak']}")
            if args.probe_steps and state.global_step >= args.probe_steps:
                pk = dict(allocated_gib=round(torch.cuda.max_memory_allocated() / 2 ** 30, 2),
                          reserved_gib=round(torch.cuda.max_memory_reserved() / 2 ** 30, 2),
                          total_gib=STATE["gpu"].get("total_memory_gib") if STATE["gpu"] else None,
                          steps=state.global_step, tune_visual=args.tune_visual,
                          tune_top_llm_layers=args.tune_top_llm_layers,
                          sec_per_step=round((STATE["step_times"][-1] - STATE["step_times"][2]) /
                                             max(1, len(STATE["step_times"]) - 3), 3),
                          trainable=STATE["params"]["trainable"] if STATE["params"] else None)
                Path(os.path.join(args.output_dir, "probe.json")).write_text(json.dumps(pk, indent=1), encoding="utf-8")
                log(f"probe: {pk}")
                control.should_training_stop = True
                return
            if args.export_every and state.global_step % args.export_every == 0 \
                    and state.global_step < args.max_steps:
                export(args, state.global_step, final=False)
                write_summary(args, "running", state.global_step)

        def on_train_end(self, a, state, control, **kw):
            sample_host()
            if torch.cuda.is_available():
                STATE["peak"] = dict(allocated_gib=round(torch.cuda.max_memory_allocated() / 2 ** 30, 2),
                                     reserved_gib=round(torch.cuda.max_memory_reserved() / 2 ** 30, 2),
                                     at_step=state.global_step)

        def on_log(self, a, state, control, logs=None, **kw):
            if not logs or "loss" not in logs:
                return
            rec = dict(step=state.global_step, loss=float(logs["loss"]),
                       grad_norm=float(logs["grad_norm"]) if logs.get("grad_norm") is not None else None,
                       lr=float(logs.get("learning_rate", 0.0)), t=round(time.time() - (STATE["t0"] or time.time()), 1))
            STATE["log"].append(rec)
            with open(os.path.join(args.output_dir, "train_log.jsonl"), "a") as fh:
                fh.write(json.dumps(rec) + "\n")

    return Cb()


# ------------------------------------------------------------------ export --

LICENSE_NOTE = """# LICENSE NOTE: fine-tuned GR00T N1.7 checkpoint

This checkpoint is a derivative of **{model_id}** (revision {rev}) and inherits its license (copy, when the base
model ships one: `LICENSE-BASE-MODEL.txt`). For nvidia/GR00T-N1.7-3B that is the **NVIDIA License**: use of the
Work and its derivatives is limited to **non-commercial purposes (research or evaluation)**.
{license_detail}
- Every weight read came from local files (HF_HUB_OFFLINE=1 during training).
- The VLM backbone architecture/tokenizer config came from Qwen/Qwen3-VL-2B-Instruct (Apache-2.0, config and
  tokenizer files only); backbone weights are the base model's, frozen unless BASE_WEIGHTS.json lists a backbone delta.
- Contents: `action_head.safetensors` (bf16) and, when backbone layers were tuned, `backbone_delta.safetensors`
  (bf16, tensors named relative to model.backbone). Load them on top of the base weights with
  `train_gr00t_offline.load_model(<this dir>, <base dir>)`. See BASE_WEIGHTS.json and checkpoint.json.

Fine-tuned {date} by the Deadline Cloud train_gr00t workload.
"""

LICENSE_DETAIL = {
    "nvidia/GR00T-N1.7-3B": (
        "- License: see https://huggingface.co/nvidia/GR00T-N1.7-3B. The job downloaded the weights only after\n"
        "  AcceptNvidiaGr00tModelLicense was set to true."),
}


def stream_safetensors(state_dict, path, metadata):
    """Write a bf16 safetensors file tensor by tensor (same format as safetensors.torch.save_file). From an earlier
    bundle: save_file needs the whole state dict on the CPU plus a second copy, which ran a 32 GB g6 worker out
    of host RAM at an export."""
    import gc
    import struct

    import torch

    names = sorted(state_dict)
    header, off = {"__metadata__": metadata}, 0
    for k in names:
        n = state_dict[k].numel() * 2
        header[k] = {"dtype": "BF16", "shape": list(state_dict[k].shape), "data_offsets": [off, off + n]}
        off += n
    hb = json.dumps(header, separators=(",", ":")).encode()
    hb += b" " * ((8 - len(hb) % 8) % 8)
    gc.collect()
    with open(path, "wb") as fh:
        fh.write(struct.pack("<Q", len(hb)))
        fh.write(hb)
        for k in names:
            t = state_dict[k].detach().to(torch.bfloat16).contiguous().cpu()
            fh.write(t.reshape(-1).view(torch.uint8).numpy())
            del t
    return off


def write_simulation(args, ck_dir):
    """checkpoint/simulation.json: the training datasets' meta/simulation.json (sim settings), for the evaluate
    stage's parity check. Identical files are copied verbatim; differing ones are listed per dataset."""
    found = []
    for p in [p for p in args.dataset.split(",") if p]:
        f = os.path.join(p, "meta", "simulation.json")
        if os.path.isfile(f):
            with open(f) as fh:
                found.append((os.path.basename(p), json.load(fh)))
    if not found:
        log("no meta/simulation.json in the training datasets: checkpoint has no simulation.json")
        return
    first = found[0][1]
    if all(sim == first for _n, sim in found):
        data = first
    else:
        data = {"multiple": True, "datasets": [{"dataset": n, "simulation": sim} for n, sim in found]}
        log(f"simulation.json differs across {len(found)} datasets: listed per dataset")
    with open(os.path.join(ck_dir, "simulation.json"), "w") as fh:
        json.dump(data, fh, indent=1)


def export(args, step, final):

    model = STATE["model"]
    ck = os.path.join(args.output_dir, "checkpoint")
    tmp = ck + ".tmp"
    if os.path.isdir(tmp):
        shutil.rmtree(tmp)
    os.makedirs(tmp)
    ah = model.action_head.state_dict()
    n_ah = sum(v.numel() for v in ah.values())
    stream_safetensors(ah, os.path.join(tmp, "action_head.safetensors"), {"step": str(step), "dtype": "bfloat16"})
    bb_names = STATE.get("backbone_trainable") or []
    n_bb = 0
    if bb_names:   # tuned backbone tensors (names relative to model.backbone)
        bsd = dict(model.backbone.named_parameters())
        bsd = {k: bsd[k] for k in bb_names}
        n_bb = sum(v.numel() for v in bsd.values())
        stream_safetensors(bsd, os.path.join(tmp, "backbone_delta.safetensors"), {"step": str(step), "dtype": "bfloat16"})
    model.config.save_pretrained(tmp)
    run_dir = args.scratch_dir
    for sub in ("processor", "experiment_cfg"):
        if os.path.isdir(os.path.join(run_dir, sub)):
            shutil.copytree(os.path.join(run_dir, sub), os.path.join(tmp, sub))
    prov = {}
    pj = os.path.join(os.path.dirname(os.path.abspath(args.base_model)), "PROVENANCE.json")
    if os.path.isfile(pj):
        prov = json.loads(Path(pj).read_text(encoding="utf-8"))
    with open(os.path.join(tmp, "BASE_WEIGHTS.json"), "w", encoding="utf-8") as fh:
        json.dump(dict(repo=args.base_model_id, revision=args.base_revision, delta="action_head.safetensors", step=step,
                       final=final,
                       embodiment_tag=EMBODIMENT_TAG, base_sha256=prov.get("sha256"),
                       n_tensors=len(ah), n_params=int(n_ah),
                       backbone_delta="backbone_delta.safetensors" if bb_names else None,
                       backbone_delta_tensors=len(bb_names), backbone_delta_params=int(n_bb),
                       tuned=dict(visual=args.tune_visual == "true", top_llm_layers=args.tune_top_llm_layers)), fh, indent=1)
    lic = os.path.join(args.base_model, "LICENSE")
    if os.path.isfile(lic):
        shutil.copy(lic, os.path.join(tmp, "LICENSE-BASE-MODEL.txt"))
    with open(os.path.join(tmp, "LICENSE-NOTE.md"), "w") as fh:
        fh.write(LICENSE_NOTE.format(model_id=args.base_model_id, rev=args.base_revision,
                                     license_detail=LICENSE_DETAIL.get(args.base_model_id, ""),
                                     date=datetime.date.today().isoformat()))
    write_simulation(args, tmp)
    import pai_artifacts   # shared harness script, next to this one (PYTHONPATH)

    pai_artifacts.write_checkpoint_manifest(tmp, "gr00t", base_model_id=args.base_model_id,
                                            base_revision=args.base_revision)
    if os.path.isdir(ck):
        shutil.rmtree(ck)
    os.replace(tmp, ck)
    log(f"exported delta checkpoint at step {step} -> {ck}")


def write_summary(args, status, steps, error=None):
    curve = [dict(step=r["step"], loss=r["loss"]) for r in STATE["log"]]
    st = STATE["step_times"]
    sec_per_step = None
    if len(st) > 20:
        sec_per_step = (st[-1] - st[10]) / (len(st) - 11)
    ds = {}
    try:
        paths = [p for p in args.dataset.split(",") if p]
        infos = [json.loads(Path(os.path.join(p, "meta", "info.json")).read_text(encoding="utf-8")) for p in paths]
        info = dict(total_episodes=sum(i.get("total_episodes", 0) for i in infos),
                    total_frames=sum(i.get("total_frames", 0) for i in infos))
        ds = dict(source=args.dataset, sources=[os.path.basename(p) for p in paths],
                  episodes=info.get("total_episodes"), frames=info.get("total_frames"))
    except OSError:
        pass  # dataset metadata is optional in the summary; a missing info.json leaves it empty
    summ = dict(
        schema_version=1, workload="train_gr00t", policy="gr00t_n1d7", status=status, steps=steps,
        requested_steps=args.max_steps, batch_size=args.batch_size * args.grad_accum,
        per_step_batch=args.batch_size, gradient_accumulation_steps=args.grad_accum,
        final_loss=curve[-1]["loss"] if curve else None, loss_curve=curve,
        wall_time_s=round(time.time() - STATE["t0"], 1) if STATE["t0"] else None,
        sec_per_step=round(sec_per_step, 4) if sec_per_step else None,
        gpu=STATE["gpu"], peak_memory=STATE["peak"], params=STATE["params"],
        precision=dict(autocast="bf16", backbone=("bf16 frozen" if args.backbone_bf16 == "true" else "fp32 frozen") +
                       ("; tuned backbone tensors fp32" if STATE.get("backbone_trainable") else ""),
                       action_head="fp32 master weights", tf32=True),
        optimizer=args.optim, learning_rate=args.learning_rate, lr_schedule="cosine, warmup 5%",
        tuned=dict(llm=False, visual=args.tune_visual == "true", top_llm_layers=args.tune_top_llm_layers, projector=True, diffusion=args.tune_diffusion == "true",
                   vlln=args.tune_vlln == "true"),
        gradient_checkpointing=False, random_init=bool(args.random_init),
        state_dropout=args.state_dropout, augment=not args.no_augment,
        embodiment_tag=EMBODIMENT_TAG, base_model=dict(repo=args.base_model_id, revision=args.base_revision),
        dataset=ds, checkpoint="checkpoint" if os.path.isdir(os.path.join(args.output_dir, "checkpoint")) else None,
        hf_hub_offline=os.environ.get("HF_HUB_OFFLINE"), error=error, metrics=STATE.get("metrics"),
        warnings=(["RANDOM INIT dry run: loss and checkpoint are meaningless"] if args.random_init else []),
    )
    p = os.path.join(args.output_dir, "train_summary.json")
    old = {}
    if os.path.isfile(p):
        try:
            old = json.loads(Path(p).read_text(encoding="utf-8"))
        except ValueError:
            pass  # a corrupt earlier summary is replaced; only its smoke_eval entry would be carried over
    if old.get("smoke_eval"):
        summ["smoke_eval"] = old["smoke_eval"]
    Path(p + ".tmp").write_text(json.dumps(summ, indent=1), encoding="utf-8")
    os.replace(p + ".tmp", p)


# ------------------------------------------------------------------ metrics --

def publish_metrics(args, steps):
    """Final training metrics: STATE["metrics"] (train_summary.json) and PAI_METRICS_FILE, which the step harness
    (run_step.sh) adds to its EMF record (namespace DeadlineCloud/Workloads). One line per name: the harness emits
    one record per phase. The full curve is in train_log.jsonl."""
    last = STATE["log"][-1] if STATE["log"] else {}
    st = STATE["step_times"]
    sps = None
    if len(st) > 20:
        sps = (len(st) - 11) / max(1e-9, st[-1] - st[10])
    elif len(st) > 1:
        sps = (len(st) - 1) / max(1e-9, st[-1] - st[0])
    losses = [r["loss"] for r in STATE["log"]]
    m = dict(TrainSteps=(steps, "Count"),
             FinalLoss=(last.get("loss"), "None"),
             MinLoss=(min(losses) if losses else None, "None"),
             FinalLearningRate=(last.get("lr"), "None"),
             FinalGradNorm=(last.get("grad_norm"), "None"),
             StepsPerSecond=(round(sps, 4) if sps else None, "Count/Second"),
             GpuMemoryAllocatedPeakGiB=(STATE["peak"].get("allocated_gib"), "Gigabytes"),
             GpuMemoryReservedPeakGiB=(STATE["peak"].get("reserved_gib"), "Gigabytes"),
             GpuMemoryTotalGiB=((STATE["gpu"] or {}).get("total_memory_gib"), "Gigabytes"),
             HostMemoryPeakGiB=(host_peak_gib(), "Gigabytes"),
             TrainProcessRssPeakGiB=(process_rss_peak_gib(), "Gigabytes"))
    STATE["metrics"] = {k: v for k, (v, _u) in m.items()}
    path = os.environ.get("PAI_METRICS_FILE")
    lines = [f"{k} {v} {u}" for k, (v, u) in m.items() if isinstance(v, (int, float)) and not math.isnan(v)]
    if path:
        with open(path, "a") as fh:
            fh.write("\n".join(lines) + "\n")
    log("metrics: " + ", ".join(lines))


# --------------------------------------------------------------------- main --

def build_config(args):
    from gr00t.configs.base_config import get_default_config
    from gr00t.data.embodiment_tags import EmbodimentTag

    tag = EmbodimentTag.resolve(EMBODIMENT_TAG).value
    config = get_default_config().load_dict({"data": {"download_cache": False, "datasets": [
        {"dataset_paths": [p for p in args.dataset.split(",") if p], "mix_ratio": 1.0, "embodiment_tag": tag}]}})
    config.load_config_path = None
    # == launch_finetune.py (FinetuneConfig defaults) ==
    config.model.tune_llm = False
    config.model.tune_visual = args.tune_visual == "true"
    config.model.tune_top_llm_layers = args.tune_top_llm_layers
    config.model.tune_projector = True
    config.model.tune_diffusion_model = args.tune_diffusion == "true"
    config.model.tune_vlln = args.tune_vlln == "true"
    config.model.state_dropout_prob = args.state_dropout
    config.model.strict_vl_padding_mask = None
    config.model.random_rotation_angle = None
    config.model.color_jitter_params = None
    config.model.use_percentiles = True
    config.model.extra_augmentation_config = None
    config.model.load_bf16 = args.backbone_bf16 == "true"     # launch_finetune: False
    config.model.reproject_vision = False
    config.model.model_name = "nvidia/Cosmos-Reason2-2B"      # remapped offline by train_gr00t_offline
    config.model.backbone_trainable_params_fp32 = True
    config.model.use_relative_action = not args.absolute_actions
    config.training.experiment_name = None
    config.training.start_from_checkpoint = args.base_model
    config.training.optim = args.optim                         # launch_finetune: adamw_torch
    config.training.global_batch_size = args.batch_size
    config.training.dataloader_num_workers = args.dataloader_workers
    config.training.learning_rate = args.learning_rate
    config.training.gradient_accumulation_steps = args.grad_accum
    config.training.output_dir = args.scratch_dir
    config.training.save_steps = args.max_steps + 1           # no 10 GB intermediate checkpoints
    config.training.save_total_limit = 1
    config.training.num_gpus = 1
    config.training.use_wandb = False
    config.training.max_steps = args.max_steps
    config.training.weight_decay = 1e-5
    config.training.warmup_ratio = 0.05
    config.training.transformers_local_files_only = True
    config.data.shard_size = 2 ** 10
    config.data.episode_sampling_rate = 0.1
    config.data.num_shards_per_epoch = int(1e5)
    config.data.seed = args.seed
    config.training.save_only_model = True
    config.training.resume_from_checkpoint = False
    config.training.skip_weight_loading = False
    return config


def check_base(args):
    """The base dir must be a GR00T N1.7 checkpoint; a PROVENANCE.json next to it must name the same revision."""
    cfg = os.path.join(args.base_model, "config.json")
    if not os.path.isfile(cfg):
        raise SystemExit(f"ERROR: {args.base_model} has no config.json (expected a GR00T N1.7 checkpoint dir)")
    model_type = json.loads(Path(cfg).read_text(encoding="utf-8")).get("model_type")
    if model_type != "Gr00tN1d7" and not args.random_init:
        raise SystemExit(f"ERROR: {args.base_model} is model_type {model_type!r}, expected Gr00tN1d7")
    pj = os.path.join(os.path.dirname(os.path.abspath(args.base_model)), "PROVENANCE.json")
    if os.path.isfile(pj):
        prov = json.loads(Path(pj).read_text(encoding="utf-8"))
        rev, want = str(prov.get("revision") or ""), str(args.base_revision or "")
        if rev and want and not (rev.startswith(want) or want.startswith(rev)):
            raise SystemExit(f"ERROR: ModelRevision {want} does not match {pj} revision {rev}")
        if prov.get("repo") and args.base_model_id and prov["repo"] != args.base_model_id:
            raise SystemExit(f"ERROR: ModelId {args.base_model_id} does not match {pj} repo {prov['repo']}")
        log(f"base weights: {prov.get('repo')}@{rev[:7]} (PROVENANCE.json)")
    else:
        log(f"base weights: {args.base_model_id}@{args.base_revision} (no PROVENANCE.json next to {args.base_model})")


def main():
    args = parse_args()
    check_base(args)
    os.makedirs(args.output_dir, exist_ok=True)
    if os.path.isdir(args.scratch_dir):
        shutil.rmtree(args.scratch_dir)
    os.makedirs(args.scratch_dir)
    open(os.path.join(args.output_dir, "train_log.jsonl"), "w").close()
    os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")

    import train_gr00t_offline

    train_gr00t_offline.install()
    exp_mod = patch_pipeline(args)
    import transformers

    real_init = exp_mod.Gr00tTrainer.__init__
    cb = make_callback(args)

    def _init(self, *a, **k):
        real_init(self, *a, **k)
        self.add_callback(cb)

    exp_mod.Gr00tTrainer.__init__ = _init
    log(f"transformers {transformers.__version__}; dataset {args.dataset}; base {args.base_model}")
    config = build_config(args)
    status, err = "failed", None
    try:
        exp_mod.run(config)
        status = "succeeded"
    except BaseException as exc:  # noqa: BLE001 - recorded, then re-raised
        err = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        steps = STATE["log"][-1]["step"] if STATE["log"] else 0
        if args.probe_steps:
            status = "probe"
        elif STATE["model"] is not None and status == "succeeded":
            export(args, args.max_steps, final=True)
            steps = args.max_steps
        if not args.probe_steps:
            publish_metrics(args, steps)
        write_summary(args, status, steps, err)
        log(f"train_summary.json: {status}, {steps} steps")
    return 0


if __name__ == "__main__":
    sys.exit(main())
