#!/usr/bin/env bash
# Deploy's apply of one Terraform root: plan the whole root, apply a non-empty plan, then
# fail if a fresh plan still shows changes. Usage: terraform_apply_root.sh <root>
set -uo pipefail
root="${1:?usage: terraform_apply_root.sh <root>}"

# Prints an error annotation naming the root and exits 1.
fail() {
  echo "::error title=$1::$root: $2"
  exit 1
}

# Every root keeps its state in <project_id>-tfstate, the project its *.auto.tfvars names.
project="$(awk -F'"' '/^project_id *=/ {print $2}' "$root"/*.auto.tfvars)"
[ -n "$project" ] || fail "Terraform not applied" "no project_id in its *.auto.tfvars"
export TF_DATA_DIR="${RUNNER_TEMP:?}/terraform/${root//\//-}"
mkdir -p "$TF_DATA_DIR"
plan="$TF_DATA_DIR/deploy.tfplan"

terraform -chdir="$root" init -input=false -no-color -backend-config="bucket=${project}-tfstate" \
  || fail "Terraform not applied" "init failed"
terraform -chdir="$root" plan -input=false -no-color -detailed-exitcode -out="$plan"
case $? in
  0) echo "$root: no changes"; exit 0 ;;
  2) ;;
  *) fail "Terraform not applied" "plan failed" ;;
esac
terraform -chdir="$root" apply -input=false -no-color "$plan" || fail "Terraform not applied" "apply failed"
terraform -chdir="$root" plan -input=false -no-color -detailed-exitcode
case $? in
  0) echo "$root: applied, and a fresh plan shows no changes" ;;
  2) fail "Terraform drift" "a fresh plan after the apply still shows changes" ;;
  *) fail "Terraform drift" "the plan after the apply failed, so the root is unverified" ;;
esac
