# Change the job user UID and GID on Linux service-managed fleets

Renumber `job-user` on Linux service-managed fleet (SMF) workers so that jobs present the UID and
GID your shared storage expects. Use this sample when storage that authorizes by numeric ID, such as
an NFS export, rejects files that jobs write.

## Problem

Jobs on Linux SMF workers run as `job-user`. By default `job-user` has UID 1001 and primary GID
1002. Storage that authorizes by numeric ID, such as PixStor over NFS with `AUTH_SYS`, sees only
those numbers. Unless the storage maps 1001:1002 to an account it trusts, it rejects reads and
writes from your jobs.

## Solution

Add a script to the fleet's host configuration that renumbers `job-user` at worker boot, before the
worker agent starts. Jobs then run under the new IDs, and the new IDs own the files that jobs create.

Results from a test on 26 November 2026, with 5000:5000 as an arbitrary target:

| Fleet | `job-user` UID:GID | Owner of a file the job created |
|---|---|---|
| Without the script | 1001:1002 | 1001:1002 |
| With the script | 5000:5000 | 5000:5000 |

In the same test:

* The worker started normally and ran jobs.
* The worker agent user, `deadline-worker`, stayed a member of the `job-user` group under the new
  GID, so the agent can still share session files with jobs.
* No files on the root volume kept the old IDs.

## What is a host configuration script?

A host configuration script is a script that you attach to a fleet. Deadline Cloud runs it with
administrator privileges (root on Linux) on every new worker, after the worker starts and before it
runs any tasks. It runs once per worker. Use it for setup that a job can't do as `job-user`, such as
installing software or changing local accounts.

