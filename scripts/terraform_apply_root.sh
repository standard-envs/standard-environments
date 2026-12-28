#!/usr/bin/env bash
# Deploy's apply of one Terraform root: plan the whole root, check the saved plan, apply it
# when non-empty, then fail if a fresh plan still shows changes; --check runs only that plan.
set -uo pipefail
check=false
if [ "${1:-}" = "--check" ]; then
  check=true
  shift
fi
root="${1:?usage: terraform_apply_root.sh [--check] <root>}"
# init and both plans only read, so a network blip retries (STA-198); apply never does, since
# a drop mid-apply can leave a partial apply a second run would hide.
retry="$(dirname "$0")/retry_network.sh"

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

# A replacement changes the generated template name even when the startup files match.
record_gateway_template() {
  [[ "$root" == infra/sandboxes && "$check" == false && -n "${GITHUB_ENV:-}" ]] || return 0
  local template digest
  template="$("$retry" terraform -chdir="$root" output -json | jq -r '.gateway_instance_template.value // empty')" || return 1
  [[ -n "$template" ]] || return 0
  digest="$(printf '%s' "$template" | sha256sum)" || return 1
  echo "GATEWAY_TEMPLATE_HASH=${digest%% *}" >> "$GITHUB_ENV"
}

# Every root keeps its state in <project_id>-tfstate, the project its *.auto.tfvars names.
project="$(awk -F'"' '/^project_id *=/ {print $2}' "$root"/*.auto.tfvars)"
[ -n "$project" ] || fail "Terraform not applied" "no project_id in its *.auto.tfvars"
export TF_DATA_DIR="${RUNNER_TEMP:?}/terraform/${root//\//-}"
mkdir -p "$TF_DATA_DIR"
plan="$TF_DATA_DIR/deploy.tfplan"

mint "Terraform not applied"
"$retry" --stream terraform -chdir="$root" init -input=false -no-color -backend-config="bucket=${project}-tfstate" \
  || fail "Terraform not applied" "init failed"
if [ "$check" = false ]; then
  # Review note (STA-198), finding shown invalid: a plan locks state too, but a lock a
  # dropped try leaves held is held with or without the retry.
  "$retry" --stream terraform -chdir="$root" plan -input=false -no-color -detailed-exitcode -out="$plan"
  planned=$?
  case $planned in
    0 | 2) ;;
    *) fail "Terraform not applied" "plan failed" ;;
  esac
  # The saved plan's JSON holds secret values in clear, so it goes only to the check.
  terraform -chdir="$root" show -json "$plan" \
    | uv run --no-project python "$(dirname "$0")/terraform_roots.py" check-plan \
    || fail "Terraform not applied" "its saved plan was refused or could not be read"
  if [ "$planned" -eq 0 ]; then
    echo "$root: no changes"
    record_gateway_template
    exit $?
  fi
  mint "Terraform not applied"
  terraform -chdir="$root" apply -input=false -no-color "$plan" || fail "Terraform not applied" "apply failed"
fi
mint "Terraform drift"
"$retry" --stream terraform -chdir="$root" plan -input=false -no-color -detailed-exitcode
case $? in
  0) echo "$root: a fresh plan after the apply shows no changes"; record_gateway_template ;;
  2) fail "Terraform drift" "a fresh plan after the apply still shows changes" ;;
  *) fail "Terraform drift" "the plan after the apply failed, so the root is unverified" ;;
esac
