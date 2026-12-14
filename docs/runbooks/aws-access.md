# Scoped AWS access for deployment and drills

The HA lab previously relied on whatever credentials were in the operator's
shell. That is how an admin key becomes an implicit production dependency. The
deployment now has an explicit, scoped deployer role; EC2 instances use an
instance profile and never receive static keys.

## Target model

| Principal | Used for | Credentials |
|---|---|---|
| Human operator | Assuming the deployer role | SSO or MFA, no long-lived access key |
| `scheduler-ha-deployer` role | Terraform, SSM commands, drills | Short-lived STS session |
| EC2 instance profile | S3 artifact/backup access, SSM agent | IMDS, rotated by AWS |
| `scheduler-ha-lab-ssm` instance role | `AmazonSSMManagedInstanceCore` + lab buckets | Instance profile only |

The deployer policy is [deployer-policy.json](../../deploy/ha-lab/deployer-policy.json).
It allows broad read-only EC2 discovery, writes scoped to `scheduler-ha-lab-*`
IAM roles, S3 buckets, and SSM parameters, SSM command execution on instances,
and the optional Route53 health-check/record changes. It does not allow IAM user
or access-key management.

## Create the role

Replace `ACCOUNT_ID` and the operator user ARN in the trust policy first:

```bash
cd deploy/ha-lab
cp deployer-trust-policy.json.example /tmp/scheduler-deployer-trust.json
# edit /tmp/scheduler-deployer-trust.json
aws iam create-role \
  --role-name scheduler-ha-deployer \
  --assume-role-policy-document file:///tmp/scheduler-deployer-trust.json
aws iam put-role-policy \
  --role-name scheduler-ha-deployer \
  --policy-name scheduler-ha-deployer \
  --policy-document file://deployer-policy.json
```

The trust policy requires MFA. Configure a profile that assumes the role and
prompts for a token:

```ini
# ~/.aws/config
[profile scheduler-ha]
role_arn = arn:aws:iam::ACCOUNT_ID:role/scheduler-ha-deployer
# A profile with MFA-protected base credentials. With IAM Identity Center,
# prefer a permission set instead of a hand-built assume-role profile.
source_profile = default
mfa_serial = arn:aws:iam::ACCOUNT_ID:mfa/your-device
region = ap-south-1
```

```bash
export AWS_PROFILE=scheduler-ha
aws sts get-caller-identity
# Arn should contain :assumed-role/scheduler-ha-deployer/
```

### Lab deviation: no MFA device

The `scheduler-ha-deployer` role in this sandbox was created **without** the
`aws:MultiFactorAuthPresent` condition because the account has no MFA devices
registered. The role still trusts only the named operator user, and deployment
uses the short-lived STS session from that role rather than the admin key.
Treat this as a lab-only exception: register an MFA device, restore the
condition in the trust policy, and re-run `aws sts get-caller-identity` before
using the pattern anywhere real.

Use that profile for every deploy and drill:

```bash
AWS_PROFILE=scheduler-ha make aws-preflight
AWS_PROFILE=scheduler-ha ./deploy/ha-lab/deploy.sh
AWS_PROFILE=scheduler-ha ./deploy/ha-lab/drills/pitr-restore.sh
```

## Remove the old admin credentials

After the role works:

1. Confirm `aws sts get-caller-identity` shows the assumed role.
2. Delete the old access key in IAM (or disable it for a week first).
3. Remove it from `~/.aws/credentials`, shell profiles, CI secrets, and any
   local `.env` file.
4. Check CloudTrail for use of the old key after the cutover.
5. Keep break-glass root access in the account with MFA, but do not use it for
   routine deployment.

## Preflight

`make aws-preflight` is read-only. It checks:

- `sts:GetCallerIdentity` and whether the caller is root, a long-lived IAM
  user, or an assumed role.
- Region configuration and Terraform state.
- `ec2:DescribeInstances`, `ssm:DescribeInstanceInformation`, and the backup
  bucket with `s3:HeadBucket`.
- That `deploy/ha-lab/.env` is not tracked and that no `AKIA...` key pattern is
  present in tracked files.

Use `--strict` in CI to turn warnings into failures.

## `InvalidClientTokenId`

`An error occurred (InvalidClientTokenId) when calling the GetCallerIdentity
operation` means AWS did not recognize the access key. Common causes:

- The key was deleted or rotated while the shell still had it exported.
- The key belongs to a different account or partition.
- A sandbox/placeholder key is being used.
- The instance or CI job is reading stale credentials from a profile.

Do not retry the deployment or disable TLS to work around it. Rotate or
re-assume the role, run `aws sts get-caller-identity`, then rerun the preflight.
Record the preflight output with the drill log so the credential path used for
the evidence is explicit.

## Scope limits

This policy is for the lab account. It intentionally does not grant
`iam:CreateAccessKey`, `iam:CreateUser`, `organizations:*`, or unrestricted S3
access. For a production account, use a separate deployer role per environment,
tag-based conditions where AWS supports them, and a permission set managed by
IAM Identity Center rather than a shared IAM user.