If the script exits with a non-zero code, the worker shuts down and the fleet launches a replacement.
The script output goes to the fleet's CloudWatch log group. For details, see
[Run host configuration scripts with administrator privileges](https://docs.aws.amazon.com/deadline-cloud/latest/developerguide/smf-admin.html).

## The script

[`linux.sh`](linux.sh) takes three settings at the top:

```bash
NEW_UID=5000
NEW_GID=5000
FAIL_EXIT_CODE=0
```

Set `NEW_UID` and `NEW_GID` to the UID and GID your storage expects. When the script runs, it:

1. Logs the current IDs for `job-user` and `deadline-worker`.
2. Checks that no other account already uses the target UID or GID. If one does, it stops.
3. Runs `groupmod` and `usermod` to renumber `job-user` and its primary group.
4. After each command succeeds, re-owns files on the root filesystem that the old GID or UID still
   owns. `usermod` re-owns only the home directory. If a command fails, the script leaves those
   files alone, so `job-user` keeps access to them.
5. Logs the new IDs and one `RESULT:` line: `SUCCESS`, `NO-OP` (already renumbered), or
   `FAILED` with the reason.
6. On `FAILED`, exits with `FAIL_EXIT_CODE`. The default of 0 lets the worker start and run jobs
   under the old IDs, so check the `RESULT:` line to confirm the change.

If you'd rather a worker shut down than run jobs under the wrong IDs, set `FAIL_EXIT_CODE=1`. The
fleet then replaces a failed worker instead of running jobs on it.

## Prerequisites

* A Deadline Cloud farm with a Linux service-managed fleet.
* Permission to update the fleet, `deadline:UpdateFleet`.
* The UID and GID your storage expects for render jobs.
* For the AWS CLI setup, the AWS CLI and `jq` 1.6 or later.

## Setup

Test on a separate fleet with a maximum worker count of 1 before you change a production fleet.

### Console

1. Edit `linux.sh` and set `NEW_UID` and `NEW_GID`.
2. Open the [Deadline Cloud console](https://console.aws.amazon.com/deadlinecloud/home) and open
   your fleet.
3. On the **Fleet details** page, choose the **Configurations** tab.
4. Paste the contents of `linux.sh` into the **Script** field, or choose **Import** to load it.
5. Set the timeout to 300 seconds.
6. Choose **Save changes**.

### AWS CLI

Edit `linux.sh` and set `NEW_UID` and `NEW_GID`, then run from this directory:

```console
aws deadline update-fleet \
  --farm-id farm-1234567890abcdef1234567890abcdef \
  --fleet-id fleet-1234567890abcdef1234567890abcdef \
  --host-configuration "$(jq -n --rawfile body linux.sh '{scriptBody: $body, scriptTimeoutSeconds: 300}')"
```

`update-fleet` replaces the fleet's whole host configuration. If the fleet already has a script,
such as one that mounts the share, merge the two into one script and renumber the user first.

### Replace running workers

The new host configuration applies only to workers launched after you save it. Running workers keep
1001:1002 until they're replaced. Idle workers scale in on their own, and new workers launch with the
script. To replace every worker at once, set the fleet's maximum worker count to 0, wait for the
workers to stop, and then restore it. Do this when no jobs are running on the fleet.

## Verify

1. In CloudWatch Logs, open the fleet's log group, `/aws/deadline/farm-XXXXX/fleet-YYYYY`, and a
   worker's stream, `worker-ZZZZZ`. Find the `RESULT:` line. A successful run logs:

   ```text
   [uidgid] RESULT: SUCCESS - job-user changed from 1001:1002 to 5000:5000
   ```

   To check every worker in the fleet, run this CloudWatch Logs Insights query on the log group:

   ```text
   fields @timestamp, @logStream, @message
   | filter @message like "[uidgid] RESULT:"
   | sort @timestamp desc
   ```

2. Submit a job that prints its IDs and creates a file. From the repository root, with the
   [Bash CLI job](../../job_bundles/cli_job/) bundle and your default farm and queue:

   ```console
   deadline bundle submit job_bundles/cli_job \
     -p BashScript='id; touch ./uidgid_probe; ls -ln ./uidgid_probe' \
     -p DataDir=/tmp/uidgid_probe
   ```

   The task log shows the new IDs on both lines:

   ```text
   uid=5000(job-user) gid=5000(job-user) groups=5000(job-user),5(tty),1001(deadline-job-users),1003(conda-group)
   -rw-r-----. 1 5000 5000 0 Nov 26 16:46 ./uidgid_probe
   ```

<details>
<summary>Full host configuration output from the test</summary>

```text
--------- Running Host Configuration Script ---------
[uidgid] ---- BEFORE ----
[uidgid] id job-user: uid=1001(job-user) gid=1002(job-user) groups=1002(job-user),5(tty),1001(deadline-job-users),1003(conda-group)
[uidgid] getent passwd: job-user:x:1001:1002::/home/job-user:/bin/bash
[uidgid] getent group: job-user:x:1002:deadline-worker
[uidgid] id deadline-worker: uid=993(deadline-worker) gid=993(deadline-worker) groups=993(deadline-worker),1001(deadline-job-users),1002(job-user),1003(conda-group)
[uidgid] processes as job-user:
[uidgid] home: drwx------. 2 1001 1002 62 Nov 19 09:47 /home/job-user
[uidgid] re-owning files with old UID 1001 / GID 1002
[uidgid] leftover files with old UID: 0, old GID: 0
[uidgid] ---- AFTER ----
[uidgid] id job-user: uid=5000(job-user) gid=5000(job-user) groups=5000(job-user),5(tty),1001(deadline-job-users),1003(conda-group)
[uidgid] getent passwd: job-user:x:5000:5000::/home/job-user:/bin/bash
[uidgid] getent group: job-user:x:5000:deadline-worker
[uidgid] id deadline-worker: uid=993(deadline-worker) gid=993(deadline-worker) groups=993(deadline-worker),1001(deadline-job-users),5000(job-user),1003(conda-group)
[uidgid] processes as job-user:
[uidgid] home: drwx------. 2 5000 5000 62 Nov 19 09:47 /home/job-user
[uidgid] RESULT: SUCCESS - job-user changed from 1001:1002 to 5000:5000
--------- Finished running Host Configuration Script, exit code: 0 ---------
Worker Agent host configuration succeeded. Starting worker session loop.
```

</details>

## Points to consider

* **Supplementary groups.** `job-user` also belongs to `deadline-job-users` (GID 1001) and
  `conda-group` (GID 1003), and the script leaves both unchanged. NFS with `AUTH_SYS` sends
  supplementary GIDs as well as the primary GID. If your storage checks them, add `groupmod` lines
  for those groups and re-own their files the same way. The test didn't cover renumbering them.
* **Every fleet that mounts the share needs the script.** A queue can send jobs to several fleets.
  A fleet without the script still presents 1001:1002.
* **New workers only.** See [Replace running workers](#replace-running-workers).
* **Mount order.** If your host configuration script also mounts the share, renumber the user
  before you mount it.
* **Root filesystem only.** The re-own step uses `find / -xdev`, so it doesn't cross into other
  mounted filesystems. Files that the old IDs own on the share aren't changed.

## Security

The script runs as root and changes a local account. It doesn't grant `job-user` any new privilege.
Pick a UID and GID that your storage maps to an account with only the access render jobs need.

## Troubleshooting

| `RESULT:` line | Cause | Fix |
|---|---|---|
| `FAILED - UID 5000 already used by <name>` | Another account on the worker AMI already has the target UID. | Choose a different UID, or map the storage to a free one. |
| `FAILED - GID 5000 already used by <name>` | Another group already has the target GID. | Choose a different GID. |
| `FAILED - job-user or group job-user not found` | The worker image has no `job-user`. | Check that the fleet is a Linux service-managed fleet. |
| `FAILED - groupmod/usermod rc=1` | `groupmod` or `usermod` failed. `usermod` refuses to renumber a user that has running processes. | Read the `processes as job-user` line in the `BEFORE` block, and the command's error just above the `RESULT:` line. |
| No `RESULT:` line | The script didn't run, or it hit the timeout. | Check that the fleet saved the host configuration and that the worker launched after the change. |

## Related resources

* [Run host configuration scripts with administrator privileges](https://docs.aws.amazon.com/deadline-cloud/latest/developerguide/smf-admin.html)
* [`update-fleet` CLI reference](https://docs.aws.amazon.com/cli/latest/reference/deadline/update-fleet.html)
* [Passwordless sudo for job user](../sudo_for_job_user/), another sample that changes `job-user`
