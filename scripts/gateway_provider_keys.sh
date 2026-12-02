# Sourced by Deploy's gateway job with TF_ROOT set: exports, masked, each provider key that
# variables.tf leaves without a value as TF_VAR_<name>, from the state's own secret version.
state="$("$(dirname "${BASH_SOURCE[0]}")/retry_network.sh" terraform -chdir="$TF_ROOT" show -json)"
for name in openrouter_api_key cheaperinference_api_key; do
  value="$(printf '%s' "$state" | jq -er --arg a "google_secret_manager_secret_version.$name" \
    '.values.root_module.resources[] | select(.address == $a) | .values.secret_data')"
  echo "::add-mask::$value"
  export "TF_VAR_$name=$value"
done
unset state value
