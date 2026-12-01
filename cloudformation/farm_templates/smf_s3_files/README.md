# Service-managed fleet with Amazon S3 Files

This CloudFormation template gives AWS Deadline Cloud service-managed fleet workers a shared POSIX
file system backed by an Amazon S3 bucket. Workers mount an
[Amazon S3 Files](https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-files.html) file system
through S3 Files Endpoints, which connect over IAM-authenticated TLS on port 443. You don't need a
VPC, mount targets, a VPC resource endpoint, or an AWS RAM share.

Choose this sample when your jobs need to read and write files in an S3 bucket through normal file
system paths. If your storage already lives in your own VPC (for example FSx or an NFS server), see
[SMF with VPC and FSx](../smf_vpc_fsx/) instead.

## What this sample demonstrates

* Creating an S3 bucket, an S3 Files file system linked to it, and an access point that applies one
  POSIX identity to every request.
* Granting the fleet role the S3 Files Endpoint permissions it needs, scoped to the access point.
* A host configuration script that installs `amazon-efs-utils` 4.0.0 or later and mounts the file
  system with credentials that stay valid for the life of the worker.

```mermaid
graph LR
    subgraph "Your account"
        Bucket[S3 bucket]
        FS[S3 Files file system]
        AP[Access point]
        FleetRole[Fleet role]
        FS <-->|synchronizes| Bucket
        AP --> FS
    end
    subgraph "Deadline Cloud service-managed fleet"
        Worker[Worker host]
    end
    Worker -->|assumes| FleetRole
    Worker -->|"mount over TLS, port 443<br/>(S3 Files Endpoints)"| AP
    Worker -->|large reads| Bucket
```

## Prerequisites

1. An AWS account with permissions to create the resources in this template, in an AWS Region where
   both AWS Deadline Cloud and Amazon S3 Files are available. Workers must be in the same Region as
   the file system.
