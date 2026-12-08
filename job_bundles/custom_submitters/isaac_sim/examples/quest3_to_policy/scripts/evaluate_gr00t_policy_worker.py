#!/usr/bin/env python3
"""GR00T N1.7 policy worker for the closed-loop eval: a child process of the Isaac Lab task, in the GR00T
Python 3.12 venv (Isaac Sim's python is 3.11, torch 2.7; Isaac-GR00T needs 3.12, torch 2.9).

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


def make_roundtrip(mode):
    if mode == "none":
        return lambda rgb: rgb
    from fractions import Fraction

    import av
    import numpy as np

    def once(rgb, enc, opts, dec):
        e = av.CodecContext.create(enc, "w")
        e.width, e.height, e.pix_fmt, e.time_base = rgb.shape[1], rgb.shape[0], "yuv420p", Fraction(1, 20)
        e.options = opts
        f = av.VideoFrame.from_ndarray(np.ascontiguousarray(rgb), format="rgb24").reformat(format="yuv420p")
        f.pts = 0
        pk = list(e.encode(f)) + list(e.encode(None))
        d = av.CodecContext.create(dec, "r")
        out = []
        for p in pk:
            out += list(d.decode(p))
        out += list(d.decode(None))
        if not out:
            raise RuntimeError(f"{enc} round trip produced no frame")
        return out[-1].to_ndarray(format="rgb24")

    os.environ.setdefault("SVT_LOG", "1")   # SVT-AV1 prints its config banner per encoder otherwise
    stages = [("libx264", {"crf": "15", "preset": "medium", "tune": "zerolatency"}, "h264")]
    if "libx264" not in av.codecs_available:
        print("[policy] WARNING: no libx264 in this PyAV: image round trip OFF", flush=True)
        return lambda rgb: rgb
    if mode == "av1+h264" and "libsvtav1" not in av.codecs_available:
        print("[policy] WARNING: no libsvtav1 in this PyAV: av1 stage dropped (h264 only)", flush=True)
    elif mode == "av1+h264":
        dec = next((d for d in ("libdav1d", "av1", "libaom-av1") if d in av.codecs_available), None)
        stages.insert(0, ("libsvtav1", {"crf": "30", "preset": "8"}, dec or "libdav1d"))

    def rt(rgb):
        x = np.asarray(rgb, np.uint8)
        for enc, opts, dec in stages:
            x = once(x, enc, opts, dec)
        return x

    probe = np.zeros((256, 256, 3), np.uint8)
    probe[64:192, 64:192] = 200
    y = rt(probe)   # fail at load, not mid-episode
    print(f"[policy] image round trip {mode}: stages {[s[0] for s in stages]}, probe mean abs err "
          f"{float(np.abs(y.astype(int) - probe).mean()):.2f}", flush=True)
    return rt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--checkpoint", required=True)
    ap.add_argument("--base-model", required=True)
    ap.add_argument("--instruction-file", required=True)
    ap.add_argument("--strict", default="true", choices=["true", "false"])
    ap.add_argument("--seed", type=int, default=-1,
                    help=">= 0: torch.manual_seed / numpy seed once at load (reproducible flow-matching noise "
                         "sequence for a run). -1 = unseeded.")
    ap.add_argument("--sampling", default="",
                    help="Flow-matching sampling: init=random|zero|fixed[:SEED],steps=N,samples=N (gr00t_policy_lib).")
    ap.add_argument("--image-roundtrip", default="none", choices=["none", "h264", "av1+h264"],
                    help="Pass each live frame through the training videos' codecs before the policy: h264 = prepare's "
                         "libx264 crf 15 yuv420p; av1+h264 = LeRobot's libsvtav1 crf 30 first (the source dataset), then "
                         "h264. Intra-coded per frame (the datasets are inter-coded, g 2 / g 10).")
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
    try:
        roundtrip = make_roundtrip(a.image_roundtrip)
    except Exception as exc:  # noqa: BLE001 - a failed diagnostic must not cancel the job
        print(f"[policy] WARNING: image round trip {a.image_roundtrip} unavailable ({exc}): OFF", flush=True)
        roundtrip = lambda rgb: rgb  # noqa: E731
    t0 = time.time()
    pol = gpl.TrophyPolicy(a.checkpoint, a.base_model, instruction, strict=a.strict == "true")
    print(f"[policy] sampling: {pol.configure(a.sampling)}", flush=True)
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
        act = pol.act(roundtrip(req["rgb"]), req["state"])
        write_frame(proto_out, action=act.astype(np.float32), infer_s=np.float64(time.time() - t1))


if __name__ == "__main__":
    sys.exit(main())
