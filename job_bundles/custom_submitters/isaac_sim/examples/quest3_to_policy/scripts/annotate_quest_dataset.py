#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""annotate_quest step 3: the annotated LeRobot v3 dataset and the HTML QC report.

Adapted from a video hand-pose dataset builder. Changes, marked
"annotate_quest:": sessions without video give a dataset without the video feature (all sessions must
agree); an extra annotation.head.pose_world column; the task may come from the session header.

    annotate_quest_dataset.py --clips-dir D --num-clips N --output-dir OUT [--task-file F] [--scene F]
        [--repo-id local/quest_demos]

Reads OUT/annotations/clips/<clip>/ (step 3) for the first N clips and writes:

OUT/dataset/                    LeRobot v3.0, one episode per clip, rejected clips included and marked
  meta/info.json                features (annotations are extra columns; see FEATURES), fps, totals
  meta/tasks.parquet            task text (TaskInstruction, else the scene file's task)
  meta/episodes/chunk-000/file-000.parquet
                                LeRobot episode index + per-episode metadata: annotation/{clip, task,
                                success, rejected, reject_reasons, quality_score, quality (JSON),
                                grasp_frame, release_frame, phase_boundaries (JSON), rules, flags,
                                annotators (JSON: each annotator's model and version)}
  meta/stats.json               per-feature min/max/mean/std/count
  data/chunk-000/file-000.parquet
  videos/observation.images.ego/chunk-000/file-<episode>.mp4
                                the RAW clip, byte for byte (kept so annotators can be re-run)
  demos/clips.txt, demos/<clip>/{demo.npz | unusable.json, build_summary.json}
                                trophy demo.npz files, read by the augment/recovery stages
OUT/qc_report/index.html        per-episode score, reject reasons, phases, overlay frames
OUT/qc_report/qc.json, overlays/<clip>.jpg
"""

from __future__ import annotations

import argparse
import html
import json
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import annotate_quest_common as common  # noqa: E402

import numpy as np  # noqa: E402

VIDEO_KEY = "observation.images.ego"
CODECS = {"fmp4": "mpeg4", "mp4v": "mpeg4", "xvid": "mpeg4", "dx50": "mpeg4", "avc1": "h264", "h264": "h264",
          "hvc1": "hevc", "hev1": "hevc", "av01": "av1", "vp09": "vp9"}


def _xyz_names(prefix_names):
    return ["%s.%s" % (n, a) for n in prefix_names for a in "xyz"]


POSE_NAMES = ["x", "y", "z", "qw", "qx", "qy", "qz"]


def features(width, height, fps, codec, has_video=True):
    f = {
        "timestamp": {"dtype": "float32", "shape": [1], "names": None},
        "frame_index": {"dtype": "int64", "shape": [1], "names": None},
        "episode_index": {"dtype": "int64", "shape": [1], "names": None},
        "index": {"dtype": "int64", "shape": [1], "names": None},
        "task_index": {"dtype": "int64", "shape": [1], "names": None},
        VIDEO_KEY: {"dtype": "video", "shape": [height, width, 3], "names": ["height", "width", "channels"],
                    "info": {"video.height": height, "video.width": width, "video.codec": codec,
                             "video.pix_fmt": "yuv420p", "video.is_depth_map": False, "video.fps": fps,
                             "video.channels": 3, "has_audio": False}},
        "annotation.capture_time": {"dtype": "float32", "shape": [1], "names": None},
        "annotation.phase": {"dtype": "int64", "shape": [1], "names": None},
        "annotation.aperture": {"dtype": "float32", "shape": [1], "names": None},
        "annotation.camera.pose_world": {"dtype": "float32", "shape": [7], "names": POSE_NAMES},
        "annotation.camera.valid": {"dtype": "bool", "shape": [1], "names": None},
        "annotation.head.pose_world": {"dtype": "float32", "shape": [7], "names": POSE_NAMES},
    }
    if not has_video:  # annotate_quest: pose-only sessions
        del f[VIDEO_KEY]
    for side in ("right", "left"):
        p = "annotation.hand.%s." % side
        f[p + "keypoints_cam"] = {"dtype": "float32", "shape": [63], "names": _xyz_names(common.KP21_NAMES)}
        f[p + "keypoints_world"] = {"dtype": "float32", "shape": [63], "names": _xyz_names(common.KP21_NAMES)}
        f[p + "wrist_pose_world"] = {"dtype": "float32", "shape": [7], "names": POSE_NAMES}
        f[p + "valid"] = {"dtype": "bool", "shape": [1], "names": None}
        f[p + "confidence"] = {"dtype": "float32", "shape": [1], "names": None}
    return f


def pose7(T):
    """(n,4,4) -> (n,7) x y z qw qx qy qz; NaN rows stay NaN."""
    from scipy.spatial.transform import Rotation as Rot

    out = np.full((len(T), 7), np.nan, np.float32)
    good = np.isfinite(T).all((1, 2))
    if good.any():
        R = T[good, :3, :3]
        # Orthonormalize (gap-filled / keypoint frames can drift slightly).
        u, _, vt = np.linalg.svd(R)
        R = u @ vt
        bad_det = np.linalg.det(R) < 0
        R[bad_det] *= -1
        q = Rot.from_matrix(R).as_quat()  # x y z w
        out[good, :3] = T[good, :3, 3]
        out[good, 3] = q[:, 3]
        out[good, 4:] = q[:, :3]
    return out


def episode_columns(ep, start, ann, arr, task_index, fps):
    n = len(arr["phase"])
    cols = {
        "timestamp": (np.arange(n) / fps).astype(np.float32),
        "frame_index": np.arange(n, dtype=np.int64),
        "episode_index": np.full(n, ep, np.int64),
        "index": np.arange(start, start + n, dtype=np.int64),
        "task_index": np.full(n, task_index, np.int64),
        "annotation.capture_time": arr["t"].astype(np.float32),
        "annotation.phase": arr["phase"].astype(np.int64),
        "annotation.aperture": arr["aperture"].astype(np.float32),
        "annotation.camera.pose_world": pose7(arr["T_world_camera"]),
        "annotation.camera.valid": arr["camera_valid"].astype(bool),
        "annotation.head.pose_world": pose7(arr["T_world_head"]),
    }
    for side in ("right", "left"):
        p = "annotation.hand.%s." % side
        cols[p + "keypoints_cam"] = arr["%s_kp_cam" % side].reshape(n, 63).astype(np.float32)
        cols[p + "keypoints_world"] = arr["%s_kp_world" % side].reshape(n, 63).astype(np.float32)
        cols[p + "wrist_pose_world"] = pose7(arr["%s_wrist_world" % side])
        cols[p + "valid"] = arr["%s_valid" % side].astype(bool)
        cols[p + "confidence"] = arr["%s_confidence" % side].astype(np.float32)
    return cols


def to_arrow(cols):
    import pyarrow as pa

    out = {}
    for k, v in cols.items():
        if v.ndim == 1:
            out[k] = pa.array(v)
        else:
            width = v.shape[1]
            out[k] = pa.FixedSizeListArray.from_arrays(pa.array(v.reshape(-1)), width)
    return pa.table(out)


def stats(all_cols, feats):
    out = {}
    for k, spec in feats.items():
        if spec["dtype"] == "video" or k not in all_cols:
            continue
        v = all_cols[k].astype(np.float64)
        v = v.reshape(len(v), -1)
        with np.errstate(all="ignore"):
            import warnings

            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                s = {"min": np.nanmin(v, 0), "max": np.nanmax(v, 0), "mean": np.nanmean(v, 0), "std": np.nanstd(v, 0)}
        out[k] = {m: [None if not np.isfinite(x) else float(x) for x in a] for m, a in s.items()}
        out[k]["count"] = [int(len(v))]
    return out


def write_report(path, rows, title, info):
    accepted = sum(not r["rejected"] for r in rows)
    lines = [
        "<!doctype html><html><head><meta charset='utf-8'><title>%s</title>" % html.escape(title),
        ("<style>body{font-family:system-ui,sans-serif;margin:24px;color:#16191f}table{border-collapse:collapse}"
        "td,th{border:1px solid #d1d5db;padding:4px 8px;text-align:left;vertical-align:top;font-size:13px}"
        ".rej{background:#fdecea}.ok{background:#eaf7ee}img{max-width:100%;border:1px solid #d1d5db}"
        "code{font-size:12px}</style></head><body>"),
        "<h1>%s</h1>" % html.escape(title),
        "<p><b>%d</b> clips: <b>%d accepted</b>, <b>%d rejected</b> (rejected clips are kept in the dataset and "
        "marked <code>annotation/rejected</code>). Task: <i>%s</i>.</p>" % (
            len(rows), accepted, len(rows) - accepted, html.escape(info["task"])),
        "<p>Score = tracking confidence x (1 - out-of-view fraction) x camera-pose coverage, over the active "
        "window. Thresholds: <code>%s</code>.</p>" % html.escape(json.dumps(info["thresholds"])),
        "<p>Annotators: <code>%s</code></p>" % html.escape(json.dumps(info["annotators"])),
        ("<table><tr><th>#</th><th>clip</th><th>status</th><th>score</th><th>tracking conf.</th><th>out of view</th>"
        "<th>camera cov.</th><th>rules</th><th>grasp / release (frame)</th><th>success</th><th>reject reasons</th>"
        "<th>flags</th></tr>"),
    ]

    def pct(x):
        return "-" if x is None else "%.0f%%" % (100 * x)

    for r in rows:
        q = r["quality"]
        lines.append(
            "<tr class='%s'><td>%d</td><td><a href='#%s'>%s</a></td><td>%s</td><td>%s</td><td>%s</td><td>%s</td>"
            "<td>%s</td><td>%s</td><td>%s / %s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                "rej" if r["rejected"] else "ok", r["episode"], html.escape(r["clip"]), html.escape(r["clip"]),
                "REJECTED" if r["rejected"] else "accepted",
                "-" if q.get("score") is None else "%.2f" % q["score"],
                "-" if q.get("tracking_confidence") is None else "%.2f" % q["tracking_confidence"],
                pct(q.get("out_of_view_fraction")), pct(q.get("camera_pose_coverage")), html.escape(str(r["rules"])),
                r["grasp_frame"], r["release_frame"], "yes" if r["success"] else "no",
                html.escape("; ".join(r["reject_reasons"]) or "-"), html.escape(", ".join(r["flags"]) or "-")))
    lines.append("</table>")
    for r in rows:
        lines.append("<h2 id='%s'>%d. %s (%s)</h2>" % (html.escape(r["clip"]), r["episode"], html.escape(r["clip"]),
                                                       "REJECTED" if r["rejected"] else "accepted"))
        lines.append("<p>Phases: <code>%s</code></p>" % html.escape(json.dumps(r["phase_boundaries"])))
        if r["overlay"]:
            lines.append("<img src='overlays/%s.jpg' alt='%s overlay frames'>" % (html.escape(r["clip"]), html.escape(r["clip"])))
    lines.append("</body></html>")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--clips-dir", required=True)
    ap.add_argument("--num-clips", type=int, required=True)
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--task-file", default="")
    ap.add_argument("--scene", default="")
    ap.add_argument("--repo-id", default="local/quest_demos")
    a = ap.parse_args(argv)
    import pandas as pd
    import pyarrow.parquet as pq

    try:
        clips = common.list_clips(a.clips_dir)
        if a.num_clips > len(clips):
            raise common.InputError("NumClips=%d, but ClipsDir has %d clips" % (a.num_clips, len(clips)))
        clips = clips[:a.num_clips]
        scene_path = common.resolve_file(a.scene, a.clips_dir, "scene.json")
    except common.InputError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 2
    task = common.read_text_file(a.task_file)
    if not task and scene_path:
        task = str(common.load_json(scene_path).get("task") or "")
    if not task:  # annotate_quest: the first session header's task
        ann_root0 = os.path.join(a.output_dir, "annotations", "clips")
        p0 = os.path.join(ann_root0, clips[0][0], "annotation.json")
        task = str((json.loads(Path(p0).read_text(encoding="utf-8")).get("task") if os.path.isfile(p0) else "") or "")
    task = task or "demonstration"

    ann_root = os.path.join(a.output_dir, "annotations", "clips")
    missing = [c for c, _ in clips if not os.path.isfile(os.path.join(ann_root, c, "annotation.json"))]
    if missing:
        print("ERROR: step 3 wrote no annotation for %s" % missing, file=sys.stderr)
        return 1

    ds = os.path.join(a.output_dir, "dataset")
    rep = os.path.join(a.output_dir, "qc_report")
    for d in (ds, rep):
        shutil.rmtree(d, ignore_errors=True)
    # annotate_quest: a clip's "video" is the session's (or None); every session must agree.
    clips = [(c, common.video_for(a.clips_dir, c)) for c, _ in clips]
    has_video = bool(clips[0][1])
    odd = [c for c, v in clips if bool(v) != has_video]
    if odd:
        print("ERROR: %s %s a video but %s %s (all sessions with video, or none)" % (
            clips[0][0], "has" if has_video else "has no", odd, "do not" if has_video else "do"), file=sys.stderr)
        return 1
    for d in ("meta/episodes/chunk-000", "data/chunk-000", "demos") + (("videos/%s/chunk-000" % VIDEO_KEY,)
                                                                       if has_video else ()):
        os.makedirs(os.path.join(ds, d), exist_ok=True)
    os.makedirs(os.path.join(rep, "overlays"), exist_ok=True)

    first = json.loads(Path(os.path.join(ann_root, clips[0][0], "annotation.json")).read_text(encoding="utf-8"))
    vi0 = first["video_info"]
    fps = int(round(vi0["fps"] or first["fps"]))
    codec = CODECS.get(vi0.get("codec") or "", vi0.get("codec") or "unknown")
    feats = features(vi0["width"], vi0["height"], fps, codec, has_video)

    tables, all_cols, episodes, rows = [], {}, [], []
    start = 0
    annotators = {}
    thresholds = {}
    for ep, (clip, video) in enumerate(clips):
        d = os.path.join(ann_root, clip)
        ann = json.loads(Path(os.path.join(d, "annotation.json")).read_text(encoding="utf-8"))
        arr = dict(np.load(os.path.join(d, "annotation.npz")))
        vi = ann["video_info"]
        if (vi["width"], vi["height"]) != (vi0["width"], vi0["height"]) or abs(vi["fps"] - vi0["fps"]) > 0.5:
            print("ERROR: %s is %dx%d @ %.2f fps; the dataset is %dx%d @ %.2f (one size and rate per dataset)" % (
                clip, vi["width"], vi["height"], vi["fps"], vi0["width"], vi0["height"], vi0["fps"]), file=sys.stderr)
            return 1
        n = len(arr["phase"])
        cols = episode_columns(ep, start, ann, arr, 0, fps)
        tables.append(to_arrow(cols))
        for k, v in cols.items():
            all_cols.setdefault(k, []).append(v)
        video_meta = {}
        if has_video:
            ext = os.path.splitext(video)[1]
            if ext != os.path.splitext(clips[0][1])[1]:
                print("ERROR: %s is %s, the first clip is %s (one container format per dataset)" % (
                    clip, ext, os.path.splitext(clips[0][1])[1]), file=sys.stderr)
                return 1
            shutil.copyfile(video, os.path.join(ds, "videos", VIDEO_KEY, "chunk-000", "file-%03d%s" % (ep, ext)))
            video_meta = {"videos/%s/chunk_index" % VIDEO_KEY: 0, "videos/%s/file_index" % VIDEO_KEY: ep,
                          "videos/%s/from_timestamp" % VIDEO_KEY: 0.0,
                          "videos/%s/to_timestamp" % VIDEO_KEY: n / float(fps)}
        q = ann["quality"]
        annotators.update(ann.get("annotators") or {})
        thresholds = q.get("thresholds") or thresholds
        episodes.append({
            "episode_index": ep, "tasks": [task], "length": n,
            "data/chunk_index": 0, "data/file_index": 0,
            "dataset_from_index": start, "dataset_to_index": start + n,
            **video_meta,
            "meta/episodes/chunk_index": 0, "meta/episodes/file_index": 0,
            "annotation/clip": clip, "annotation/task": task, "annotation/success": bool(ann["success"]),
            "annotation/rejected": bool(ann["rejected"]), "annotation/reject_reasons": list(ann["reject_reasons"]),
            "annotation/quality_score": float(q["score"]) if q.get("score") is not None else float("nan"),
            "annotation/quality": json.dumps(q), "annotation/rules": str(ann.get("rules")),
            "annotation/grasp_frame": -1 if ann["grasp_frame"] is None else int(ann["grasp_frame"]),
            "annotation/release_frame": -1 if ann["release_frame"] is None else int(ann["release_frame"]),
            "annotation/phase_boundaries": json.dumps(ann["phase_boundaries"]),
            "annotation/flags": list(ann.get("flags") or []),
            "annotation/annotators": json.dumps(ann.get("annotators") or {}),
        })
        start += n
        # trophy Output A sidecar
        dd = os.path.join(ds, "demos", clip)
        shutil.copytree(os.path.join(d, "demo"), dd)
        if ann.get("overlay") and os.path.isfile(os.path.join(d, "overlay.jpg")):
            shutil.copyfile(os.path.join(d, "overlay.jpg"), os.path.join(rep, "overlays", "%s.jpg" % clip))
        rows.append({"episode": ep, "clip": clip, "rejected": bool(ann["rejected"]), "quality": q,
                     "rules": ann.get("rules"), "grasp_frame": ann["grasp_frame"], "release_frame": ann["release_frame"],
                     "success": ann["success"], "reject_reasons": ann["reject_reasons"], "flags": ann.get("flags") or [],
                     "phase_boundaries": ann["phase_boundaries"], "overlay": bool(ann.get("overlay"))})
    with open(os.path.join(ds, "demos", "clips.txt"), "w") as fh:
        fh.write("".join(c + "\n" for c, _ in clips))

    import pyarrow as pa

    pq.write_table(pa.concat_tables(tables), os.path.join(ds, "data", "chunk-000", "file-000.parquet"))
    pd.DataFrame(episodes).to_parquet(os.path.join(ds, "meta", "episodes", "chunk-000", "file-000.parquet"), index=False)
    pd.DataFrame({"task_index": [0]}, index=pd.Index([task], name="task")).to_parquet(os.path.join(ds, "meta", "tasks.parquet"))
    merged = {k: np.concatenate(v) for k, v in all_cols.items()}
    Path(os.path.join(ds, "meta", "stats.json")).write_text(
        json.dumps(stats(merged, feats), indent=1),
        encoding="utf-8",
    )
    accepted = sum(not r["rejected"] for r in rows)
    info = {
        "codebase_version": "v3.0",
        "robot_type": "human_hands",
        "total_episodes": len(clips),
        "total_frames": int(start),
        "total_tasks": 1,
        "chunks_size": 1000,
        "data_files_size_in_mb": 100,
        "video_files_size_in_mb": 500,
        "fps": fps,
        "splits": {"train": "0:%d" % len(clips)},
        "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
        "video_path": ("videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}%s"
                       % os.path.splitext(clips[0][1])[1]) if has_video else None,
        "features": feats,
        "repo_id": a.repo_id,
        "annotate_quest": {
            "world_frame": "task frame (meters; +X right, +Y away from the person, +Z up) from the session's "
                           "calibration, else the XR space turned Z-up (flag world_frame_unanchored)",
            "camera_frame": "OpenCV (x right, y down, z forward), meters; the video camera, else the head",
            "head_pose": "annotation.head.pose_world: the XR viewer (VIEW space) pose, XR axes (x right, y up, "
                         "z backward)",
            "source": "Meta Quest hand + head tracking (annotate_quest_import.py); OpenXR 26 joints minus the palm",
            "keypoint_order": "MANO/OpenXR-21: " + ", ".join(common.KP21_NAMES),
            "openxr26_to_21": common.OPENXR26_TO_21,
            "phase_names": ["approach", "hold", "retreat"],
            "pose_layout": POSE_NAMES,
            "raw_video": "videos/ hold the input clips unmodified, one file per episode" if has_video else None,
            "accepted_episodes": accepted, "rejected_episodes": len(clips) - accepted,
            "demos": "demos/clips.txt + demos/<clip>/{demo.npz|unusable.json, build_summary.json} (trophy Output A)",
            "annotators": annotators,
        },
    }
    Path(os.path.join(ds, "meta", "info.json")).write_text(json.dumps(info, indent=2), encoding="utf-8")
    report_info = {"task": task, "thresholds": thresholds, "annotators": annotators}
    Path(os.path.join(rep, "qc.json")).write_text(
        json.dumps({"task": task, "accepted": accepted, "rejected": len(rows) - accepted, "episodes": rows}, indent=1, default=str),
        encoding="utf-8",
    )
    write_report(os.path.join(rep, "index.html"), rows, "Annotation QC: %d clips" % len(rows), report_info)
    print("[dataset] %d episodes (%d accepted, %d rejected), %d frames -> %s; report -> %s" % (
        len(clips), accepted, len(clips) - accepted, start, ds, os.path.join(rep, "index.html")))
    with open(os.environ.get("PAI_METRICS_FILE", os.devnull), "a") as fh:
        fh.write("Episodes %d Count\nAcceptedEpisodes %d Count\nRejectedEpisodes %d Count\n" % (
            len(clips), accepted, len(clips) - accepted))
    return 0


if __name__ == "__main__":
    sys.exit(main())
