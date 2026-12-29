# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
"""LeRobot v3.0 dataset of the verified DART perturb-and-recover episodes (merge-ready with augment_mimicgen's).

Same format, features, joint order (augment_mimicgen_build_dataset.NAMES, 29) and modality.json as augment_mimicgen's
dataset.
Per episode: observation.state = MEASURED joints, observation.images.ego_view = the replay's ego_256.mp4,
action = the expert LABEL (q_label: the plan's target, or during a perturbation's injection the recovery command
from the perturbed state; see recovery_dart_perturb.py), task = the instruction.

An episode is kept when its replay seated and stays (verify_metrics, as every other replay) AND the cube had not
moved more than --max-pregrasp-cube-mm before the close phase (a perturbed hand must not shove the cube and
succeed anyway). meta/episode_sources.json records per episode: source entry and clip, the perturbation events
(time, steps, joint offset, sigma), and the measured wrist excursion at each event's peak (mm / deg vs the plan's
own wrist pose).

One build per kind (reach / carry), each its own task, so a timeout in one kind does not lose the other; recovery_dart_merge.py joins them into the typed `dataset`.

Usage: python recovery_dart_build_dataset.py --dart-dir OUT/dart_reach --dataset-dir OUT/datasets/reach \
           --summary OUT/datasets/reach_summary.json --repo-id local/gr1t2_trophy_dart_reach --task-file F
"""

import argparse
import glob
import json
import os
import shutil
import sys

import numpy as np
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import augment_mimicgen_build_dataset as BD  # noqa: E402
import verify_metrics as vm  # noqa: E402


