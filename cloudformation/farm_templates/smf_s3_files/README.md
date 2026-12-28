# Service-managed fleet with Amazon S3 Files

This CloudFormation template gives AWS Deadline Cloud service-managed fleet workers a shared POSIX
file system backed by an Amazon S3 bucket. Workers mount an
[Amazon S3 Files](https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-files.html) file system
through S3 Files Endpoints, which connect over IAM-authenticated TLS on port 443. You don't need a
VPC, mount targets, a VPC resource endpoint, or an AWS RAM share.

If your storage is in your own VPC, such as FSx or an NFS server, see
[SMF with VPC and FSx](../smf_vpc_fsx/) instead.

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

* An AWS Region where both AWS Deadline Cloud and Amazon S3 Files are available.
* Service-managed fleet workers with worker agent 0.33.8 or later and `amazon-efs-utils` 4.0.0 or
  later. Current service-managed fleet AMIs include both.
* No service control policy (SCP) that denies `s3files-endpoint:*`.

## How it works

The template creates a versioned S3 bucket, an S3 Files file system linked to it, an access point
that applies one POSIX identity (`PosixUid`:`PosixGid`, default 2000:2000) to every request, and a
fleet and queue. The fleet's
[host configuration script](https://docs.aws.amazon.com/deadline-cloud/latest/developerguide/smf-admin.html)
runs as root before the worker takes any tasks and mounts the file system with the fleet role:

```bash
aws configure set credential_process "$DEADLINE_FLEET_ROLE_CREDENTIAL_PROCESS" --profile deadline-fleet
mkdir -p /mnt/s3files && mount -t s3files -o accesspoint=<access-point-id>,awsprofile=deadline-fleet <file-system-id>:/ /mnt/s3files
```

The mount helper reauthenticates every 5 minutes, so it needs credentials that keep working after the
script exits.
`DEADLINE_FLEET_ROLE_CREDENTIAL_PROCESS` points to a script that prints the Fleet Role credentials
the worker agent keeps refreshed, and the `deadline-fleet` profile hands it to the mount helper. Service-managed fleet
AMIs include `amazon-efs-utils`, which provides `mount -t s3files`.

The fleet role gets these permissions:

| Action | Why |
|---|---|
| `s3files:CreateMountSession` | The mount helper calls it to get connection details. |
| `s3files:ClientMount`, `s3files:ClientWrite` | Read and write through the sample's access point. |
| `s3files-endpoint:ClientMount`, `s3files-endpoint:ClientWrite` | The same access over S3 Files Endpoints. |
| `s3:GetObject`, `s3:GetObjectVersion`, `s3:ListBucket` under `deadline/` | The client reads large files directly from S3, limited to the access point's root directory. |

## Setup

```bash
aws cloudformation deploy \
  --stack-name SMF-S3-Files \
  --template-file deadline-cloud-smf-s3-files-template.yaml \
  --capabilities CAPABILITY_IAM
```

To add the fleet and queue to a farm you already have, add
`--parameter-overrides ExistingFarmId=farm-...`. Then, from the
[Deadline Cloud console](https://console.aws.amazon.com/deadlinecloud/home), add yourself to the
farm with "Owner" access.

## Submit a test job

[test-job.yaml](test-job.yaml) checks that the file system is mounted, that the job user can't read
the mount's credentials, and that it can write a file and read it back. If you deployed with a
different `MountPath`, pass it with `--parameters '{"MountPath": {"string": "/mnt/data"}}'`.

```bash
output() {
  aws cloudformation describe-stacks --stack-name SMF-S3-Files \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
aws deadline create-job --farm-id $(output FarmId) --queue-id $(output QueueId) \
  --template file://test-job.yaml --template-type YAML --priority 50
```

Add `--parameters '{"DurationMinutes": {"int": "90"}}'` to keep writing for longer than the fleet
role credentials last. Files appear in the bucket under `deadline/test-output/` within about a
minute, and objects you upload under `deadline/test-input/` appear in the file system, where the
test job checksums them.

## Security and cost

* **Every queue on the fleet sees the mount**, because it's made once per worker with the fleet
  role. Use a separate fleet for queues that must not share data.
* **Credentials.** Root and the worker agent user can run the credential process, and job users
  can't. Don't set the queue to run jobs as the worker agent user.
* **Revoking access.** When you remove the fleet role's permissions, S3 Files rejects existing
  connections at their next reauthentication, within 5 minutes.
* **Cost.** S3 Files Endpoints have no additional charge. You pay for S3 Files storage and access,
  S3 storage and requests, and the fleet's compute.
* **Object versions.** S3 Files requires bucket versioning, so overwritten and deleted files stay in
  the bucket, and you pay to store them. The template doesn't expire them. To limit the cost, add a
  lifecycle rule to `DataBucket`. This one permanently deletes versions 7 days after they're replaced
  or deleted:

  ```yaml
  LifecycleConfiguration:
    Rules:
      - Id: ExpireNoncurrentVersions
        Status: Enabled
        NoncurrentVersionExpiration:
          NoncurrentDays: 7
  ```

## Cleanup

```bash
aws cloudformation delete-stack --stack-name SMF-S3-Files
```

The bucket is retained. Empty it (including all object versions) and delete it yourself.

## Troubleshooting

Host configuration output is in the worker's log stream in the `/aws/deadline/<farm-id>/<fleet-id>`
log group. The mount helper logs to `/var/log/amazon/efs/mount.log` on the worker.

| Symptom | Cause |
|---|---|
| Workers keep starting and stopping, and jobs stay Ready | The host configuration script is failing. Check the worker log. |
| `DEADLINE_FLEET_ROLE_CREDENTIAL_PROCESS: unbound variable` | The worker agent is older than 0.33.8. |
| `Failed to resolve "<az>.fs-....s3files.<region>.on.aws"` | `amazon-efs-utils` is older than 4.0.0, which is the first version with S3 Files Endpoints. |
| `Access denied` | The fleet role is missing an `s3files` or `s3files-endpoint` action, or an SCP denies `s3files-endpoint:*`. |

## Related resources

* [S3 Files networking: VPC mount targets and S3 Files Endpoints](https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-files-networking.html)
* [Permissions for S3 Files Endpoints](https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-files-networking-endpoint-permissions.html)
* [Run scripts as an administrator to configure workers](https://docs.aws.amazon.com/deadline-cloud/latest/developerguide/smf-admin.html)