2. The AWS CLI installed and configured.
3. A Deadline Cloud monitor to view and manage jobs. From the
   [AWS Deadline Cloud management console](https://console.aws.amazon.com/deadlinecloud/home),
   select "Go to Monitor setup" and follow the steps to create a monitor.
4. No service control policy (SCP) that denies `s3files-endpoint:*`. Some organizations deny it to
   keep S3 Files traffic on VPC mount targets.

## How it works

### Network path

S3 Files offers two network paths: VPC mount targets on port 2049, and S3 Files Endpoints on port
443 for clients that run outside a VPC. Service-managed fleet workers don't run in your VPC, but
they do have outbound access on port 443, so they use S3 Files Endpoints. The mount helper tries a
mount target first and falls back to the endpoint automatically.

### Permissions

Access through S3 Files Endpoints is off by default. A principal needs `s3files:CreateMountSession`
and each client action under both the `s3files` and `s3files-endpoint` names. The template grants
the fleet role:

| Action | Why |
|---|---|
| `s3files:CreateMountSession` | The mount helper calls it to get connection details. |
| `s3files:ClientMount`, `s3files:ClientWrite` | Read and write access, only through the sample's access point (`s3files:AccessPointArn` condition). |
| `s3files-endpoint:ClientMount`, `s3files-endpoint:ClientWrite` | The same access over S3 Files Endpoints. |
| `s3:GetObject`, `s3:GetObjectVersion`, `s3:ListBucket` under `deadline/` in the bucket | The client reads large files directly from S3. POSIX permissions don't apply to these reads, so they're limited to the access point's root directory. |

The fleet role, the file system, and the bucket are all in your account, so no file system policy
is needed. To mount a file system in a different account, add a
[file system policy](https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-files-networking-policy-examples.html)
that allows the fleet role.

The template doesn't grant `ClientRootAccess`. The access point maps every request to the
`PosixUid` and `PosixGid` parameters, so files that jobs create have the same owner on every worker
regardless of the job user's UID.

### Host configuration script

Mounting a file system requires root, so the mount happens in the fleet's
[host configuration script](https://docs.aws.amazon.com/deadline-cloud/latest/developerguide/smf-admin.html),
which runs as root before the worker takes any tasks. The script:

1. Installs `amazon-efs-utils` and `python3-botocore`. S3 Files Endpoints need
   `amazon-efs-utils` 4.0.0 or later, which shipped in Amazon Linux 2023 release 2023.12.20261119.
   Service-managed fleet AMIs pin the release they were built with, so the script installs from
   `--releasever=latest`, which can also update the packages those two depend on. The script
   installs only 4.x versions so that a future major version doesn't change behavior unexpectedly.
2. Installs a root-only credentials helper and an AWS CLI profile that uses it as a
   `credential_process`. The mount helper, the efs-proxy process, and the watchdog reauthenticate
   every few minutes and don't read credentials from environment variables, so the fleet role
   credentials that the host configuration script receives aren't enough on their own. The helper
   returns the fleet role credentials that the worker agent caches and refreshes in
   `/var/lib/deadline/credentials/`, so the mount keeps working for the life of the worker.
3. Mounts the file system through the access point at `MountPath` (default `/mnt/s3files`).

If any step fails, the script exits with an error and the worker shuts down instead of taking jobs
it can't run.

## Setup

### Deploy the CloudFormation template

1. Download the [deadline-cloud-smf-s3-files-template.yaml](deadline-cloud-smf-s3-files-template.yaml)
   CloudFormation template.
2. From the [CloudFormation management console](https://console.aws.amazon.com/cloudformation/),
   navigate to Create Stack > With new resources (standard).
3. Upload the template file.
4. Enter a stack name like "SMF-S3-Files" and adjust parameters as needed. To add the fleet and
   queue to a farm you already have, set `ExistingFarmId`.
5. Check "I acknowledge that AWS CloudFormation might create IAM resources" and create the stack.

Or use the AWS CLI:

```bash
aws cloudformation deploy \
  --stack-name SMF-S3-Files \
  --template-file deadline-cloud-smf-s3-files-template.yaml \
  --capabilities CAPABILITY_IAM
```

### Grant yourself access to the farm

From the [AWS Deadline Cloud management console](https://console.aws.amazon.com/deadlinecloud/home),
navigate to the farm, select the "Access management" tab, then "Users", and add yourself with
"Owner" access.

## Submit a test job

The [test-job.yaml](test-job.yaml) job template checks that the file system is mounted and that the
job user gets permission denied when it tries to read the credentials helper, the mount's AWS
profile, the worker agent's credentials, and the mount helper's certificates and keys. It then
writes a file to the file system and reads the file back.

```bash
FARM_ID=$(aws cloudformation describe-stacks --stack-name SMF-S3-Files \
  --query 'Stacks[0].Outputs[?OutputKey==`FarmId`].OutputValue' --output text)
QUEUE_ID=$(aws cloudformation describe-stacks --stack-name SMF-S3-Files \
  --query 'Stacks[0].Outputs[?OutputKey==`QueueId`].OutputValue' --output text)

aws deadline create-job \
  --farm-id $FARM_ID \
  --queue-id $QUEUE_ID \
  --template file://test-job.yaml \
  --template-type YAML \
  --priority 50
```

If you deployed with a different `MountPath`, pass it to the job too, for example
`--parameters '{"MountPath": {"string": "/mnt/data"}}'`.

To check that a long-lived mount keeps working after the fleet role credentials it started with
expire, keep the job writing for longer than an hour:

```bash
aws deadline create-job \
  --farm-id $FARM_ID \
  --queue-id $QUEUE_ID \
  --template file://test-job.yaml \
  --template-type YAML \
  --priority 50 \
  --parameters '{"DurationMinutes": {"int": "90"}}'
```

Files that jobs write appear in the bucket under the access point's root directory, `deadline/`,
after S3 Files synchronizes them, usually within a minute:

```bash
BUCKET=$(aws cloudformation describe-stacks --stack-name SMF-S3-Files \
  --query 'Stacks[0].Outputs[?OutputKey==`DataBucketName`].OutputValue' --output text)
aws s3 ls s3://$BUCKET/deadline/test-output/
```

Objects you put in the bucket appear in the file system the same way. The test job prints a
checksum of every file under `test-input/`. Files of 1 MiB or more are read directly from S3, so
uploading a large file checks that path:

```bash
head -c 67108864 /dev/urandom > big.bin
sha256sum big.bin
aws s3 cp big.bin s3://$BUCKET/deadline/test-input/big.bin
```

## Parameters and outputs

| Parameter | Default | Description |
|---|---|---|
| `ExistingFarmId` | (empty) | Farm to add the fleet and queue to. Leave empty to create a farm. |
| `FarmName`, `FleetName`, `QueueName` | | Display names. `FarmName` is ignored when `ExistingFarmId` is set. |
| `MountPath` | `/mnt/s3files` | Where workers mount the file system. |
| `PosixUid`, `PosixGid` | `2000` | POSIX identity the access point applies to every request. |
| `MaxWorkerCount`, `MinVcpu`, `MaxVcpu`, `MinMemoryMiB`, `MaxMemoryMiB`, `InstanceMarketType` | | Fleet sizing. |

The stack outputs the farm, fleet, and queue IDs, the bucket name, the file system and access point
IDs, and the mount path.

## Security, cost, and cleanup

* **Every queue on the fleet sees the mount.** The host configuration script mounts the file system
  once per worker with the fleet role, so jobs from every queue associated with the fleet can read
  and write it. Use a separate fleet for queues that must not share data.
* **Fleet role credentials.** The credentials helper is readable and runnable only by root. It
  returns the same fleet role credentials that the host configuration script already receives, and
  job users can't run it. The test job fails if the job user can read any of these credentials.
* **Restricting the network path.** To let the fleet role connect only through S3 Files Endpoints,
  or to deny endpoint access for other principals, use the `s3files:AccessedViaRegionalEndpoint`
  condition key. See
  [policy examples for network access](https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-files-networking-policy-examples.html).
* **Revoking access.** When you remove the fleet role's permissions, S3 Files rejects new
  connections immediately and existing connections at their next reauthentication, within 5
  minutes.
* **Cost.** S3 Files Endpoints have no additional charge. You pay for S3 Files storage and access,
  S3 storage and requests (the bucket keeps versions), and the fleet's compute. See
  [Amazon S3 pricing](https://aws.amazon.com/s3/pricing/).

To delete the resources:

```bash
aws cloudformation delete-stack --stack-name SMF-S3-Files
```

The bucket has `DeletionPolicy: Retain`, so it and your data remain after the stack is deleted.
Empty and delete it yourself when you no longer need it. Because versioning is enabled, delete all
object versions, for example from the S3 console's "Empty" action.

## Troubleshooting

Host configuration output is in the worker's log stream in the `/aws/deadline/<farm-id>/<fleet-id>`
CloudWatch Logs log group. The mount helper also logs to `/var/log/amazon/efs/mount.log` on the
worker.

| Symptom | Likely cause |
|---|---|
| Workers start and stop repeatedly and jobs stay in the Ready state | The host configuration script is failing. Check the worker log. |
| `Failed to resolve "<az>.fs-....s3files.<region>.on.aws"` ... `ensure that the VPC has an S3Files mount target` | `amazon-efs-utils` is older than 4.0.0 and doesn't support S3 Files Endpoints. |
| `Access denied` or `mount.nfs4: access denied by server` | The fleet role is missing an `s3files` or `s3files-endpoint` action, the mount doesn't use the access point that the policy names, or an SCP denies `s3files-endpoint:*`. |
| The mount works and later fails with I/O errors | The mount can't refresh credentials. Run `/usr/local/sbin/deadline-fleet-role-credentials` as root on the worker to check that it returns credentials. |

## Related resources

* [Connecting to your file system over VPC mount targets and S3 Files Endpoints](https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-files-networking.html)
* [Permissions for S3 Files Endpoints](https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-files-networking-endpoint-permissions.html)
* [Run scripts as an administrator to configure workers](https://docs.aws.amazon.com/deadline-cloud/latest/developerguide/smf-admin.html)
* [SMF with VPC and FSx](../smf_vpc_fsx/)
