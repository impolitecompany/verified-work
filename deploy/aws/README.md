# deploy/aws

A Terraform module that runs the service as one container on ECS Fargate, with a small RDS
PostgreSQL database, secrets in AWS Secrets Manager and HTTPS ingress through a Cloudflare Tunnel.

Status: `terraform fmt` and `terraform validate` pass (Terraform 1.15.8, AWS provider 6.75.0, random
provider 3.9.1, checked on 2026-12-15). The module has never been planned or applied against an AWS
account. Expect to fix small things on the first apply, most likely in the deploy role policy below.

## What the module creates

| Resource | Notes |
|---|---|
| ECR repository `<name>` | Optional (`create_ecr_repository`). Tags are immutable, images are scanned on push, the 20 newest are kept. |
| CloudWatch log group `/ecs/<name>` | Retention from `log_retention_days` (30). |
| ECS cluster, task definition, service `<name>` | Fargate, one task, 0.25 vCPU and 512 MB by default, ARM64 by default. |
| Container `service` | The image in `var.image`. Health check: `GET /healthz` on `127.0.0.1:$PORT`. |
| Container `cloudflared` | The ingress (see "Ingress"). It starts after `service` is healthy. |
| Task role `<name>-task` | `kms:Sign` and `kms:GetPublicKey` on the ARNs in `kms_signing_key_arns`. Nothing else. |
| Execution role `<name>-execution` | Pull from the one ECR repository, write to the one log group, read the injected secrets. |
| RDS PostgreSQL `<name>-db` | `db.t4g.micro`, 20 GiB gp3, encrypted, private subnets, not publicly accessible, 7 days of automated backups, deletion protection on, a final snapshot on deletion. |
| Secrets Manager secrets `<name>/...` | `database-url` (value written by Terraform), `cloudflare-tunnel-token` and one per entry of `var.secrets` (values written by the operator). |
| Security groups `<name>-task`, `<name>-db` | Task: no inbound rule, all outbound. Database: port 5432 from the task's group only, no outbound rule. |
| VPC (optional, `create_vpc`) | Two public subnets for the task, two private subnets for the database, an internet gateway, no NAT gateway. |

### Why exactly one task

The service takes per-process locks and runs in-process background timers for settlement and for data
retention. Two tasks running at once would each fire those timers and would double-send. The module
therefore fixes the following, and none of it should be changed:

- `desired_count` accepts only 0 or 1, and there is no autoscaling.
- Deployments stop the old task before they start the new one
  (`deployment_minimum_healthy_percent = 0`, `deployment_maximum_percent = 100`). Every deployment is
  a short outage, by design.
- Availability zone rebalancing is disabled, because it starts a task before it stops one.

Do not start a second copy by hand with `aws ecs run-task`. ECS counts a task that is still shutting
down differently from a running one, so the two settings above make an overlap of two live processes
very unlikely but ECS does not promise that it is impossible. If double-sending must be impossible, the
guarantee has to come from a lock in the database, not from the scheduler.

## Ingress: Cloudflare Tunnel, not a load balancer

Two options were compared for a single small service.

| | (a) Application Load Balancer + ACM certificate | (b) `cloudflared` sidecar (chosen) |
|---|---|---|
| Inbound rules on the task | Port 8000 from the load balancer's security group | None |
| Extra AWS resources | Load balancer, listener, target group, certificate, a second security group | One more container in the same task, one more secret |
| Fixed monthly cost | See "Cost difference between the ingress options" | No AWS charge beyond the secret; the Tunnel itself is free |
| TLS ends at | The load balancer, inside the account | Cloudflare's edge. Cloudflare sees the plain requests and responses |
| DNS | Any DNS provider | The zone must be on Cloudflare |
| Health-based routing | The load balancer's own health check | The ECS container health check; `cloudflared` starts only after the service is healthy |
| Outside dependency | None | Cloudflare. If Cloudflare or the tunnel is down, the service is unreachable |
| Value of more than one target | None here: the service is one task and stops before it starts | Same |

