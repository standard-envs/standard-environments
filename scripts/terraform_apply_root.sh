#!/usr/bin/env bash
# Deploy's apply of one Terraform root: plan the whole root, apply a non-empty plan, then
# fail if a fresh plan still shows changes; --check runs only that fresh plan.
set -uo pipefail
check=false
if [ "${1:-}" = "--check" ]; then
  check=true
  shift
fi
root="${1:?usage: terraform_apply_root.sh [--check] <root>}"

# Prints an error annotation naming the root and exits 1.
fail() {
  echo "::error title=$1::$root: $2"
  exit 1
}

# Beast's own gcloud login, minted before each Terraform stage: a token lasts an hour.
mint() {
  GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)" || fail "$1" "no gcloud access token"
  echo "::add-mask::$GOOGLE_OAUTH_ACCESS_TOKEN"
  export GOOGLE_OAUTH_ACCESS_TOKEN
}

# Every root keeps its state in <project_id>-tfstate, the project its *.auto.tfvars names.
project="$(awk -F'"' '/^project_id *=/ {print $2}' "$root"/*.auto.tfvars)"
[ -n "$project" ] || fail "Terraform not applied" "no project_id in its *.auto.tfvars"
export TF_DATA_DIR="${RUNNER_TEMP:?}/terraform/${root//\//-}"
mkdir -p "$TF_DATA_DIR"
plan="$TF_DATA_DIR/deploy.tfplan"

mint "Terraform not applied"
terraform -chdir="$root" init -input=false -no-color -backend-config="bucket=${project}-tfstate" \
  || fail "Terraform not applied" "init failed"
if [ "$check" = false ]; then
  terraform -chdir="$root" plan -input=false -no-color -detailed-exitcode -out="$plan"
  case $? in
    0) echo "$root: no changes"; exit 0 ;;
    2) ;;
    *) fail "Terraform not applied" "plan failed" ;;
  esac
  mint "Terraform not applied"
  terraform -chdir="$root" apply -input=false -no-color "$plan" || fail "Terraform not applied" "apply failed"
fi
mint "Terraform drift"
terraform -chdir="$root" plan -input=false -no-color -detailed-exitcode
case $? in
  0) echo "$root: a fresh plan after the apply shows no changes" ;;
  2) fail "Terraform drift" "a fresh plan after the apply still shows changes" ;;
  *) fail "Terraform drift" "the plan after the apply failed, so the root is unverified" ;;
esac
