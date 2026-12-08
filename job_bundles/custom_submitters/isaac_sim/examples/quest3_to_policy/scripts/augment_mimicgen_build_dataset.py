#!/usr/bin/env python3
"""augment_mimicgen's Assemble Training Dataset step: a LeRobot (v3.0 format, lerobot e670ac5 = 0.4.3) dataset of every
verified episode (seated source release variants + seated augmented start poses), in the GR00T GR1 tabletop style.
Ported from an earlier trophy dataset builder.

Per episode (one per seated clip), at the replay's 20 Hz control rate, one row per control step:
  observation.images.ego_view  the replay's ego_256.mp4 (256x256, Isaac Lab GR1T2 robot_pov_cam pose)
  observation.state  (29,) float32 MEASURED joint positions: left_arm 7, right_arm 7, left_hand 6, right_hand 6,
                     waist 3 (hands = the 6 actuated Fourier joints: index, middle, ring, pinky proximal,
                     thumb yaw, thumb pitch; the intermediates/distal are PhysX mimic joints)
  action             (29,) float32 the joint position TARGETS sent that step (absolute; GR00T's relative-action
                     chunking (8 steps) is a training-time transform of these)
  task               the instruction text
meta/modality.json maps those slices for GR00T; meta/simulation.json records the physics/render settings and every
deviation from NVIDIA's GR1T2 asset / PickPlace scene. --dataset-dir is the LeRobot root (the typed `dataset`
output). It also carries plans/ (see export_plans) so recovery_dart can perturb the same verified plans. Writes
<output>/replay_summary.json (all clips) and --summary.

Exit 3 when a scheduled clip has neither a verify.json nor a skipped marker (a lost task, not a result).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sys

import numpy as np
from pathlib import Path

GROUPS = [
    ("left_arm", ["left_shoulder_pitch_joint", "left_shoulder_roll_joint", "left_shoulder_yaw_joint",
                  "left_elbow_pitch_joint", "left_wrist_yaw_joint", "left_wrist_roll_joint", "left_wrist_pitch_joint"]),
    ("right_arm", ["right_shoulder_pitch_joint", "right_shoulder_roll_joint", "right_shoulder_yaw_joint",
                   "right_elbow_pitch_joint", "right_wrist_yaw_joint", "right_wrist_roll_joint",
                   "right_wrist_pitch_joint"]),
    ("left_hand", ["L_index_proximal_joint", "L_middle_proximal_joint", "L_ring_proximal_joint",
                   "L_pinky_proximal_joint", "L_thumb_proximal_yaw_joint", "L_thumb_proximal_pitch_joint"]),
    ("right_hand", ["R_index_proximal_joint", "R_middle_proximal_joint", "R_ring_proximal_joint",
                    "R_pinky_proximal_joint", "R_thumb_proximal_yaw_joint", "R_thumb_proximal_pitch_joint"]),
    ("waist", ["waist_yaw_joint", "waist_pitch_joint", "waist_roll_joint"]),
]
NAMES = [n for _, g in GROUPS for n in g]


def modality():
    out, i = {}, 0
    for g, names in GROUPS:
        out[g] = {"start": i, "end": i + len(names)}
        i += len(names)
    return {"state": out, "action": json.loads(json.dumps(out)),
            "video": {"ego_view": {"original_key": "observation.images.ego_view"}},
            "annotation": {"human.task_description": {"original_key": "task_index"}}}


def load_npz(path, **kw):
    """Read every array and close the file. A bare np.load keeps the npz open until GC; a builder that holds
    hundreds of them runs out of descriptors (Errno 24)."""
    with np.load(path, **kw) as z:
        return {k: z[k] for k in z.files}


def read_json(path):
    with open(path) as f:
        return json.load(f)


def decode(mp4):
    import av
    with av.open(mp4) as c:
        return [f.to_ndarray(format="rgb24") for f in c.decode(video=0)]


def verify_written(root, n_episodes, size):
    """Load the dataset back (as a consumer would) and check episodes, feature shapes and video decoding."""
    from lerobot.datasets.lerobot_dataset import LeRobotDataset
    if os.environ.get("DATASET_LOADBACK") == "skip":   # local macOS dry runs: torchcodec has no FFmpeg 8 build
        return dict(ok=True, skipped="DATASET_LOADBACK=skip")
    try:
        back = LeRobotDataset(repo_id="local/" + os.path.basename(root), root=root)
        out = dict(episodes=int(back.meta.total_episodes), frames=int(back.meta.total_frames), fps=int(back.fps))
        probes = []
        for i in (0, len(back) // 2, len(back) - 1):
            item = back[i]
            img = item["observation.images.ego_view"]
            probes.append(dict(index=i, image=list(img.shape), image_mean=float(img.float().mean()),
                               state=list(item["observation.state"].shape), action=list(item["action"].shape)))
        out["probes"] = probes
        ok = (out["episodes"] == n_episodes and all(p["image"] == [3, size, size] and p["state"] == [len(NAMES)]
                                                     and p["action"] == [len(NAMES)] and p["image_mean"] > 0.01
                                                     for p in probes))
        out["ok"] = bool(ok)
    except Exception as exc:  # noqa: BLE001 - recorded, and fails the task below
        out = dict(ok=False, error=repr(exc))
    print(f"[dataset] load-back check: {out}")
    return out


def simulation(sim):
    """Replay physics as run, with the documented deviations from NVIDIA's GR1T2 asset / PickPlace scene."""
    mimic = (sim.get("scene") or {}).get("mimic", "")
    dev = []
    if mimic.startswith("hard"):
        dev.append("Finger mimic joints made rigid (PhysxMimicJointAPI naturalFrequency = dampingRatio = 0, PhysX's "
                   "hard constraint) instead of the GR1T2 USD's compliant 17184 / 558, matching the Fourier hand's "
                   "linkage; with the USD values the pads bend back ~0.55 rad against a held object and it slips.")
    aa = (sim.get("scene") or {}).get("antialiasing")
    if aa and aa != "DLSS":
        dev.append(f"RTX anti-aliasing {aa} instead of Isaac's default DLSS (no temporal ghosting between batched "
                   "augmentation episodes); render the eval the same way.")
    bf = (sim.get("scene") or {}).get("base_friction")
    if bf and not bf.startswith("asset"):
        dev.append(f"Trophy base material friction {bf}: PLA on PLA. The cube's 0.9/0.8 is for the finger grip; "
                   "averaged with the asset's PLA 0.6/0.5 it gave ~0.75 on the socket and a +-3 mm capture window "
                   "(Isaac drop test). With min combine only cube-base contacts "
                   "change. Chosen instead of a rim chamfer, which narrowed the window.")
    sizes = (sim.get("camera") or {}).get("sizes") or []
    if len(sizes) == 2 and sizes[0] != sizes[1]:
        dev.append(f"Ego camera rendered at {sizes[0]}x{sizes[0]} and box-downsampled (PIL BOX) to {sizes[1]}x{sizes[1]} "
                   "for the dataset stream; render the eval the same way.")
    dev.append("Robot collider friction set to 1.0 / 0.9 (the USD binds no physics material: PhysX default 0.5).")
    dev.append("Plain static table (packing-table footprint, top 0.994 m) instead of packing_table.usd and its crate; "
               "trophy base kinematic (Stage A).")
    return dict(sim, deviations_from_nvidia_asset=dev)


