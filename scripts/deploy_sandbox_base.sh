#!/usr/bin/env bash
set -euo pipefail

# Read the task-scoped bake records.
history() {
  infra/main-vm/last-release.sh "sandbox-base-$1" "${2:-}"
}

# Both steps run on Beast as the release user, as with the billing image lock.
lock_selection() {
  local release_state="${GE_RELEASE_STATE:-${HOME}/.local/state/ge}"
  mkdir -p "$release_state"
  exec 9>"$release_state/sandbox-base-selection.lock"
  flock 9
}

# Store a selection or a planned attempt in the isolated bake environment.
deployment() {
  jq -n --arg ref "$public" --arg task "sandbox-base-$1" --argjson payload "$2" \
    '{ref:$ref, environment:"sandbox-base-release", task:$task,
      auto_merge:false, required_contexts:[], payload:$payload}' |
    gh api "repos/$GITHUB_REPOSITORY/deployments" --input - --jq .id
}

# Change the status of one recorded attempt, without retiring other releases.
status() {
  scripts/retry_network.sh gh api "repos/$GITHUB_REPOSITORY/deployments/$1/statuses" \
    -f state="$2" -f description="$3" -F auto_inactive=false \
    -f log_url="$GITHUB_SERVER_URL/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID" >/dev/null
}

# Compare the current pair with selections admitted by other Deploy runs.
fresh() {
  scripts/retry_network.sh git fetch --quiet --no-tags --no-recurse-submodules origin refs/heads/main || return
  python3 scripts/deploy_decide.py sandbox-base-fresh --candidate "$BAKE_RELEASE" \
    --main-ref FETCH_HEAD <<< "$1"
}

# Read the provisioned sandbox settings as the production WIF identity.
metadata() {
  # The auth action exports GOOGLE_CLOUD_PROJECT from the deployer account email.
  gcloud compute instances describe "$MAIN_VM_INSTANCE" --zone "$MAIN_VM_ZONE" \
    --project "$GOOGLE_CLOUD_PROJECT" --format=json | jq -cS "$SANDBOX_BAKE_SETTINGS"
}

# Load the checkout pins and order from the checked Build archive.
verified_build() {
  python3 scripts/hosted_build_record.py /dev/stdout --verified "$1"
}

# Compare the parts of a Build record that govern checkout and ordering.
build_identity() {
  jq -cS '{commit,pair,run_number,sandbox_recipe_tree}' <<< "$1"
}

# A missing subscription is recorded against the selection, before any attempt exists.
require_subscription() {
  if [[ -z "$(jq -r '."ge-sandbox-bake-events-subscription" // empty' <<< "$settings")" ]]; then
    if [[ -n "${BAKE_SELECTION:-}" ]]; then
      status "$BAKE_SELECTION" success waiting-for-subscription
    fi
    echo "Sandbox host bake skipped because the main VM has no bake event subscription."
    exit 0
  fi
}

# Run the pinned private controller and keep its diagnostic stream off public logs.
baker() {
  local action="$1"
  shift
  if ! env -u GH_TOKEN -u GITHUB_TOKEN uv run --project "$GITHUB_WORKSPACE/.bake-public" \
    --directory "$GITHUB_WORKSPACE/.hosted" --frozen --no-dev \
    python -m scripts.bake_sandbox_base "$action" "$@" 2>"$state/controller.err"; then
    echo "::error title=Sandbox host bake::$action failed for selected release $release_id" >&2
    return 1
  fi
}

if [[ "$1" == outcome ]]; then
  status "$BAKE_DEPLOYMENT" "$BAKE_OUTCOME" "${BAKE_RESULT:-failed}"
  exit 0
fi