The tunnel is the better fit here. A load balancer's main benefits are spreading load over several
targets and deploying without an outage, and this service can use neither because it must run as one
task. The tunnel costs roughly 24 to 30 USD a month less and leaves the task with no inbound rule at
all. The price is the dependency on Cloudflare and the fact that Cloudflare terminates TLS. If either
is unacceptable, set `enable_cloudflare_tunnel = false` and put a load balancer in front from the
calling configuration; the module does not implement option (a).

Setting up the tunnel is done in Cloudflare, outside this module: create a remotely-managed tunnel,
add a public hostname whose service is `http://localhost:8000` (the value of `container_port`), and
copy the tunnel token into the `<name>/cloudflare-tunnel-token` secret. `cloudflared` needs outbound
port 7844 (TCP and UDP) and, for optional features, 443; the task's security group allows all outbound.

### Proxy settings for the service

The module sets `VW_BEHIND_PROXY=1` and `VW_TRUSTED_PROXY_HOPS=1` when the tunnel is on (the caller's
`environment` map can override both). The reason for 1: Cloudflare's edge appends the address of the
client that connected to it to `X-Forwarded-For`, and anything the client sent in that header stays to
the left of it. The service takes the entry that many places from the right, so with 1 it reads the
address Cloudflare saw. `cloudflared` is expected not to add an entry of its own; confirm this once
after the first deployment by calling the service from a known address and checking which address the
rate limiter records. Nobody can reach the service except through the tunnel, so the header cannot be
forged by going around Cloudflare. With an Application Load Balancer directly in front the values
would be the same (`1` and `1`); with Cloudflare in front of a load balancer they would be `1` and `2`.

## Networking cost: a public IP, not a NAT gateway

The task needs outbound internet access (the blockchain RPC node, model APIs, KMS, Secrets Manager,
ECR, CloudWatch Logs, Cloudflare). Two ways to give it that were compared:

- A NAT gateway with the task in a private subnet: 0.045 USD per hour (32.85 USD for 730 hours) plus
  0.045 USD per GB processed, plus the gateway's own public IPv4 address.
- The task in a public subnet with its own public IPv4 address (0.005 USD per hour, 3.65 USD a month)
  and a security group with no inbound rule.

The module uses the second. With no inbound rule the public address accepts no connection from
outside, which is the same exposure as behind a NAT for about 33 USD a month less. What a NAT would
add is a fixed outbound address (useful only if an upstream restricts by IP address). The database is in
subnets whose route table has no route out of the VPC. If you pass in private subnets that already have
a NAT, set `assign_public_ip = false`.

## Variables

| Name | Type | Default | Description |
|---|---|---|---|
| `name` | string | required | Prefix for every resource name. 2 to 24 characters, lower-case letters, digits, hyphens. |
| `tags` | map(string) | `{}` | Tags for every resource that takes tags. |
| `image` | string | required | Full image URI of the service with a tag or digest. |
| `create_ecr_repository` | bool | `true` | Create the ECR repository `<name>`. |
| `ecr_repository_arn` | string | `null` | Existing private ECR repository, read only when `create_ecr_repository` is false. Null for a public image. |
| `task_cpu` | number | `256` | Fargate CPU units for the task (256 is 0.25 vCPU). |
| `task_memory` | number | `512` | Fargate memory for the task in MiB. |
| `cpu_architecture` | string | `"ARM64"` | `ARM64` or `X86_64`. Must match the platform of the image. |
| `container_port` | number | `8000` | Port the service listens on; passed as `PORT`. |
| `desired_count` | number | `1` | 0 or 1, never more (see "Why exactly one task"). |
| `environment` | map(string) | `{}` | Plain environment variables for the service. Stored in clear text in the task definition and in state. |
| `secrets` | map(string) | `{}` | Secret name to environment variable name. One empty secret `<name>/<secret name>` is created per entry. |
| `secret_recovery_window_days` | number | `7` | Days a deleted secret can still be restored (7 to 30, or 0). |
| `kms_signing_key_arns` | list(string) | required | Full key ARNs the task role may sign with. Aliases and wildcards are rejected. |
| `log_retention_days` | number | `30` | Log retention in days. |
| `enable_cloudflare_tunnel` | bool | `true` | Run the `cloudflared` sidecar. With false there is no ingress. |
| `cloudflared_image` | string | `"cloudflare/cloudflared:2026.12.0"` | Sidecar image, pinned. |
| `create_vpc` | bool | `true` | Create the small VPC. With false, the next three are required. |
| `vpc_cidr` | string | `"10.0.0.0/16"` | CIDR of the created VPC. |
| `vpc_id` | string | `null` | Existing VPC. |
| `task_subnet_ids` | list(string) | `[]` | Existing subnets for the task, with a route to the internet. |
| `db_subnet_ids` | list(string) | `[]` | Existing subnets for the database, in at least two availability zones. |
| `assign_public_ip` | bool | `true` | Public IPv4 address on the task for outbound traffic. |
| `db_instance_class` | string | `"db.t4g.micro"` | RDS instance class. |
| `db_engine_version` | string | `"17"` | PostgreSQL version. |
| `db_allocated_storage` | number | `20` | Storage in GiB (gp3). |
| `db_name` | string | `"vw"` | Database name. |
| `db_username` | string | `"vw"` | Master user name. |
| `db_backup_retention_days` | number | `7` | Days of automated backups (1 to 35). |
| `db_multi_az` | bool | `false` | Standby in a second zone. Doubles instance and storage price. |
| `db_deletion_protection` | bool | `true` | Refuse to delete the database. |
| `db_kms_key_arn` | string | `null` | Customer-managed key for storage. Null uses the AWS-managed RDS key. |

