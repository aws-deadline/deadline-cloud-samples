#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""GR00T N1.7 policy worker for the closed-loop eval: a child process of the Isaac Lab task, in the GR00T
Python 3.12 venv (Isaac-GR00T needs torch 2.9, apart from the Isaac Lab environment's torch).

Talks to its parent over its own stdin/stdout pipes only (no socket, nothing listens). Framing: 8-byte
little-endian length + an .npz payload (allow_pickle=False both ways). Anything the libraries print goes to
stderr (fd 1 is re-pointed there), so the pipe carries only frames, after a MAGIC line.

Requests:  cmd="act" + rgb (256,256,3) uint8 + state (29,) float32  ->  action (H,29) float32, infer_s
           cmd="reset"  ->  ok        cmd="quit"  ->  exits
First frame sent: ready info (load_s, horizon, video_key, device name).
"""

from __future__ import annotations

import argparse
import io
import os
import struct
import sys
import time
from pathlib import Path

MAGIC = b"GR00TPOLICY1\n"


def read_exact(fh, n):
    """Pipes return short reads (a 256x256 frame is 3x the 64 KiB pipe buffer): loop until n bytes or EOF."""
    buf = bytearray()
    while len(buf) < n:
        chunk = fh.read(n - len(buf))
        if not chunk:
            return bytes(buf)
        buf += chunk
    return bytes(buf)


def read_frame(fh):
    import numpy as np

    head = read_exact(fh, 8)
    if len(head) < 8:
        return None
    (n,) = struct.unpack("<Q", head)
    buf = read_exact(fh, n)
    if len(buf) < n:
        return None
    with np.load(io.BytesIO(buf), allow_pickle=False) as z:
        return {k: z[k] for k in z.files}


def write_frame(fh, **arrays):
    import numpy as np

    bio = io.BytesIO()
    np.savez(bio, **{k: np.asarray(v) for k, v in arrays.items()})
    b = bio.getvalue()
    fh.write(struct.pack("<Q", len(b)) + b)
    fh.flush()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--checkpoint", required=True)
    ap.add_argument("--base-model", required=True)
    ap.add_argument("--instruction-file", required=True)
    ap.add_argument("--strict", default="true", choices=["true", "false"])
    ap.add_argument("--seed", type=int, default=-1,
                    help=">= 0: torch.manual_seed / numpy seed once at load (reproducible flow-matching noise "
                         "sequence for a run). -1 = unseeded.")
    a = ap.parse_args()
    proto_out = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    proto_in = os.fdopen(os.dup(0), "rb", buffering=0)

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import numpy as np
    import torch

    import evaluate_gr00t_policy_lib as gpl

    instruction = Path(a.instruction_file).read_text(encoding="utf-8").strip()
    t0 = time.time()
    pol = gpl.TrophyPolicy(a.checkpoint, a.base_model, instruction, strict=a.strict == "true")
    if a.seed >= 0:
        torch.manual_seed(a.seed)
        np.random.seed(a.seed)
        print(f"[policy] seed {a.seed}", flush=True)
    dev = torch.cuda.get_device_name(0) if torch.cuda.is_available() else "cpu"
    print(f"[policy] loaded in {time.time() - t0:.0f}s on {dev}; horizon {pol.horizon}; '{instruction}'", flush=True)
    proto_out.write(MAGIC)
    write_frame(proto_out, load_s=np.float64(time.time() - t0), horizon=np.int64(pol.horizon),
                video_key=np.array(pol.video_key), device=np.array(dev),
                gpu_mem_gib=np.float64(torch.cuda.max_memory_allocated() / 2 ** 30 if torch.cuda.is_available() else 0))
    while True:
        req = read_frame(proto_in)
        if req is None:
            return 0
        cmd = str(req["cmd"])
        if cmd == "quit":
            write_frame(proto_out, ok=np.bool_(True))
            return 0
        if cmd == "reset":
            pol.reset()
            write_frame(proto_out, ok=np.bool_(True))
            continue
        t1 = time.time()
        act = pol.act(req["rgb"], req["state"])
        write_frame(proto_out, action=act.astype(np.float32), infer_s=np.float64(time.time() - t1))


if __name__ == "__main__":
    sys.exit(main())