[[ -n "${BAKE_RELEASE:-}" ]] || exit 0
public="$(jq -er .commit <<< "$BAKE_RELEASE")"
hosted="$(jq -er .pair.private.sha <<< "$BAKE_RELEASE")"
release_id="$(jq -er .pair.release_id <<< "$BAKE_RELEASE")"
case "$1" in
  plan)
    prior="$(history latest)"
    latest="$(history selected latest)"
    selection_id="$(jq -r '.id // empty' <<< "$latest")"
    # A skipped Build can reuse an app pair older than the admitted host pair.
    if [[ "$public" != "$INFRA_COMMIT" && -n "$selection_id" ]]; then
      previous_release="$(jq -er .payload.pair.release_id <<< "$latest")"
      if [[ "$previous_release" != "$release_id" ]]; then
        previous_pair="$(verified_build "$previous_release")"
        previous_public="$(jq -er .commit <<< "$previous_pair")"
        if git merge-base --is-ancestor "$previous_public" "$INFRA_COMMIT"; then
          current="$(python3 scripts/deploy_decide.py sandbox-base-fresh --candidate "$BAKE_RELEASE" \
            --main-ref "$INFRA_COMMIT" <<< "$previous_pair")"
          if [[ "$current" != true ]]; then
            BAKE_RELEASE="$previous_pair"
            public="$previous_public"
          fi
        fi
      fi
    fi
    previous="$(jq -c '.payload + {outcome}' <<< "$prior")"
    decision="$(python3 scripts/deploy_decide.py sandbox-base --candidate "$BAKE_RELEASE" \
      --infra "$INFRA_COMMIT" --previous "$previous")"
    inputs="$(jq -cS .inputs <<< "$decision")"
    [[ "$inputs" != '{}' ]] || exit 0
    selection="$(jq -cS --argjson inputs "$inputs" '{commit,pair,run_number,inputs:$inputs}' <<< "$BAKE_RELEASE")"
    pending="$(jq -r .pending <<< "$decision")"
    if [[ "$selection" != "$(jq -cS .payload <<< "$latest")" ]]; then
      lock_selection
      selections="$(history selected)"
      current="$(fresh "$selections")"
      [[ "$current" == true ]] || exit 0
      latest="$(history selected latest)"
      selection_id="$(jq -r '.id // empty' <<< "$latest")"
    fi
    previous_inputs="$(jq -cS '.payload.inputs // {}' <<< "$latest")"
    selection_status=selected
    if [[ "$inputs" != "$previous_inputs" ]]; then
      pending=true
    elif [[ "$pending" == true && -n "$selection_id" ]]; then
      selection_status="$(history selected "$selection_id")"
      selection_status="${selection_status:-selected}"
    fi
    if [[ "$selection" != "$(jq -cS .payload <<< "$latest")" ]]; then
      selection_id="$(deployment selection "$selection")"
      status "$selection_id" success "$selection_status"
    fi
    printf 'release=%s\nconfig=%s\nselection=%s\n' "$BAKE_RELEASE" \
      "$(jq -r '.payload.config // empty' <<< "$prior")" "$selection_id" >> "$GITHUB_OUTPUT"
    if [[ "$selection_status" == waiting-for-subscription ]]; then
      printf 'waiting=true\n' >> "$GITHUB_OUTPUT"
    elif [[ "$pending" == true ]]; then
      printf 'sandbox_base=true\n' >> "$GITHUB_OUTPUT"
    fi
    ;;
  preflight)
    [[ "$BAKE_PLANNED" == true ]] || { echo "The sandbox host release could not be planned." >&2; exit 1; }
    selections="$(history selected)"
    current="$(fresh "$selections")"
    if [[ "$current" != true ]]; then
      echo "Sandbox host release $release_id is superseded."
      exit 0
    fi
    settings="$(metadata)"
    require_subscription
    verified="$(verified_build "$release_id")"
    if [[ "$(build_identity "$verified")" != "$(build_identity "$BAKE_RELEASE")" ]]; then
      echo "Sandbox host release $release_id does not match its checked Build." >&2
      exit 1
    fi
    if [[ "${BAKE_WAITING:-false}" == true ]]; then
      status "$BAKE_SELECTION" success selected
    fi
    printf 'public_sha=%s\nhosted_sha=%s\n' "$public" "$hosted" >> "$GITHUB_OUTPUT"
    ;;
  bake)
    test "$(git -C .bake-public rev-parse HEAD)" = "$public"
    test "$(jq -er .pair.public.sha <<< "$BAKE_RELEASE")" = "$public"
    python3 scripts/hosted_checkout.py verify
    test "$(git -C .hosted rev-parse HEAD)" = "$hosted"
    test "$(git -C .hosted rev-parse HEAD:sandbox_image)" = "$(jq -er .sandbox_recipe_tree <<< "$BAKE_RELEASE")"
    state="$RUNNER_TEMP/sandbox-base"
    mkdir -p "$state"
    settings="$(metadata)"
    # Read a required setting from the metadata snapshot used for this attempt.
    value() {
      jq -er --arg key "ge-sandbox-$1" '.[$key] | select(length > 0)' <<< "$settings"
    }
    require_subscription
    selections="$(history selected)"
    current="$(fresh "$selections")"
    [[ "$current" == true ]] || exit 0
    project="$(value project)"
    bucket="$(value outputs-bucket)"
    ca="$(value ssh-ca-key)"
    subscription="$(value bake-events-subscription)"
    subnet="$(value subnetwork)"
    environment="$(value environment)"
    prior="$(history latest)"
    old_id="$(jq -r '.id // empty' <<< "$prior")"
    old_outcome="$(jq -r '.outcome // empty' <<< "$prior")"
    if [[ -n "$old_id" && "$old_outcome" != ready && "$old_outcome" != reconciled ]]; then
      jq -e .payload.attempt <<< "$prior" > "$state/unfinished.json"
      recovered="$(baker reconcile --project "$(jq -er .payload.project <<< "$prior")" \
        --outputs-bucket "$(jq -er .payload.bucket <<< "$prior")" --attempts-file "$state/unfinished.json")"
      jq -e 'length == 1 and all(.[]; .status == "cleaned" or .status == "already_promoted")' \
        <<< "$recovered" >/dev/null
      status "$old_id" success reconciled
    fi
    shared=(--project "$project" --ssh-ca-key "$ca"
      --shell-digest-file "$GITHUB_WORKSPACE/.bake-public/sandbox_image/shell.digest"
      --private-commit "$hosted" --public-commit "$public" --release-id "$release_id")
    echo "Checking the sandbox host image for release $release_id."
    fingerprint="$(baker fingerprint "${shared[@]}" --check-family)"
    name="$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
    attempt="$(baker plan-attempt --attempt-id "$name" --fingerprint "$(jq -er .fingerprint <<< "$fingerprint")" \
      --state-file "$state/attempt.json")"
    decision="$(python3 scripts/deploy_decide.py sandbox-base --candidate "$BAKE_RELEASE" \
      --infra "$INFRA_COMMIT" --previous '{}')"
    config="$(printf '%s' "$settings" | sha256sum | cut -d' ' -f1)"
    record="$(jq -c --arg project "$project" --arg bucket "$bucket" --arg config "$config" \
      --argjson inputs "$(jq -c .inputs <<< "$decision")" --argjson attempt "$attempt" \
      '{commit,pair,run_number,inputs:$inputs,project:$project,bucket:$bucket,config:$config,attempt:$attempt}' <<< "$BAKE_RELEASE")"
    id="$(deployment release "$record")"
    printf 'BAKE_DEPLOYMENT=%s\n' "$id" >> "$GITHUB_ENV"
    status "$id" in_progress baking
    if [[ "$(jq -r .family_matches <<< "$fingerprint")" == true ]]; then
      jq -c '{action:"noop",image:.current_head,fingerprint}' <<< "$fingerprint"
      echo 'BAKE_RESULT=ready' >> "$GITHUB_ENV"
      exit 0
    fi
    baked="$(baker bake "${shared[@]}" --stage-only --subnetwork "$subnet" \
      --outputs-bucket "$bucket" --environment "$environment" --events-subscription "$subscription" \
      --attempt-id "$name" --state-file "$state/attempt.json")"
    action="$(jq -er .action <<< "$baked")"
    if [[ "$action" == staged ]]; then
      lock_selection
      applied="$(metadata)"
      selections="$(history selected)"
      current="$(fresh "$selections")"
      if [[ "$current" != true || "$settings" != "$applied" ]]; then
        echo "Sandbox host release $release_id was superseded before promotion."
        # Stage-only has already removed the VM and recipe. The image stays off-family.
        echo 'BAKE_RESULT=reconciled' >> "$GITHUB_ENV"
        exit 0
      fi
      baked="$(baker promote --project "$project" --state-file "$state/attempt.json")"
      flock -u 9
    fi
    jq -ce 'select(.action == "promoted" or .action == "noop") | {action,image,fingerprint}' <<< "$baked"
    echo 'BAKE_RESULT=ready' >> "$GITHUB_ENV"
    ;;
  *)
    echo "Expected plan, preflight, bake or outcome." >&2
    exit 2
    ;;
esac