Outputs: `ecr_repository_url`, `ecs_cluster_name`, `ecs_service_name`, `secret_arns`,
`database_url_secret_arn`, `db_address`, `task_role_arn`, `execution_role_arn`, `log_group_name`,
`vpc_id`, `task_security_group_id`, `db_security_group_id`.

Example call (the caller configures the provider and the state backend):

```hcl
module "service" {
  source = "./deploy/aws"

  name                 = "<NAME>"
  image                = "<ACCOUNT_ID>.dkr.ecr.<REGION>.amazonaws.com/<NAME>:<TAG>"
  kms_signing_key_arns = [
    "arn:aws:kms:<REGION>:<ACCOUNT_ID>:key/<CALLER_KEY_ID>",
    "arn:aws:kms:<REGION>:<ACCOUNT_ID>:key/<RELAYER_KEY_ID>",
  ]

  environment = {
    VW_MODE = "market"
    # Role keys are named, not held: the task role may sign with them, the service never sees them.
    VW_MARKET_CUSTODIAL_KMS_KEY = "arn:aws:kms:<REGION>:<ACCOUNT_ID>:key/<CALLER_KEY_ID>"
    VW_MARKET_RELAYER_KMS_KEY   = "arn:aws:kms:<REGION>:<ACCOUNT_ID>:key/<RELAYER_KEY_ID>"
  }

  secrets = {
    "market-token-key"   = "VW_MARKET_TOKEN_KEY"
    "benchmark-data-key" = "VW_BENCHMARK_DATA_KEY"
    "mpp-secret-key"     = "MPP_SECRET_KEY"
    "live-api-key"       = "VW_LIVE_API_KEY"
  }
}
```

## Secrets and what ends up in the Terraform state

In the state, in clear text:

- The database master password (in `random_password.db`, in `aws_db_instance.this` and inside the
  database URL of `aws_secretsmanager_secret_version.database_url`). It is generated by Terraform, so
  it is never a variable and never typed by anyone, but it is in the state. Keep the state in an
  encrypted backend that only the deploy role can read.
- Everything in `var.environment`.

Not in the state:

- The values of the secrets in `var.secrets` and the tunnel token. Terraform creates those secrets
  empty and never reads them.
- Any signing key. The keys never leave KMS.

ECS reads the secrets when a task starts. A changed value reaches the service only through a new
deployment. A task cannot start while a secret it references has no value.

To change the database password: `terraform apply -replace='module.<MODULE>.random_password.db'`,
then force a new deployment. The service fails its health check between the two steps.

## Apply order

1. Create the KMS signing keys (asymmetric, `ECC_SECG_P256K1`, usage `SIGN_VERIFY`) and their key
   policies outside this module. Note the key ARNs. A key policy must either delegate to IAM in the
   account or name the task role (`<name>-task`); in the second case the role has to exist first, so
   finish step 3 and then add it.