def dm_phases(row):
    return sorted({e["phase"] for e in row["events"]})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dart-dir", required=True)
    ap.add_argument("--dataset-dir", required=True, help="LeRobot root to write (replaced).")
    ap.add_argument("--summary", required=True)
    ap.add_argument("--setting", action="append", default=[], metavar="KEY=VALUE")
    ap.add_argument("--repo-id", default="local/gr1t2_trophy_dart")
    ap.add_argument("--task-file", required=True)
    ap.add_argument("--small-size", type=int, default=256)
    ap.add_argument("--max-pregrasp-cube-mm", type=float, default=3.0)
    a = ap.parse_args()
    dart = os.path.abspath(a.dart_dir)
    task = Path(a.task_file).read_text(encoding="utf-8").strip() or "pick up the cube and seat it in the trophy base"
    rows, keep = [], []
    for vj in sorted(glob.glob(os.path.join(dart, "replay_*", "*", "verify.json"))):
        e = os.path.basename(os.path.dirname(vj))
        r = BD.read_json(vj)
        rdir = os.path.dirname(vj)
        # arrays only, files closed: `keep` holds every kept episode, and open npz handles hit the 1024
        # descriptor limit (seen with hundreds of carry episodes)
        L = BD.load_npz(os.path.join(rdir, "replay_log.npz"))
        P = BD.load_npz(os.path.join(dart, "plans", e, "gr1t2.npz"), allow_pickle=False)
        pn = [str(x) for x in P["phase_names"]]
        close0 = int(np.flatnonzero(L["phase"] == pn.index("close"))[0])
        Tb0 = np.linalg.inv(L["T_base"][0])
        c0, c1 = (Tb0 @ L["T_cube"][0])[:3, 3], (Tb0 @ L["T_cube"][close0])[:3, 3]
        shove_mm = float(np.linalg.norm(c1 - c0) * 1000)
        meta = json.loads(str(P["meta"]))
        dm = meta.get("dart", {})
        # measured wrist excursion at each event's peak vs the plan's own wrist pose
        Twr = P["T_world_robot"]
        exc = []
        for ev in dm.get("events", []):
            k = ev["start_step"] + ev["inject_steps"] - 1
            Tn = Twr @ P["eef_achieved_right"][k]
            Ta = L["T_rhand"][k]
            exc.append(dict(step=k, wrist_mm=round(float(np.linalg.norm(Ta[:3, 3] - Tn[:3, 3]) * 1000), 1),
                            wrist_deg=round(vm.rot_angle_deg(Tn[:3, :3].T @ Ta[:3, :3]), 1)))
        ok = bool(r.get("seated") and r.get("seated_stays") and shove_mm <= a.max_pregrasp_cube_mm
                  and "q_label" in L)
        if ok and not os.path.isfile(os.path.join(rdir, f"ego_{a.small_size}.mp4")):
            print(f"[dart-dataset] WARNING: {e} seated but has no ego_{a.small_size}.mp4 (no video encoder); "
                  "left out", file=sys.stderr)
            ok = False
        sf = r.get("seat_final") or {}
        row = dict(entry=e, source_entry=dm.get("source_entry"), seated=bool(r.get("seated")),
                   seated_stays=bool(r.get("seated_stays")), pos_mm=sf.get("pos_mm"), rot_deg=sf.get("rot_deg"),
                   held=r.get("grasp_held_fraction"), pregrasp_cube_shove_mm=round(shove_mm, 2), kept=ok,
                   events=dm.get("events", []), wrist_excursion=exc,
                   source_clip=(meta.get("augment") or {}).get("source_clip") or meta.get("source_demo"),
                   source_augmented=bool(meta.get("augment")))
        rows.append(row)
        if ok:
            keep.append((row, rdir, P, L))
    os.makedirs(os.path.dirname(os.path.abspath(a.summary)), exist_ok=True)
    print(f"[dart-dataset] {len(keep)}/{len(rows)} perturbed episodes kept "
          f"(seated {sum(r['seated'] for r in rows)}, pre-grasp shove > {a.max_pregrasp_cube_mm} mm "
          f"{sum(r['pregrasp_cube_shove_mm'] > a.max_pregrasp_cube_mm for r in rows)})")
    with open(os.path.join(dart, "dart_summary.json"), "w") as f:
        json.dump(dict(rows=rows), f, indent=1)

    root = os.path.abspath(a.dataset_dir)
    if os.path.isdir(root):
        shutil.rmtree(root)
    if not keep:
        with open(a.summary, "w") as f:
            json.dump(dict(repo_id=a.repo_id, root=None, episodes=0, attempted=len(rows)), f, indent=1)
        print("[dart-dataset] nothing to write: no perturbed episode seated")
        return 0
    from lerobot.datasets.lerobot_dataset import LeRobotDataset
    s = a.small_size
    feats = {
        "observation.images.ego_view": {"dtype": "video", "shape": (s, s, 3), "names": ["height", "width", "channels"]},
        "observation.state": {"dtype": "float32", "shape": (len(BD.NAMES),), "names": BD.NAMES},
        "action": {"dtype": "float32", "shape": (len(BD.NAMES),), "names": BD.NAMES},
    }
    ds, episodes, sim = None, [], {}
    for row, rdir, P, L in keep:
        if ds is None:
            ds = LeRobotDataset.create(repo_id=a.repo_id, fps=int(round(float(P["control_hz"]))), features=feats,
                                       root=root, robot_type="fourier_gr1t2", use_videos=True)
            vr = BD.read_json(os.path.join(rdir, "verify.json"))
            sim = dict(engine=vr.get("engine"), versions=vr.get("versions"), scene=vr.get("scene"),
                       camera=vr.get("camera"), seat_tolerance=(vr.get("seat_final") or {}).get("tolerance"),
                       settle_s=vr.get("settle_s"), control_hz=vr.get("control_hz"),
                       settings=dict(kv.split("=", 1) for kv in a.setting if "=" in kv))
        names = [str(x) for x in P["joint_names"]]
        idx = [names.index(n) for n in BD.NAMES]
        frames = BD.decode(os.path.join(rdir, f"ego_{s}.mp4"))
        n = min(len(frames), len(L["q_actual"]))
        for k in range(n):
            ds.add_frame({"observation.images.ego_view": frames[k],
                          "observation.state": L["q_actual"][k, idx].astype(np.float32),
                          "action": L["q_label"][k, idx].astype(np.float32), "task": task})
        ds.save_episode()
        ev = row["events"]
        episodes.append(dict(episode_index=len(episodes), clip=row["source_clip"], source_entry=row["source_entry"],
                             dart_entry=row["entry"], frames=n, augmented=True, perturbation=("dart_arm_joint_offset_carry" if set(dm_phases(row)) & {"transport", "insert"}
                                           else "dart_arm_joint_offset"),
                             perturb_phases=dm_phases(row),
                             source_augmented=row["source_augmented"], n_perturbations=len(ev),
                             sigma_rad=ev[0]["sigma_rad"] if ev else None,
                             max_dq_norm_rad=max((e["dq_norm_rad"] for e in ev), default=None),
                             max_wrist_mm=max((x["wrist_mm"] for x in row["wrist_excursion"]), default=None),
                             max_wrist_deg=max((x["wrist_deg"] for x in row["wrist_excursion"]), default=None),
                             events=ev, wrist_excursion=row["wrist_excursion"]))
    ds.finalize()
    shutil.rmtree(os.path.join(root, "images"), ignore_errors=True)   # LeRobot's frame staging, empty now
    os.makedirs(os.path.join(root, "meta"), exist_ok=True)
    with open(os.path.join(root, "meta", "modality.json"), "w") as f:
        json.dump(BD.modality(), f, indent=1)
    simj = BD.simulation(sim)
    simj["deviations_from_nvidia_asset"].append(
        "DART episodes: actions are expert labels (recovery commands) during injected arm perturbations; the "
        "executed targets (with the injected offset) are in each replay's q_target.")
    with open(os.path.join(root, "meta", "simulation.json"), "w") as f:
        json.dump(simj, f, indent=1)
    with open(os.path.join(root, "meta", "episode_sources.json"), "w") as f:
        json.dump(episodes, f, indent=1)
    check = BD.verify_written(root, len(episodes), s)
    summ = dict(repo_id=a.repo_id, root=root if ds else None, episodes=len(episodes),
                attempted=len(rows), unique_clips=len({e["clip"] for e in episodes}),
                unique_source_entries=len({e["source_entry"] for e in episodes}), verification=check,
                state_action_names=BD.NAMES, modality=BD.modality(), format="LeRobot v3.0 (lerobot e670ac5 / 0.4.3)")
    with open(a.summary, "w") as f:
        json.dump(summ, f, indent=1)
    print(f"[dart-dataset] wrote {len(episodes)} episodes; load-back {check}")
    return 4 if check is not None and not check.get("ok") else 0


if __name__ == "__main__":
    sys.exit(main())
