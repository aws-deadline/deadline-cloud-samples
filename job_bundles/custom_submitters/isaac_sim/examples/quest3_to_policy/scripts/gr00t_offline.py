# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""Load GR00T N1.7 with no Hugging Face Hub access (HF_HUB_OFFLINE=1, weights already downloaded).

Isaac-GR00T builds its VLM backbone by name: ``Qwen3VLForConditionalGeneration.from_pretrained(
"nvidia/Cosmos-Reason2-2B")`` and ``Qwen3VLProcessor.from_pretrained(...)``, every time a GR00T model or processor
is constructed, even when the GR00T checkpoint then overwrites every backbone weight. Cosmos-Reason2-2B is a
separate, gated repo, and this job reads no weights from it, so:

  * the backbone MODULE is built from a config only (``_from_config``, no weights read; under transformers'
    nested ``no_init_weights`` load it is not even initialized). The nvidia/GR00T-N1.7-3B checkpoint holds all
    backbone tensors (visual tower, 16 LLM layers, embeddings, lm_head), and Isaac-GR00T's own strict load
    (``Gr00tN1d7Pipeline._create_model`` raises on any missing / unexpected / mismatched key) proves it;
  * the config and the tokenizer / image processor come from GR00T_BACKBONE_DIR: Qwen/Qwen3-VL-2B-Instruct's
    config + tokenizer files only (Apache-2.0, no weights), the architecture Cosmos-Reason2-2B is post-trained
    from. Shapes are checked by the strict load; the tokenizer/chat template being identical to Cosmos-Reason2's
    is an assumption.

Also merges a fine-tuned delta checkpoint (``action_head.safetensors``) onto the base weights at load time, so the
fine-tuned checkpoint need not duplicate the 3.7 GB frozen backbone.

Call ``install()`` before importing anything that loads a GR00T model.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

COSMOS_NAMES = ("nvidia/Cosmos-Reason2-2B",)
_INSTALLED = {}


def _require_offline():
    if os.environ.get("HF_HUB_OFFLINE") != "1":
        raise RuntimeError("HF_HUB_OFFLINE must be 1: run through gr00t_run.sh")


def backbone_dir() -> str:
    d = os.environ.get("GR00T_BACKBONE_DIR", "")
    if not d or not os.path.isfile(os.path.join(d, "config.json")):
        raise RuntimeError(f"GR00T_BACKBONE_DIR={d!r} does not hold a Qwen3-VL config.json")
    for f in ("model.safetensors", "pytorch_model.bin"):
        if os.path.exists(os.path.join(d, f)):
            raise RuntimeError(f"{d} holds {f}: the backbone dir must be config + tokenizer only")
    return d


def install() -> str:
    """Patch Isaac-GR00T's backbone and processor construction. Returns the backbone dir."""
    if _INSTALLED:
        return _INSTALLED["dir"]
    _require_offline()
    bdir = backbone_dir()

    import transformers
    from transformers import AutoConfig

    import gr00t.model.gr00t_n1d7.processing_gr00t_n1d7 as proc_mod
    import gr00t.model.modules.qwen3_backbone as qb

    real_cls = transformers.Qwen3VLForConditionalGeneration
    real_build_processor = proc_mod.build_processor

    def _resolve(name):
        name = str(name)
        if name in COSMOS_NAMES or name == bdir:
            return bdir
        raise RuntimeError(f"unexpected backbone {name!r}; only {COSMOS_NAMES} is remapped offline")

    class _BackboneFromConfig:
        """Stands in for Qwen3VLForConditionalGeneration inside qwen3_backbone only."""

        @staticmethod
        def from_pretrained(name, *args, **kwargs):
            path = _resolve(name)
            cfg = AutoConfig.from_pretrained(path, local_files_only=True)
            extra = {}
            dtype = kwargs.get("torch_dtype", kwargs.get("dtype"))
            if dtype is not None:
                extra["dtype"] = dtype
            if kwargs.get("attn_implementation"):
                extra["attn_implementation"] = kwargs["attn_implementation"]
            print(f"[gr00t_offline] backbone {name} -> config-only build from {path} ({extra})", flush=True)
            return real_cls._from_config(cfg, **extra)

    def _build_processor(model_name, transformers_loading_kwargs):
        kw = dict(transformers_loading_kwargs or {})
        kw.pop("revision", None)
        kw["local_files_only"] = True
        return real_build_processor(_resolve(model_name), kw)

    qb.Qwen3VLForConditionalGeneration = _BackboneFromConfig
    proc_mod.build_processor = _build_processor
    _INSTALLED["dir"] = bdir
    return bdir