2. Create the repository and push the image:
   `terraform apply -target='module.<MODULE>.aws_ecr_repository.this'`, then build and push (next
   section).
3. Apply the rest with `desired_count = 0`, so that no task tries to start before the secrets have
   values: `terraform apply -var desired_count=0` (or set it in the calling configuration).
4. Put the secret values in, once per secret, outside Terraform. `terraform output secret_arns` lists
   them. Read the value from a file or a prompt, not from the command line, so that it does not land in
   the shell history:

   ```sh
   aws secretsmanager put-secret-value \
     --region <REGION> \
     --secret-id <NAME>/<SECRET_NAME> \
     --secret-string file://<PATH_TO_FILE_WITH_THE_VALUE>
   ```

   Do the same for `<NAME>/cloudflare-tunnel-token`.
5. Set `desired_count = 1` and apply. Wait for the service to become healthy:

   ```sh
   aws ecs wait services-stable --region <REGION> --cluster <NAME> --services <NAME>
   ```

6. Whenever a secret value changes later, force a new deployment (a short outage, see above):

   ```sh
   aws ecs update-service --region <REGION> --cluster <NAME> --service <NAME> --force-new-deployment
   ```

To release a new build: push the image under a new tag, change `image`, apply. The new task definition
starts a deployment by itself.

To destroy: apply with `db_deletion_protection = false` first. A final snapshot `<name>-db-final` is
kept.

## Build and push the image

Run from the repository root. The platform must match `cpu_architecture` (`linux/arm64` for the
default `ARM64`, `linux/amd64` for `X86_64`). The repository refuses to overwrite a tag, so use a new
tag for every build, for example the commit hash.

```sh
aws ecr get-login-password --region <REGION> \
  | docker login --username AWS --password-stdin <ACCOUNT_ID>.dkr.ecr.<REGION>.amazonaws.com

docker build --platform linux/arm64 -f service/Dockerfile \
  -t <ACCOUNT_ID>.dkr.ecr.<REGION>.amazonaws.com/<NAME>:<TAG> .

docker push <ACCOUNT_ID>.dkr.ecr.<REGION>.amazonaws.com/<NAME>:<TAG>
```

## Estimated monthly cost

Every figure below is an estimate. Each one is computed from a published list price that was read from
the cited page on 2026-12-15, for US East (N. Virginia), `us-east-1`, unless the line says otherwise.
Prices vary by region and change over time. A month is taken as 730 hours. Taxes, free-tier
allowances and discounts are not applied.

| Line | Published price | Arithmetic | Estimate (USD per month) | Source |
|---|---|---|---|---|
| Fargate task, 0.25 vCPU, Linux/ARM | 0.0000089944 per vCPU-second | 0.25 x 0.0000089944 x 3600 x 730 | 5.91 | https://aws.amazon.com/fargate/pricing/ (rate taken from the page's worked examples) |
| Fargate task, 0.5 GB, Linux/ARM | 0.0000009889 per GB-second | 0.5 x 0.0000009889 x 3600 x 730 | 1.30 | same page |
| Public IPv4 address of the task | 0.005 per hour | 0.005 x 730 | 3.65 | https://aws.amazon.com/vpc/pricing/ |
| RDS `db.t4g.micro`, PostgreSQL, Single-AZ | 0.016 per hour | 0.016 x 730 | 11.68 | https://aws.amazon.com/rds/postgresql/pricing/ (read from the price data the page loads) |
| RDS storage, gp3, Single-AZ, 20 GB | 0.115 per GB-month | 20 x 0.115 | 2.30 | same page |
| RDS backup storage | 0.095 per GB-month beyond a free allowance; the size of the allowance was not looked up | depends on database size | not looked up | same page |
| Secrets Manager, 6 secrets (database URL, tunnel token, the four of the example) | 0.40 per secret per month; 0.05 per 10,000 API calls | 6 x 0.40; API calls are a few per deployment | 2.40 | https://aws.amazon.com/secrets-manager/pricing/ (rates taken from the page's worked examples; region not stated there) |
| CloudWatch Logs, assuming 1 GB of logs a month | 0.50 per GB ingested; 0.03 per GB-month stored | 1 x 0.50 + 1 x 0.03 | 0.53 | https://aws.amazon.com/cloudwatch/pricing/ (rates taken from the page's worked examples, which the page says are based on US East (N. Virginia)) |
| ECR storage, assuming 0.5 GB of images | 0.10 per GB-month | 0.5 x 0.10 | 0.05 | https://aws.amazon.com/ecr/pricing/ (rate taken from the page's worked example; region not stated there) |
| Cloudflare Tunnel | Stated as free ("at no cost") | none | 0.00 | https://blog.cloudflare.com/tunnel-for-everyone (dated 2021-04-15; no current Cloudflare price page was found that states it) |
| Cloudflare plan for the DNS zone | not looked up | | not looked up | |
| Data transfer out to the internet | Per-GB rate not looked up; the page states the first 100 GB a month are free | depends on traffic | not looked up | https://aws.amazon.com/ec2/pricing/on-demand/ |
| ECS cluster, security groups, IAM roles, VPC, subnets, internet gateway | No charge is listed for these on the pages above; not confirmed line by line | | not looked up | |
| **Total of the lines with a number** | | | **27.82** | |

