#!/usr/bin/env bash
# Read-only preflight for AWS deployments and drills.
#
#   ./scripts/aws-preflight.sh
#   ./scripts/aws-preflight.sh --strict   # warnings also fail
#
# The script never creates, changes, or deletes AWS resources. It verifies the
# caller identity, that credentials are not root/long-lived where avoidable,
# the Terraform state, and the read-only permissions the deploy/drill path
# needs. Use the scoped deployer policy in deploy/ha-lab/deployer-policy.json.

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TF_DIR="$ROOT/deploy/ha-lab"
STRICT=0
[ "${1:-}" = "--strict" ] && STRICT=1

failures=0
warnings=0

fail() {
  failures=$((failures + 1))
  echo "FAIL  $*" >&2
}

warn() {
  warnings=$((warnings + 1))
  echo "WARN  $*" >&2
}

ok() {
  echo "OK    $*"
}

command -v aws >/dev/null 2>&1 || {
  echo "FAIL  aws CLI is not installed" >&2
  exit 1
}
command -v terraform >/dev/null 2>&1 || {
  echo "FAIL  terraform is not installed" >&2
  exit 1
}

REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-$(aws configure get region 2>/dev/null || true)}}"
if [ -z "$REGION" ]; then
  warn "AWS region is not set; checks use the CLI default. Export AWS_REGION."
  REGION="$(terraform -chdir="$TF_DIR" output -raw aws_region 2>/dev/null || echo ap-south-1)"
fi
ok "region: $REGION"

echo
echo "==> caller identity"
if ! identity="$(aws sts get-caller-identity --output json 2>&1)"; then
  fail "aws sts get-caller-identity failed:"
  printf '%s\n' "$identity" | sed 's/^/      /' >&2
  echo
  echo "AWS credentials are invalid or expired. Replace them before deploying or"
  echo "running drills. Do not paste access keys into the repository or chat."
  exit 1
fi
caller_arn="$(printf '%s' "$identity" | python3 -c 'import json,sys; print(json.load(sys.stdin)["Arn"])')"
account="$(printf '%s' "$identity" | python3 -c 'import json,sys; print(json.load(sys.stdin)["Account"])')"
ok "caller: $caller_arn"
ok "account: $account"

case "$caller_arn" in
  *:root)
    fail "the caller is the account root user; use an assumed deployer role instead"
    ;;
  *:user/*)
    warn "the caller is a long-lived IAM user; prefer an assumed role with short-lived credentials"
    ;;
  *:assumed-role/*)
    ok "the caller is using an assumed role"
    ;;
esac

if [ -n "${AWS_ACCESS_KEY_ID:-}" ] && [ -z "${AWS_SESSION_TOKEN:-}" ]; then
  warn "AWS_ACCESS_KEY_ID is set without a session token; this looks like a long-lived key"
fi
if [ -n "${AWS_PROFILE:-}" ]; then
  ok "AWS profile: $AWS_PROFILE"
fi

echo
echo "==> Terraform state"
if [ -d "$TF_DIR/.terraform" ]; then
  if terraform -chdir="$TF_DIR" validate >/tmp/scheduler-tf-validate.log 2>&1; then
    ok "terraform validate"
  else
    warn "terraform validate failed; see /tmp/scheduler-tf-validate.log"
  fi
else
  warn "deploy/ha-lab/.terraform is missing; run terraform init before apply"
fi

outputs="$(terraform -chdir="$TF_DIR" output -json 2>/dev/null || true)"
backup_bucket=""
if [ -n "$outputs" ]; then
  backup_bucket="$(printf '%s' "$outputs" | python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
    value = (data.get("backup_bucket") or {}).get("value") or ""
    print(value)
except Exception:
    print("")
' 2>/dev/null || true)"
fi
if [ -n "$backup_bucket" ]; then
  ok "lab is deployed; backup bucket: $backup_bucket"
else
  warn "no backup_bucket output; the lab may be destroyed (or never deployed)"
fi

echo
echo "==> read-only permission probes"
probe() {
  local label="$1"
  shift
  if "$@" >/tmp/scheduler-aws-probe.log 2>&1; then
    ok "$label"
  else
    fail "$label"
    sed 's/^/      /' /tmp/scheduler-aws-probe.log >&2
  fi
}

probe "ec2:DescribeInstances" \
  aws ec2 describe-instances --region "$REGION" --max-items 1 --output json
probe "ssm:DescribeInstanceInformation" \
  aws ssm describe-instance-information --region "$REGION" --max-items 1 --output json

if [ -n "$backup_bucket" ]; then
  if aws s3api head-bucket --bucket "$backup_bucket" --region "$REGION" >/tmp/scheduler-aws-probe.log 2>&1; then
    ok "s3:HeadBucket $backup_bucket"
  else
    fail "s3:HeadBucket $backup_bucket (check the deployer policy and bucket name)"
    sed 's/^/      /' /tmp/scheduler-aws-probe.log >&2
  fi
fi

echo
echo "==> repository credential hygiene"
if git -C "$ROOT" ls-files --error-unmatch deploy/ha-lab/.env >/dev/null 2>&1; then
  fail "deploy/ha-lab/.env is tracked by git; remove it from the index"
else
  ok "deploy/ha-lab/.env is not tracked"
fi
if git -C "$ROOT" grep -I -n -E 'AKIA[0-9A-Z]{16}' -- . >/tmp/scheduler-aws-grep.log 2>/dev/null; then
  fail "possible AWS access key found in tracked files:"
  sed 's/^/      /' /tmp/scheduler-aws-grep.log >&2
else
  ok "no AWS access key pattern in tracked files"
fi
if git -C "$ROOT" grep -I -n -E 'aws_secret_access_key[[:space:]]*=' -- . >/tmp/scheduler-aws-grep.log 2>/dev/null; then
  warn "possible secret access key assignment found in tracked files:"
  sed 's/^/      /' /tmp/scheduler-aws-grep.log >&2
else
  ok "no aws_secret_access_key assignment in tracked files"
fi

echo
if [ "$failures" -gt 0 ]; then
  echo "Preflight failed: $failures error(s), $warnings warning(s)." >&2
  exit 1
fi
if [ "$STRICT" = "1" ] && [ "$warnings" -gt 0 ]; then
  echo "Preflight passed with $warnings warning(s); --strict treats warnings as failures." >&2
  exit 1
fi
echo "Preflight passed: 0 errors, $warnings warning(s)."
