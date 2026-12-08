#!/usr/bin/env python3
"""train_gr00t Curate, one dataset (ported verbatim from a standalone prepare script):
validate a LeRobot v3.0 dataset against the GR1 embodiment layout
and convert it to the GR00T-flavoured LeRobot v2.1 layout Isaac-GR00T 1b4a642 loads.

Input: a LeRobot v3.0 dataset as written by retarget/bundle/scripts/build_dataset.py (one 256x256 ego video,
observation.state / action (29,) float32, 20 Hz, meta/modality.json). The dataset root is either --dataset-dir
itself or its single subdirectory holding meta/info.json (build_dataset.py writes OutputDir/dataset/<name>/).

Validation (exit 2 on any failure, before a GPU is spent):
  * codebase v3.0, fps 20, exactly one video feature of shape (256, 256, 3);
  * state and action are (29,) float32 with joint names in the GR1 order of build_dataset.py, and modality.json
    slices them as left_arm 7 | right_arm 7 | left_hand 6 | right_hand 6 | waist 3 (the layout of Isaac-GR00T's
    pre-registered ``robocasa_gr1_tabletop`` modality config: GR1 arms + waist + 6-DoF Fourier hands);
  * every episode is longer than the 8-step action chunk, every value finite, frame counts consistent.

Conversion (v3.0 -> v2.1, GR00T flavour):
  * data/chunk-000/episode_XXXXXX.parquet per episode, with annotation.human.task_description;
  * videos/chunk-000/observation.images.ego_view/episode_XXXXXX.mp4, FRAME-EXACT: the concatenated AV1 file is
    decoded and each episode's frames re-encoded with libx264 (Isaac-GR00T's own converter stream-copies at
    timestamps, which can shift an episode by up to a GOP);
  * meta/{info.json, episodes.jsonl, tasks.jsonl, modality.json}; the video key is named
    ego_view_bg_crop_pad_res256_freq20 (the robocasa_gr1_tabletop config's key) with original_key
    observation.images.ego_view;
  * meta/stats.json + meta/relative_stats.json from gr00t.data.stats (the loader requires them), unless
    --no-stats.

Writes <out>/prepare_report.json and <out>/preview.png (first / middle / last frame of each episode).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sys
import time

import numpy as np
from pathlib import Path

GR1_GROUPS = [("left_arm", 7), ("right_arm", 7), ("left_hand", 6), ("right_hand", 6), ("waist", 3)]
GR1_NAMES = [
    "left_shoulder_pitch_joint", "left_shoulder_roll_joint", "left_shoulder_yaw_joint", "left_elbow_pitch_joint",
    "left_wrist_yaw_joint", "left_wrist_roll_joint", "left_wrist_pitch_joint",
    "right_shoulder_pitch_joint", "right_shoulder_roll_joint", "right_shoulder_yaw_joint", "right_elbow_pitch_joint",
    "right_wrist_yaw_joint", "right_wrist_roll_joint", "right_wrist_pitch_joint",
    "L_index_proximal_joint", "L_middle_proximal_joint", "L_ring_proximal_joint", "L_pinky_proximal_joint",
    "L_thumb_proximal_yaw_joint", "L_thumb_proximal_pitch_joint",
    "R_index_proximal_joint", "R_middle_proximal_joint", "R_ring_proximal_joint", "R_pinky_proximal_joint",
    "R_thumb_proximal_yaw_joint", "R_thumb_proximal_pitch_joint",
    "waist_yaw_joint", "waist_pitch_joint", "waist_roll_joint",
]
VIDEO_KEY_GR00T = "ego_view_bg_crop_pad_res256_freq20"
FPS = 20
SIZE = 256
ACTION_CHUNK = 8
EMBODIMENT_TAG = "ROBOCASA_GR1_TABLETOP"


class Invalid(Exception):
    pass


def task_table(tasks):
    """[(task_index, task text)] from meta/tasks.parquet, whichever way LeRobot laid it out (task text as a
    column, or as the index, named or not)."""
    if "task" in tasks.columns:
        return [(int(r["task_index"]), str(r["task"])) for _, r in tasks.iterrows()]
    return [(int(r["task_index"]), str(i)) for i, r in tasks.iterrows()]


def log(msg):
    print(f"[prepare] {msg}", flush=True)


def find_root(d):
    if os.path.isfile(os.path.join(d, "meta", "info.json")):
        return d
    subs = [os.path.join(d, s) for s in sorted(os.listdir(d))
            if os.path.isfile(os.path.join(d, s, "meta", "info.json"))]
    if len(subs) != 1:
        raise Invalid(f"{d}: expected meta/info.json there or in exactly one subdirectory, found {len(subs)}")
    return subs[0]


def expected_modality():
    out, i = {}, 0
    for g, n in GR1_GROUPS:
        out[g] = {"start": i, "end": i + n}
        i += n
    return out


def validate(root):
    import pandas as pd

    info = json.loads(Path(os.path.join(root, "meta", "info.json")).read_text(encoding="utf-8"))
    checks = []

    def need(cond, what):
        checks.append({"check": what, "ok": bool(cond)})
        if not cond:
            raise Invalid(what)

    need(info.get("codebase_version") == "v3.0", f"codebase_version v3.0 (got {info.get('codebase_version')})")
    need(int(info.get("fps", 0)) == FPS, f"fps {FPS} (got {info.get('fps')})")
    feats = info["features"]
    vids = [k for k, v in feats.items() if v.get("dtype") == "video"]
    need(len(vids) == 1, f"exactly one video feature (got {vids})")
    vkey = vids[0]
    need(list(feats[vkey]["shape"]) == [SIZE, SIZE, 3], f"{vkey} shape [256, 256, 3] (got {feats[vkey]['shape']})")
    for k in ("observation.state", "action"):
        need(k in feats and list(feats[k]["shape"]) == [29] and feats[k]["dtype"] == "float32",
             f"{k} float32 (29,)")
        need(list(feats[k].get("names") or []) == GR1_NAMES, f"{k} joint names in the GR1 order")
    mod = json.loads(Path(os.path.join(root, "meta", "modality.json")).read_text(encoding="utf-8"))
    exp = expected_modality()
    for part in ("state", "action"):
        got = {g: {"start": v["start"], "end": v["end"]} for g, v in mod.get(part, {}).items()}
        need(got == exp, f"modality.json {part} = left_arm 7 | right_arm 7 | left_hand 6 | right_hand 6 | waist 3")
    need(list((mod.get("video") or {}).keys()) and
         list(mod["video"].values())[0].get("original_key") == vkey, "modality.json video -> the video feature")

    ep = pd.read_parquet(os.path.join(root, "meta", "episodes"))
    ep = ep.sort_values("episode_index").reset_index(drop=True)
    data = pd.read_parquet(os.path.join(root, "data")).sort_values("index").reset_index(drop=True)
    tasks = pd.read_parquet(os.path.join(root, "meta", "tasks.parquet"))
    need(len(ep) == int(info["total_episodes"]) and len(ep) > 0, f"{len(ep)} episodes == total_episodes")
    need(len(data) == int(info["total_frames"]), f"{len(data)} rows == total_frames")
    need((ep["length"] > ACTION_CHUNK).all(), f"every episode longer than the {ACTION_CHUNK}-step action chunk")
    S = np.stack(data["observation.state"].to_numpy()).astype(np.float32)
    A = np.stack(data["action"].to_numpy()).astype(np.float32)
    need(np.isfinite(S).all() and np.isfinite(A).all(), "state/action finite")
    for _, r in ep.iterrows():
        rows = data[data["episode_index"] == r["episode_index"]]
        need(len(rows) == r["length"] == r["dataset_to_index"] - r["dataset_from_index"],
             f"episode {r['episode_index']} row count == length")
        need((rows["frame_index"].to_numpy() == np.arange(len(rows))).all(), f"episode {r['episode_index']} frames 0..n-1")
    return info, vkey, ep, data, tasks, S, A, checks


def decode_all(mp4):
    import av

    with av.open(mp4) as c:
        st = c.streams.video[0]
        return [f.to_ndarray(format="rgb24") for f in c.decode(st)]


def encode(frames, path, fps=FPS):
    import av

    os.makedirs(os.path.dirname(path), exist_ok=True)
    with av.open(path, "w") as c:
        st = c.add_stream("libx264", rate=fps)
        st.width, st.height, st.pix_fmt = SIZE, SIZE, "yuv420p"
        st.options = {"crf": "15", "preset": "medium", "g": "10"}
        for f in frames:
            for p in st.encode(av.VideoFrame.from_ndarray(f, format="rgb24")):
                c.mux(p)
        for p in st.encode():
            c.mux(p)


class _StreamReader:
    """Sequential frame access into the v3.0 multi-episode video files without holding a whole file in memory
    (augfull's file-000 is ~55k frames = ~11 GB decoded). Reopens only if asked to go backwards."""

    def __init__(self, root):
        self.root, self.src, self.c, self.it, self.pos = root, None, None, None, 0

    def close(self):
        if self.c is not None:
            log(f"decoded {self.pos} frames from {os.path.relpath(self.src, self.root)}")
            self.c.close()
        self.src = self.c = self.it = None
        self.pos = 0

    def read(self, src, start, n):
        import av

        if src != self.src or start < self.pos:
            self.close()
            self.src, self.c = src, av.open(src)
            self.it = self.c.decode(self.c.streams.video[0])
        out = []
        for f in self.it:
            k = self.pos
            self.pos += 1
            if k >= start:
                out.append(f.to_ndarray(format="rgb24"))
                if len(out) == n:
                    break
        return out


def convert(root, out, info, vkey, ep, data, tasks, trim=0, still_keep=-1, still_eps=0.002):
    import pandas as pd

    if os.path.isdir(out):
        shutil.rmtree(out)
    os.makedirs(os.path.join(out, "meta"))
    table = task_table(tasks)
    chunks = int(info.get("chunks_size", 1000))
    # videos: decode every source file once, slice by the episode's dataset row range (frame-exact)
    reader = _StreamReader(root)
    lengths = {}
    cuts = {}
    next_index = [0]
    previews = []
    v_ok = []
    for _, r in ep.iterrows():
        e = int(r["episode_index"])
        ci = int(r[f"videos/{vkey}/chunk_index"])
        fi = int(r[f"videos/{vkey}/file_index"])
        src = os.path.join(root, info["video_path"].format(video_key=vkey, chunk_index=ci, file_index=fi))
        # first episode in this file starts at frame 0 of it: offset = from_timestamp * fps
        start = int(round(float(r[f"videos/{vkey}/from_timestamp"]) * FPS))
        n = int(r["length"])
        seg = reader.read(src, start, n)
        if len(seg) != n:
            raise Invalid(f"episode {e}: {len(seg)} video frames for {n} rows (file {src})")
        rows = data[data["episode_index"] == e].copy()
        cut = trim
        if still_keep >= 0:   # adaptive: keep only `still_keep` of this episode's leading still frames
            Aep = np.stack(rows["action"].to_numpy()).astype(np.float32)
            dmax = np.abs(Aep - Aep[0]).max(axis=1)
            moving = np.nonzero(dmax > still_eps)[0]
            lead = int(moving[0]) if len(moving) else 0
            cut = max(0, min(lead - still_keep, n - 16))
            cuts[e] = cut
        if trim or still_keep >= 0:
            if n - cut < 16:
                raise Invalid(f"episode {e}: {n} frames, too short to trim {cut}")
            seg = seg[cut:]
            n -= cut
            lengths[e] = n
        dst = os.path.join(out, f"videos/chunk-{e // chunks:03d}/{vkey}/episode_{e:06d}.mp4")
        encode(seg, dst)
        v_ok.append(dict(episode=e, frames=n, mean_rgb=[float(x) for x in np.mean(seg, axis=(0, 1, 2))]))
        previews.append([seg[0], seg[n // 2], seg[-1]])
        if trim or still_keep >= 0:   # drop the still start: rows and video frames together, rebased
            rows = rows.iloc[cut:].copy()
            rows["frame_index"] = np.arange(len(rows), dtype=rows["frame_index"].dtype)
            rows["timestamp"] = (np.arange(len(rows)) / FPS).astype(rows["timestamp"].dtype)
            rows["index"] = np.arange(next_index[0], next_index[0] + len(rows), dtype=rows["index"].dtype)
            next_index[0] += len(rows)
        rows["annotation.human.task_description"] = rows["task_index"].astype("int64")
        p = os.path.join(out, f"data/chunk-{e // chunks:03d}/episode_{e:06d}.parquet")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        rows.reset_index(drop=True).to_parquet(p)
    reader.close()
    # meta
    with open(os.path.join(out, "meta", "episodes.jsonl"), "w") as fh:
        for _, r in ep.iterrows():
            fh.write(json.dumps({"episode_index": int(r["episode_index"]), "tasks": [str(t) for t in r["tasks"]],
                                 "length": int(lengths.get(int(r["episode_index"]), r["length"]))}) + "\n")
    with open(os.path.join(out, "meta", "tasks.jsonl"), "w") as fh:
        for ti, t in table:
            fh.write(json.dumps({"task_index": ti, "task": t}) + "\n")
    v2 = dict(info)
    v2["codebase_version"] = "v2.1"
    v2["data_path"] = "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet"
    v2["video_path"] = "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4"
    v2.pop("data_files_size_in_mb", None)
    v2.pop("video_files_size_in_mb", None)
    v2["total_chunks"] = math.ceil(len(ep) / chunks)
    v2["total_videos"] = len(ep)
    v2["total_episodes"] = len(ep)
    if "splits" in v2:
        v2["splits"] = {"train": f"0:{len(ep)}"}
    if trim or still_keep >= 0:
        v2["total_frames"] = int(sum(lengths.values()))
        v2["trimmed_start_frames"] = int(trim)
    v2["features"] = json.loads(json.dumps(info["features"]))
    vi = v2["features"][vkey].setdefault("info", {})
    vi.update({"video.codec": "h264", "video.pix_fmt": "yuv420p", "video.fps": FPS, "video.height": SIZE,
               "video.width": SIZE, "video.crf": 15, "video.g": 10})
    for k in ("video.preset", "video.fast_decode", "video.extra_options", "video.video_backend"):
        vi.pop(k, None)
    for k, ft in v2["features"].items():
        if ft.get("dtype") != "video":
            ft.pop("fps", None)
    v2["features"]["annotation.human.task_description"] = {"dtype": "int64", "shape": [1], "names": None}
    Path(os.path.join(out, "meta", "info.json")).write_text(json.dumps(v2, indent=2), encoding="utf-8")
    mod = {"state": expected_modality(), "action": expected_modality(),
           "video": {VIDEO_KEY_GR00T: {"original_key": vkey}},
           "annotation": {"human.task_description": {"original_key": "annotation.human.task_description"}}}
    Path(os.path.join(out, "meta", "modality.json")).write_text(json.dumps(mod, indent=2), encoding="utf-8")
    for extra in ("simulation.json",):
        if os.path.isfile(os.path.join(root, "meta", extra)):
            shutil.copy(os.path.join(root, "meta", extra), os.path.join(out, "meta", extra))
    return v_ok, previews


def write_preview(previews, path):
    from PIL import Image

    rows = previews[:12]
    canvas = np.zeros((len(rows) * 128, 3 * 128, 3), np.uint8)
    for i, trip in enumerate(rows):
        for j, f in enumerate(trip):
            canvas[i * 128:(i + 1) * 128, j * 128:(j + 1) * 128] = np.asarray(Image.fromarray(f).resize((128, 128)))
    Image.fromarray(canvas).save(path)


def stats(out):
    from gr00t.data.embodiment_tags import EmbodimentTag
    from gr00t.data.stats import generate_rel_stats, generate_stats

    generate_stats(out)
    generate_rel_stats(out, EmbodimentTag.resolve(EMBODIMENT_TAG))
    s = json.loads(Path(os.path.join(out, "meta", "stats.json")).read_text(encoding="utf-8"))
    r = json.loads(Path(os.path.join(out, "meta", "relative_stats.json")).read_text(encoding="utf-8"))
    r.pop("__fingerprints__", None)
    summ = {k: {q: s[k][q] for q in ("min", "max") if q in s[k]} for k in ("observation.state", "action")}
    try:
        rel = {k: {q: np.round(np.asarray(v[q]).reshape(-1)[:7], 4).tolist() for q in ("q01", "q99") if q in v}
               for k, v in r.items() if isinstance(v, dict)}
    except Exception as exc:  # noqa: BLE001 - summary only
        rel = {"keys": list(r), "note": f"not summarised: {exc!r}"}
    return summ, rel


def loader_check(out):
    """Load one episode through Isaac-GR00T's own episode loader with the robocasa_gr1_tabletop config."""
    from gr00t.configs.data.embodiment_configs import MODALITY_CONFIGS
    from gr00t.data.dataset.lerobot_episode_loader import LeRobotEpisodeLoader

    cfg = MODALITY_CONFIGS["robocasa_gr1_tabletop"]
    loader = LeRobotEpisodeLoader(out, cfg)
    df = loader[0]
    cols = sorted(df.columns)
    img = df[f"video.{VIDEO_KEY_GR00T}"].iloc[0]
    return dict(columns=cols, rows=len(df), first_image=list(np.asarray(img).shape))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset-dir", required=True)
    ap.add_argument("--out", required=True, help="Output dir for the v2.1 dataset (replaced).")
    ap.add_argument("--report", required=True)
    ap.add_argument("--no-stats", action="store_true")
    ap.add_argument("--episodes", default="",
                    help="Comma list of source episode indices to keep (overfit checks); renumbered 0..n-1 in order.")
    ap.add_argument("--trim-still-keep", type=int, default=-1,
                    help="Adaptive trim: keep this many of each episode's leading still frames (action within 0.002 rad "
                         "of frame 0); overrides --trim-start. -1 = off.")
    ap.add_argument("--trim-start", type=int, default=0,
                    help="Drop the first N frames of every episode (the still start pose).")
    a = ap.parse_args()
    t0 = time.time()
    rep = dict(embodiment_tag=EMBODIMENT_TAG, video_key=VIDEO_KEY_GR00T, groups=dict(GR1_GROUPS), status="failed")
    try:
        root = find_root(os.path.abspath(a.dataset_dir))
        rep["source"] = root
        info, vkey, ep, data, tasks, S, A, checks = validate(root)
        rep["checks"] = checks
        if a.episodes:
            keep = [int(x) for x in a.episodes.split(",") if x.strip()]
            if not a.trim_start and a.trim_still_keep < 0:
                raise Invalid("--episodes needs --trim-start > 0 (it rebuilds the global index column)")
            ep = ep[ep["episode_index"].isin(keep)].copy()
            ep["_order"] = ep["episode_index"].map({e: i for i, e in enumerate(keep)})
            ep = ep.sort_values("_order").drop(columns="_order")
            remap = {e: i for i, e in enumerate(keep)}
            data = data[data["episode_index"].isin(keep)].copy()
            data["episode_index"] = data["episode_index"].map(remap).astype(data["episode_index"].dtype)
            data["_src_ep"] = 0   # placeholder dropped below; keeps dtype handling simple
            data = data.drop(columns="_src_ep")
            ep["source_episode_index"] = ep["episode_index"]
            ep["episode_index"] = ep["episode_index"].map(remap)
            S = np.stack(data["observation.state"].to_numpy()); A = np.stack(data["action"].to_numpy())
            rep["kept_source_episodes"] = keep
            log(f"kept {len(keep)} episodes {keep} -> 0..{len(keep) - 1}: {len(data)} frames")
        rep.update(episodes=int(len(ep)), frames=int(len(data)), episode_lengths=[int(x) for x in ep["length"]],
                   tasks=[t for _, t in task_table(tasks)],
                   source_video_codec=info["features"][vkey].get("info", {}).get("video.codec"))
        rep["action_range"] = dict(min=np.round(A.min(0), 3).tolist(), max=np.round(A.max(0), 3).tolist())
        rep["state_minus_action_rms"] = float(np.sqrt(((S - A) ** 2).mean()))
        log(f"valid: {len(ep)} episodes, {len(data)} frames, lengths {rep['episode_lengths']}")
        v_ok, previews = convert(root, os.path.abspath(a.out), info, vkey, ep, data, tasks,
                                 trim=0 if a.trim_still_keep >= 0 else a.trim_start, still_keep=a.trim_still_keep)
        rep["trim_still_keep"] = a.trim_still_keep
        rep["trimmed_start_frames"] = a.trim_start
        rep["frames_after_trim"] = int(sum(v["frames"] for v in v_ok))
        rep["videos"] = v_ok
        os.makedirs(os.path.dirname(os.path.abspath(a.report)), exist_ok=True)
        write_preview(previews, os.path.join(os.path.dirname(os.path.abspath(a.report)), "preview.png"))
        if not a.no_stats:
            rep["stats"], rep["relative_stats_q01_q99_first7"] = stats(os.path.abspath(a.out))
            rep["loader_check"] = loader_check(os.path.abspath(a.out))  # raises if Isaac-GR00T cannot load it
            log(f"Isaac-GR00T loader: {rep['loader_check']}")
        rep["status"] = "ok"
    except Invalid as exc:
        rep["error"] = str(exc)
        log(f"INVALID: {exc}")
    rep["wall_s"] = round(time.time() - t0, 1)
    os.makedirs(os.path.dirname(os.path.abspath(a.report)), exist_ok=True)
    Path(a.report).write_text(json.dumps(rep, indent=1), encoding="utf-8")
    log(f"wrote {a.report} ({rep['status']})")
    return 0 if rep["status"] == "ok" else 2


if __name__ == "__main__":
    sys.exit(main())