# ------------------------------------------------------------------ checkpoints --

DELTA_FILE = "action_head.safetensors"


def is_delta_checkpoint(ckpt_dir: str) -> bool:
    return os.path.isfile(os.path.join(ckpt_dir, DELTA_FILE))


def load_model(ckpt_dir: str, base_dir: str | None = None, device="cuda", dtype=None):
    """A GR00T model from a full checkpoint dir, or from base weights + a delta checkpoint dir."""
    import torch
    from safetensors.torch import load_file
    from transformers import AutoModel

    import gr00t.model  # noqa: F401  (registers Gr00tN1d7)

    install()
    dtype = dtype or torch.bfloat16
    if not is_delta_checkpoint(ckpt_dir):
        model = AutoModel.from_pretrained(ckpt_dir)
    else:
        if not base_dir:
            raise RuntimeError(f"{ckpt_dir} is a delta checkpoint: pass the base weights dir")
        cfg_overrides = {}
        model = AutoModel.from_pretrained(base_dir, **cfg_overrides)
        sd = load_file(os.path.join(ckpt_dir, DELTA_FILE))
        missing, unexpected = model.action_head.load_state_dict(sd, strict=False)
        if missing or unexpected:
            raise RuntimeError(f"delta checkpoint mismatch: missing {missing[:5]} unexpected {unexpected[:5]}")
        bdf = os.path.join(ckpt_dir, "backbone_delta.safetensors")
        n_bb = 0
        if os.path.isfile(bdf):   # tuned backbone tensors (vision tower / top LLM layers), names relative to backbone
            bsd = load_file(bdf)
            params = dict(model.backbone.named_parameters())
            miss = [k for k in bsd if k not in params]
            if miss:
                raise RuntimeError(f"backbone delta names not in the model: {miss[:5]}")
            with torch.no_grad():
                for k, v in bsd.items():
                    if params[k].shape != v.shape:
                        raise RuntimeError(f"backbone delta shape mismatch at {k}: {tuple(v.shape)} vs {tuple(params[k].shape)}")
                    params[k].copy_(v.to(params[k].dtype))
            n_bb = len(bsd)
        meta = json.loads(Path(os.path.join(ckpt_dir, "BASE_WEIGHTS.json")).read_text(encoding="utf-8"))
        print(f"[gr00t_offline] base {base_dir} + delta {ckpt_dir} ({len(sd)} action-head + {n_bb} backbone tensors; "
              f"base {meta.get('repo')}@{meta.get('revision', '')[:7]})", flush=True)
    model.eval()
    model.to(device=device, dtype=dtype)
    return model


def make_policy(ckpt_dir: str, base_dir: str | None, embodiment_tag: str, device="cuda:0", strict=True):
    """Gr00tPolicy over a full or delta checkpoint (the processor always comes from ckpt_dir)."""
    import gr00t.policy.gr00t_policy as gp

    install()
    model = load_model(ckpt_dir, base_dir, device=device)

    class _Preloaded:
        @staticmethod
        def from_pretrained(path, *a, **k):
            return model

    real = gp.AutoModel
    gp.AutoModel = _Preloaded
    try:
        return gp.Gr00tPolicy(embodiment_tag=embodiment_tag, model_path=ckpt_dir, device=device, strict=strict)
    finally:
        gp.AutoModel = real