def export_plans(root, sources):
    """plans/<name>/{gr1t2.npz, verify.json} for every verified episode, plus plans/index.json:
    [{name, clip, augmented, release_variant, start_pose_angle_rad, episode_index}]. recovery_dart reads these
    (its DART sources: every source variant + DartAugPerClip augmented starts per clip, spread by angle)."""
    pdir = os.path.join(root, "plans")
    shutil.rmtree(pdir, ignore_errors=True)
    index = []
    for ep_index, (c, variant, rdir, gdir, aug) in sources:
        name = aug["entry"] if aug is not None else (f"{c}__{variant}" if variant else c)
        d = os.path.join(pdir, name)
        os.makedirs(d, exist_ok=True)
        shutil.copy2(os.path.join(gdir, "gr1t2.npz"), os.path.join(d, "gr1t2.npz"))
        shutil.copy2(os.path.join(rdir, "verify.json"), os.path.join(d, "verify.json"))
        pose = (aug or {}).get("pose") or {}
        angle = math.atan2(pose.get("y_mm", 0.0), pose.get("x_mm", 1.0)) if aug is not None else None
        index.append(dict(name=name, clip=c, augmented=aug is not None, release_variant=variant,
                          start_pose_angle_rad=angle, episode_index=ep_index))
    with open(os.path.join(pdir, "index.json"), "w") as f:
        json.dump(dict(format="augment_mimicgen plans v1", plans=index), f, indent=1)
    return len(index)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--dataset-dir", required=True, help="LeRobot root to write (replaced).")
    ap.add_argument("--summary", required=True, help="JSON summary path (outside the dataset).")
    ap.add_argument("--setting", action="append", default=[], metavar="KEY=VALUE",
                    help="Job settings recorded in meta/simulation.json (settings{}).")
    ap.add_argument("--clips-file", required=True)
    ap.add_argument("--expected", type=int, required=True)
    ap.add_argument("--repo-id", default="local/gr1t2_trophy_seat")
    ap.add_argument("--task-file", required=True, help="Text file with the instruction (free text).")
    ap.add_argument("--small-size", type=int, default=256)
    a = ap.parse_args()
    out = os.path.abspath(a.output_dir)
    clips = [ln.strip() for ln in Path(a.clips_file).read_text(encoding="utf-8").splitlines() if ln.strip()][: a.expected]
    task = Path(a.task_file).read_text(encoding="utf-8").strip() or "pick up the cube and seat it in the trophy base"
    rows, lost, seated = [], [], []
    sim = {}
    settings = dict(kv.split("=", 1) for kv in a.setting if "=" in kv)
    for c in clips:
        v = os.path.join(out, "replay", c, "verify.json")
        if os.path.isfile(v):
            r = read_json(v)
            if r.get("scene") and not sim:
                sim = dict(engine=r.get("engine"), versions=r.get("versions"), scene=r["scene"],
                           camera=r.get("camera"), seat_tolerance=(r.get("seat_final") or {}).get("tolerance"),
                           settle_s=r.get("settle_s"), control_hz=r.get("control_hz"))
            rows.append(dict(clip=c, seated=bool(r.get("seated")), skipped=bool(r.get("skipped")),
                             pos_mm=(r.get("seat_final") or {}).get("pos_mm"),
                             rot_deg=(r.get("seat_final") or {}).get("rot_deg"),
                             held=r.get("grasp_held_fraction"), reason=r.get("reason"),
                             release_variant=r.get("release_variant"), seated_variants=r.get("seated_variants")))
            if r.get("seated"):
                seated.append(c)
        else:
            lost.append(c)
    with open(os.path.join(out, "replay_summary.json"), "w", encoding="utf-8") as fh:
        json.dump(dict(clips=len(clips), verified=len(rows), seated=len(seated), seated_clips=seated, lost=lost,
                       rows=rows), fh, indent=1)
    print(f"[dataset] {len(seated)}/{len(clips)} clips seated; lost {lost}")
    if lost:
        print(f"[dataset] ERROR: no verify.json for {lost}: their Replay task did not deliver", file=sys.stderr)
        return 3

    from lerobot.datasets.lerobot_dataset import LeRobotDataset

    root = os.path.abspath(a.dataset_dir)
    if os.path.isdir(root):
        shutil.rmtree(root)   # LeRobotDataset.create refuses an existing root
    s = a.small_size
    feats = {
        "observation.images.ego_view": {"dtype": "video", "shape": (s, s, 3),
                                        "names": ["height", "width", "channels"]},
        "observation.state": {"dtype": "float32", "shape": (len(NAMES),), "names": NAMES},
        "action": {"dtype": "float32", "shape": (len(NAMES),), "names": NAMES},
    }
    fps = None
    episodes = []
    exported = []   # (episode_index, source) of every written episode, for plans/
    ds = None
    sim["settings"] = settings
    # Every verified success is an episode: each seated-and-staying release variant of a clip
    # (replay_variants/<clip>/<profile>/, from retarget/<clip>/variants/<profile>/), else replay/<clip>/.
    sources = []
    for c in clips:
        vroot = os.path.join(out, "replay_variants", c)
        if os.path.isdir(vroot):
            for v in sorted(os.listdir(vroot)):
                vj = os.path.join(vroot, v, "verify.json")
                if os.path.isfile(vj):
                    r = read_json(vj)
                    if r.get("seated") and r.get("seated_stays"):
                        sources.append((c, v, os.path.join(vroot, v), os.path.join(out, "retarget", c, "variants", v),
                                        None))
        elif c in seated:
            sources.append((c, None, os.path.join(out, "replay", c), os.path.join(out, "retarget", c), None))
    n_orig = len(sources)
    # Generate Synthetic Data's augmented episodes (aug/<clip>/replay/<entry>/, planned in aug/<clip>/plans/<entry>/)
    aug_yield = {}
    for c in clips:
        aroot = os.path.join(out, "aug", c, "replay")
        if not os.path.isdir(aroot):
            continue
        n_try = n_ok = 0
        for e in sorted(os.listdir(aroot)):
            vj = os.path.join(aroot, e, "verify.json")
            if not os.path.isfile(vj):
                continue
            r = read_json(vj)
            n_try += 1
            if r.get("seated") and r.get("seated_stays"):
                n_ok += 1
                aug = r.get("augment") or {}
                sources.append((c, aug.get("release_variant"), os.path.join(aroot, e),
                                os.path.join(out, "aug", c, "plans", e), dict(aug, entry=e)))
        aug_yield[c] = dict(episodes_replayed=n_try, seated=n_ok)
    print(f"[dataset] {len(sources)} verified episodes ({n_orig} source replays + {len(sources) - n_orig} augmented) "
          f"from {len({x[0] for x in sources})} source clips")
    for c, variant, rdir, gdir, aug in sources:
        g = load_npz(os.path.join(gdir, "gr1t2.npz"))
        L = load_npz(os.path.join(rdir, "replay_log.npz"))
        hz = int(round(float(g["control_hz"])))
        if fps is None:
            fps = hz
            ds = LeRobotDataset.create(repo_id=a.repo_id, fps=fps, features=feats, root=root,
                                       robot_type="fourier_gr1t2", use_videos=True)
        if hz != fps:
            print(f"[dataset] WARNING: {c} at {hz} Hz != {fps} Hz, skipped", file=sys.stderr)
            continue
        names = [str(x) for x in g["joint_names"]]
        idx = [names.index(n) for n in NAMES]
        mp4 = os.path.join(rdir, f"ego_{s}.mp4")
        if not os.path.isfile(mp4):
            print(f"[dataset] WARNING: {c} seated but has no ego_{s}.mp4 (RecordVideo=false or no encoder); "
                  "left out", file=sys.stderr)
            continue
        frames = decode(mp4)
        n = min(len(frames), len(L["q_actual"]))
        if n < len(L["q_actual"]) - 1:
            print(f"[dataset] WARNING: {c}: {len(frames)} video frames for {len(L['q_actual'])} steps")
        for k in range(n):
            ds.add_frame({"observation.images.ego_view": frames[k],
                          "observation.state": L["q_actual"][k, idx].astype(np.float32),
                          "action": L["q_target"][k, idx].astype(np.float32), "task": task})
        ds.save_episode()
        ep = dict(episode_index=len(episodes), clip=c, release_variant=variant, frames=n, augmented=aug is not None)
        if aug is not None:
            ep.update(augment_entry=aug.get("entry"), sample=aug.get("sample"), start_pose_base=aug.get("pose"))
        exported.append((len(episodes), (c, variant, rdir, gdir, aug)))
        episodes.append(ep)
    if ds is not None:
        ds.finalize()
        shutil.rmtree(os.path.join(root, "images"), ignore_errors=True)   # LeRobot's frame staging, empty now
        os.makedirs(os.path.join(root, "meta"), exist_ok=True)
        with open(os.path.join(root, "meta", "modality.json"), "w") as f:
            json.dump(modality(), f, indent=1)
        with open(os.path.join(root, "meta", "simulation.json"), "w") as f:
            json.dump(simulation(sim), f, indent=1)
        with open(os.path.join(root, "meta", "episode_sources.json"), "w") as f:
            json.dump(episodes, f, indent=1)
        n_plans = export_plans(root, exported)
        print(f"[dataset] exported {n_plans} verified plans to {root}/plans")
    check = verify_written(root, len(episodes), s) if ds is not None else None
    summ = dict(simulation=simulation(sim), verification=check, unique_clips=len({e["clip"] for e in episodes}),
                augmented_episodes=sum(e["augmented"] for e in episodes), augment_yield=aug_yield,repo_id=a.repo_id, root=root if ds else None, fps=fps, task=task,
                episodes=episodes, state_action_names=NAMES, modality=modality(),
                format="LeRobot v3.0 (lerobot e670ac5 / 0.4.3)")
    with open(a.summary, "w") as f:
        json.dump(summ, f, indent=1)
    with open(os.environ.get("PAI_METRICS_FILE", os.devnull), "a") as f:
        f.write("Episodes %d Count\nAugmentedEpisodes %d Count\n"
                % (len(episodes), sum(e["augmented"] for e in episodes)))
    print(f"[dataset] wrote {len(episodes)} episodes to {root if ds else '(none: nothing seated)'}")
    if ds is None:
        print("[dataset] ERROR: no verified episode: nothing seated (see replay_summary.json)", file=sys.stderr)
        return 5
    if check is not None and not check.get("ok"):
        print("[dataset] ERROR: the written dataset failed the load-back check", file=sys.stderr)
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
