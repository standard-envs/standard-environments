#!/usr/bin/env bash
# Install the launchd agent that runs pull.sh nightly: copies the script out of the
# checkout, writes the plist, and (re)loads it for this user.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
label="com.general-environments.ge-db-dumps-pull"
# Terraform names the bucket; the agent carries it, so pull.sh states it nowhere.
bucket="${GE_DB_DUMP_BUCKET:-$(terraform -chdir="${here}/../control-plane/dev" output -raw db_dump_bucket)}"
dest="${GE_DB_DUMP_DEST:-${HOME}/Backups/ge-db-dumps}"
hour="${GE_DB_DUMP_PULL_HOUR:-8}"
gcloud_bin="$(command -v gcloud)" || {
  echo "gcloud is not on PATH" >&2
  exit 2
}

support="${HOME}/Library/Application Support/ge-db-dumps"
agents="${HOME}/Library/LaunchAgents"
plist="${agents}/${label}.plist"
mkdir -p "${support}" "${agents}" "${HOME}/Library/Logs"
install -m 0755 "${here}/pull.sh" "${support}/pull.sh"
# The default folder is created here; a custom one (an external drive) never is.
if [[ -z "${GE_DB_DUMP_DEST:-}" ]]; then
  mkdir -p "${dest}"
elif [[ ! -d "${dest}" ]]; then
  echo "note: ${dest} does not exist now; each run logs and exits until it does" >&2
fi

python3 - "${plist}" "${label}" "${support}/pull.sh" "${bucket}" "${dest}" "${hour}" \
  "$(dirname "${gcloud_bin}"):/usr/bin:/bin" "${HOME}/Library/Logs/ge-db-dumps-pull.log" <<'PY'
import plistlib, sys

path, label, script, bucket, dest, hour, search, log = sys.argv[1:]
with open(path, "wb") as handle:
    plistlib.dump({
        "Label": label,
        "ProgramArguments": ["/bin/bash", script],
        "EnvironmentVariables": {
            "GE_DB_DUMP_BUCKET": bucket, "GE_DB_DUMP_DEST": dest, "PATH": search,
        },
        "StartCalendarInterval": {"Hour": int(hour), "Minute": 0},
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }, handle)
PY

domain="gui/$(id -u)"
launchctl bootout "${domain}/${label}" 2>/dev/null || true
launchctl bootstrap "${domain}" "${plist}"
echo "installed ${label}: daily at ${hour}:00 into ${dest}; log ~/Library/Logs/ge-db-dumps-pull.log"