With `cpu_architecture = "X86_64"` the two Fargate lines become 7.39 and 1.62 (0.000011244 per
vCPU-second and 0.000001235 per GB-second, same page), which adds 1.80 USD a month.

Outside this module but part of running the service: each KMS key costs 1.00 USD a month, and the
only signing rate the page shows is 0.15 USD per 10,000 requests for an ECC 256 key in a worked
example (https://aws.amazon.com/kms/pricing/, read 2026-12-15; the page does not state a region for
the key price, and the rate for `ECC_SECG_P256K1` signing specifically was not confirmed).

### Cost difference between the ingress options

Estimates from list prices read on 2026-12-15.

| Line | Published price | Arithmetic | Estimate (USD per month) | Source |
|---|---|---|---|---|
| Application Load Balancer, fixed | 0.0225 per hour | 0.0225 x 730 | 16.43 | https://aws.amazon.com/elasticloadbalancing/pricing/ (rate from the page's worked examples, which use US East (N. Virginia)) |
| Load balancer capacity units | 0.008 per LCU-hour | between 0 and 0.008 x 730 for an average of up to one LCU | 0.00 to 5.84 | same page |
| Public IPv4 addresses of the load balancer, one per subnet, two subnets at least | 0.005 per hour each | 2 x 0.005 x 730 | 7.30 | https://aws.amazon.com/vpc/pricing/ |
| ACM public certificate | not looked up | | not looked up | |
| **Option (a) adds** | | | **about 23.73 to 29.57** | |
| Cloudflare Tunnel sidecar, option (b): one more secret (already counted above) | 0.40 per secret per month | 1 x 0.40 | 0.40 | https://aws.amazon.com/secrets-manager/pricing/ |
| **Difference, (a) minus (b)** | | | **about 23 to 29** | |

The sidecar runs inside the same 0.25 vCPU and 512 MB task, so it adds no Fargate charge at the
default size. The task keeps its public IPv4 address under both options, because it needs outbound
access either way.

### Cost difference between the networking options

| Line | Published price | Arithmetic | Estimate (USD per month) | Source |
|---|---|---|---|---|
| NAT gateway, fixed | 0.045 per hour | 0.045 x 730 | 32.85 | https://aws.amazon.com/vpc/pricing/ (the page shows this rate in an example for US East (Ohio); it shows no N. Virginia rate, so the N. Virginia rate was not looked up) |
| NAT gateway, data | 0.045 per GB processed | depends on traffic | not estimated | same page, same caveat |
| Public IPv4 address, needed once under either option (on the NAT gateway or on the task) | 0.005 per hour | 0.005 x 730 | 3.65 | https://aws.amazon.com/vpc/pricing/ |
| **Difference, NAT gateway minus public IP on the task** | | | **about 32.85 plus data** | |

## IAM policy for a deploy role

This is a policy for a separate role, used by a person or by CI, that can apply this module and push
images. Replace `<ACCOUNT_ID>`, `<REGION>`, `<NAME>` and the key ARNs. It was written from the list of
API calls the resources in this module make and has not been tested against an account; the first
apply will show whether an action is missing. It does not cover the Terraform state backend, which is
the caller's choice.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "NeverSign",
      "Effect": "Deny",
      "Action": "kms:Sign",
      "Resource": "*"
    },
    {
      "Sid": "NeverAdministerTheSigningKeys",
      "Effect": "Deny",
      "Action": [
        "kms:CreateGrant",
        "kms:PutKeyPolicy",
        "kms:ScheduleKeyDeletion",
        "kms:DisableKey",
        "kms:UpdateKeyDescription",
        "kms:TagResource",
        "kms:UntagResource"
      ],
      "Resource": [
        "arn:aws:kms:<REGION>:<ACCOUNT_ID>:key/<SIGNING_KEY_ID_1>",
        "arn:aws:kms:<REGION>:<ACCOUNT_ID>:key/<SIGNING_KEY_ID_2>"
      ]
    },
    {
      "Sid": "Identity",
      "Effect": "Allow",
      "Action": "sts:GetCallerIdentity",
      "Resource": "*"
    },
    {
      "Sid": "EcrLogin",
      "Effect": "Allow",
      "Action": "ecr:GetAuthorizationToken",
      "Resource": "*"
    },
    {
      "Sid": "EcrRepositoryAndPush",
      "Effect": "Allow",
      "Action": [
        "ecr:CreateRepository",
        "ecr:DeleteRepository",
        "ecr:DescribeRepositories",
        "ecr:ListTagsForResource",
        "ecr:TagResource",
        "ecr:UntagResource",
        "ecr:PutImageScanningConfiguration",
        "ecr:PutImageTagMutability",
        "ecr:PutLifecyclePolicy",
        "ecr:GetLifecyclePolicy",
        "ecr:DeleteLifecyclePolicy",
        "ecr:GetRepositoryPolicy",
        "ecr:DescribeImages",
        "ecr:BatchCheckLayerAvailability",
        "ecr:BatchGetImage",
        "ecr:GetDownloadUrlForLayer",
        "ecr:InitiateLayerUpload",
        "ecr:UploadLayerPart",
        "ecr:CompleteLayerUpload",
        "ecr:PutImage"
      ],
      "Resource": "arn:aws:ecr:<REGION>:<ACCOUNT_ID>:repository/<NAME>"
    },
    {
      "Sid": "EcsClusterAndService",
      "Effect": "Allow",
      "Action": [
        "ecs:CreateCluster",
        "ecs:DeleteCluster",
        "ecs:DescribeClusters",
        "ecs:UpdateCluster",
        "ecs:UpdateClusterSettings",
        "ecs:CreateService",
        "ecs:UpdateService",
        "ecs:DeleteService",
        "ecs:DescribeServices",
        "ecs:ListTasks",
        "ecs:DescribeTasks",
        "ecs:TagResource",
        "ecs:UntagResource",
        "ecs:ListTagsForResource"
      ],
      "Resource": [
        "arn:aws:ecs:<REGION>:<ACCOUNT_ID>:cluster/<NAME>",
        "arn:aws:ecs:<REGION>:<ACCOUNT_ID>:service/<NAME>/<NAME>",
        "arn:aws:ecs:<REGION>:<ACCOUNT_ID>:task/<NAME>/*",
        "arn:aws:ecs:<REGION>:<ACCOUNT_ID>:container-instance/<NAME>/*",
        "arn:aws:ecs:<REGION>:<ACCOUNT_ID>:task-definition/<NAME>:*"
      ]
    },
    {
      "Sid": "EcsTaskDefinitions",
      "Effect": "Allow",
      "Action": [
        "ecs:RegisterTaskDefinition",
        "ecs:DeregisterTaskDefinition",
        "ecs:DescribeTaskDefinition",
        "ecs:ListTaskDefinitions"
      ],
      "Resource": "*"
    },
    {
      "Sid": "TheTwoRoles",
      "Effect": "Allow",
      "Action": [
        "iam:CreateRole",
        "iam:DeleteRole",
        "iam:GetRole",
        "iam:TagRole",
        "iam:UntagRole",
        "iam:UpdateAssumeRolePolicy",
        "iam:PutRolePolicy",
        "iam:GetRolePolicy",
        "iam:DeleteRolePolicy",
        "iam:ListRolePolicies",
        "iam:ListAttachedRolePolicies",
        "iam:ListInstanceProfilesForRole"
      ],
      "Resource": [
        "arn:aws:iam::<ACCOUNT_ID>:role/<NAME>-task",
        "arn:aws:iam::<ACCOUNT_ID>:role/<NAME>-execution"
      ]
    },
    {
      "Sid": "PassTheTwoRolesToEcsTasksOnly",
      "Effect": "Allow",
      "Action": "iam:PassRole",
      "Resource": [
        "arn:aws:iam::<ACCOUNT_ID>:role/<NAME>-task",
        "arn:aws:iam::<ACCOUNT_ID>:role/<NAME>-execution"
      ],
      "Condition": {
        "StringEquals": { "iam:PassedToService": "ecs-tasks.amazonaws.com" }
      }
    },
    {
      "Sid": "ServiceLinkedRoles",
      "Effect": "Allow",
      "Action": "iam:CreateServiceLinkedRole",
      "Resource": "arn:aws:iam::<ACCOUNT_ID>:role/aws-service-role/*",
      "Condition": {
        "StringEquals": {
          "iam:AWSServiceName": ["ecs.amazonaws.com", "rds.amazonaws.com"]
        }
      }
    },
    {
      "Sid": "Database",
      "Effect": "Allow",
      "Action": [
        "rds:CreateDBInstance",
        "rds:ModifyDBInstance",
        "rds:DeleteDBInstance",
        "rds:CreateDBSnapshot",
        "rds:CreateDBSubnetGroup",
        "rds:ModifyDBSubnetGroup",
        "rds:DeleteDBSubnetGroup",
        "rds:AddTagsToResource",
        "rds:RemoveTagsFromResource",
        "rds:ListTagsForResource"
      ],
      "Resource": [
        "arn:aws:rds:<REGION>:<ACCOUNT_ID>:db:<NAME>-db",
        "arn:aws:rds:<REGION>:<ACCOUNT_ID>:subgrp:<NAME>-db",
        "arn:aws:rds:<REGION>:<ACCOUNT_ID>:snapshot:<NAME>-db-final",
        "arn:aws:rds:<REGION>:<ACCOUNT_ID>:og:*",
        "arn:aws:rds:<REGION>:<ACCOUNT_ID>:pg:*"
      ]
    },
    {
      "Sid": "DatabaseRead",
      "Effect": "Allow",
      "Action": [
        "rds:DescribeDBInstances",
        "rds:DescribeDBSubnetGroups",
        "rds:DescribeDBSnapshots",
        "rds:DescribeDBEngineVersions",
        "rds:DescribeOrderableDBInstanceOptions"
      ],
      "Resource": "*"
    },
    {
      "Sid": "SecretContainers",
      "Effect": "Allow",
      "Action": [
        "secretsmanager:CreateSecret",
        "secretsmanager:DeleteSecret",
        "secretsmanager:RestoreSecret",
        "secretsmanager:DescribeSecret",
        "secretsmanager:GetResourcePolicy",
        "secretsmanager:UpdateSecret",
        "secretsmanager:PutSecretValue",
        "secretsmanager:TagResource",
        "secretsmanager:UntagResource"
      ],
      "Resource": "arn:aws:secretsmanager:<REGION>:<ACCOUNT_ID>:secret:<NAME>/*"
    },
    {
      "Sid": "ReadBackOnlyTheSecretTerraformWrites",
      "Effect": "Allow",
      "Action": "secretsmanager:GetSecretValue",
      "Resource": "arn:aws:secretsmanager:<REGION>:<ACCOUNT_ID>:secret:<NAME>/database-url-*"
    },
    {
      "Sid": "LogGroup",
      "Effect": "Allow",
      "Action": [
        "logs:CreateLogGroup",
        "logs:DeleteLogGroup",
        "logs:PutRetentionPolicy",
        "logs:DeleteRetentionPolicy",
        "logs:TagResource",
        "logs:UntagResource",
        "logs:ListTagsForResource"
      ],
      "Resource": "arn:aws:logs:<REGION>:<ACCOUNT_ID>:log-group:/ecs/<NAME>*"
    },
    {
      "Sid": "LogGroupRead",
      "Effect": "Allow",
      "Action": "logs:DescribeLogGroups",
      "Resource": "*"
    },
    {
      "Sid": "NetworkRead",
      "Effect": "Allow",
      "Action": "ec2:Describe*",
      "Resource": "*"
    },
    {
      "Sid": "NetworkWrite",
      "Effect": "Allow",
      "Action": [
        "ec2:CreateVpc",
        "ec2:DeleteVpc",
        "ec2:ModifyVpcAttribute",
        "ec2:CreateSubnet",
        "ec2:DeleteSubnet",
        "ec2:ModifySubnetAttribute",
        "ec2:CreateInternetGateway",
        "ec2:DeleteInternetGateway",
        "ec2:AttachInternetGateway",
        "ec2:DetachInternetGateway",
        "ec2:CreateRouteTable",
        "ec2:DeleteRouteTable",
        "ec2:CreateRoute",
        "ec2:DeleteRoute",
        "ec2:AssociateRouteTable",
        "ec2:DisassociateRouteTable",
        "ec2:CreateSecurityGroup",
        "ec2:DeleteSecurityGroup",
        "ec2:AuthorizeSecurityGroupIngress",
        "ec2:AuthorizeSecurityGroupEgress",
        "ec2:RevokeSecurityGroupIngress",
        "ec2:RevokeSecurityGroupEgress",
        "ec2:ModifySecurityGroupRules",
        "ec2:CreateTags",
        "ec2:DeleteTags"
      ],
      "Resource": "*",
      "Condition": {
        "StringEquals": { "aws:RequestedRegion": "<REGION>" }
      }
    }
  ]
}
```

What this policy does and does not achieve:

- The deploy role cannot call `kms:Sign` itself, whatever a key policy or a grant says, because an
  explicit deny wins. It also cannot give itself a grant on the signing keys or change their policies.
- The deploy role can still decide which image runs under the task role, and the task role can sign.
  Anyone who can deploy can therefore cause a signature indirectly, by deploying code that asks for
  one. No IAM policy for a deploy role can remove that. Limit it with review of what is deployed, with
  an ECR repository that only CI can push to, and with CloudTrail alerts on `kms:Sign` volume.
- The deploy role can read the Terraform state, which holds the database password.
- The deploy role can write secret values (`PutSecretValue`) but can read back only the database URL.
  If the operator who sets secret values is a different person, move `PutSecretValue` to that
  person's role.
- The network statement is not limited to this module's resources. In an account shared with other
  workloads, pass in an existing VPC (`create_vpc = false`) and remove everything from that statement
  except the six security group actions and the two tag actions.

Every variable the service reads, and which of them a mainnet launch must set, is in `../README.md`. The
KMS keys are created outside this module with key spec `ECC_SECG_P256K1` and usage `SIGN_VERIFY`, one per
role (custodial caller, relayer); the service refuses to start when two roles resolve to the same key.

## Not done by this module

- KMS key creation, key policies, key rotation and key deletion. The module only receives key ARNs.
- DNS records, the Cloudflare zone, the tunnel and its public hostname. The module only stores the
  tunnel token and runs `cloudflared`.
- Contract owner actions. The owner key of the contracts is never configured in the service and has no
  place in this module, in its secrets or in its roles.
- The Terraform state backend and its encryption and access control.
- Admin commands (`python -m vw_service.admin ...`, for example to create an API key). ECS Exec is off,
  because it would need Systems Manager permissions on the task role and the task role is limited to
  the two KMS actions. Decide separately how admin commands are run.
- Alarms, dashboards and log-based alerts.
- A web application firewall and edge rate limits. With the tunnel these would be configured in
  Cloudflare.
- Database users other than the master user, read replicas, and restore drills.
