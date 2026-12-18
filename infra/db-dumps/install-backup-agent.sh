#!/usr/bin/env bash
# Install the launchd agent that runs nightly.sh: copies the scripts out of the checkout,
# writes the plist with what Terraform names, and (re)loads it for this user.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
label="com.general-environments.ge-backup"
agents="${HOME}/Library/LaunchAgents"
plist="${agents}/${label}.plist"
# Recovery needs Python for the install lock before checking the other tools.
python_path="$(command -v python3)" || { echo "python3 is not on PATH" >&2; exit 2; }
support="${HOME}/Library/Application Support/ge-backup"
mkdir -p "${support}"
# Review: flock belongs to the open file description shared with Bash. On macOS a second
# opener still got EWOULDBLOCK after Python exited, until Bash closed fd 9.
exec 9>>"${support}/install.lock"
python3 -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX)'

# Review: marker removal commits the install after bootstrap. A kill between those steps leaves
# the previous settings in force for the next install, even if launchd loaded the proposal.
previous="${plist}.previous"
initial="${plist}.initial"
# Undo an interrupted or rejected proposal before reading settings or reloading the agent.
restore_accepted_plist() {
  if [[ -f "${previous}" ]]; then
    cp -p "${previous}" "${plist}.new"
    mv -f "${plist}.new" "${plist}"
  elif [[ -f "${initial}" ]]; then
    rm -f "${plist}"
    rm -f "${initial}"
  fi
}
domain="gui/$(id -u)"
if [[ -f "${previous}" || -f "${initial}" ]]; then
  # A terminated installer may have loaded the proposal before committing it.
  if ! launchctl bootout "${domain}/${label}" 2>/dev/null &&
     launchctl print "${domain}/${label}" >/dev/null 2>&1; then
    echo "could not unload the interrupted backup agent" >&2
    exit 1
  fi
  restore_accepted_plist
  if [[ -f "${previous}" ]]; then
    launchctl bootstrap "${domain}" "${plist}"
    rm -f "${previous}"
  fi
fi

search=""
for tool in gcloud cloud-sql-proxy pg_dump pg_restore psql; do
  found="$(command -v "${tool}")" || {
    echo "${tool} is not on PATH (cloud-sql-proxy comes from mise)" >&2
    exit 2
  }
  search="${search}$(dirname "${found}"):"
done
search="${search}$(dirname "${python_path}"):"

# A reinstall keeps what the installed agent uses unless the caller sets it again.
if [[ -f "${plist}" ]]; then
  saved="$(python3 - "${plist}" <<'PY'
import plistlib, sys

agent = plistlib.load(open(sys.argv[1], "rb"))
env = agent.get("EnvironmentVariables", {})
for key in ("GE_DB_DUMP_INSTANCE", "GE_DB_DUMP_USER", "GE_DB_DUMP_IMPERSONATE",
            "GE_BACKUP_CAS_BUCKET", "GE_DB_DUMP_DEST", "GE_BACKUP_CAS_DEST", "GE_BACKUP_MIN_FREE_GB",
            "GE_BACKUP_MIRROR_DEST", "GE_BACKUP_MIRRORS"):
    if env.get(key):
        print(f"{key}={env[key]}")
if "Hour" in agent.get("StartCalendarInterval", {}):
    print(f"GE_BACKUP_HOUR={agent['StartCalendarInterval']['Hour']}")
PY
  )" || {
    # Defaults here could quietly move an external-drive backup onto the boot disk.
    echo "cannot read the installed agent ${plist}; fix or remove it, then install again" >&2
    exit 2
  }
  while IFS='=' read -r key value; do
    [[ -z "${key}" || -n "${!key:-}" ]] || export "${key}=${value}"
  done <<<"${saved}"
fi
# Read one Terraform output of the control-plane root.
output() {
  terraform -chdir="${here}/../control-plane/dev" output -raw "$1"
}
instance="${GE_DB_DUMP_INSTANCE:-$(output instance_connection_name)}"
dump_user="${GE_DB_DUMP_USER:-$(output db_dump_database_user)}"
dump_account="${GE_DB_DUMP_IMPERSONATE:-$(output db_dump_service_account)}"
# The shared CAS is <project>-cas; the project is the instance name's first field.
cas_bucket="${GE_BACKUP_CAS_BUCKET:-${instance%%:*}-cas}"
backups="${HOME}/Backups"
db_dest="${GE_DB_DUMP_DEST:-${backups}/ge-db}"
cas_dest="${GE_BACKUP_CAS_DEST:-${backups}/ge-cas}"
# A drive-based setup from before mirrors must name its mirror folder, or jobs/ lands on the boot
# disk beside a drive backup.
if [[ -z "${GE_BACKUP_MIRROR_DEST:-}" &&
  ("${db_dest}" != "${backups}/ge-db" || "${cas_dest}" != "${backups}/ge-cas") ]]; then
  echo "set GE_BACKUP_MIRROR_DEST beside ${db_dest} and ${cas_dest}" >&2
  exit 2
fi
mirror_dest="${GE_BACKUP_MIRROR_DEST:-${backups}/ge-mirror}"
# Each folder takes its own lock, and one run cannot hold the same folder's lock twice;
# compared where they lead, so a symlink or a trailing `/.` is still the same folder.
# Review (2026-10-05): case-variant spellings (ge-cas vs GE-CAS) are not compared; the installer
# writes both folder names itself, and a hand-typed variant only makes the mirror report the lock.
real_path() { python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1"; }
# A relative custom folder is anchored to this directory, since launchd runs the agent elsewhere;
# an absolute one stays as typed, so a symlink to a removable drive keeps following its target.
anchor() { [[ "$1" == /* ]] && printf '%s' "$1" || printf '%s/%s' "${PWD}" "$1"; }
[[ -z "${GE_DB_DUMP_DEST:-}" ]] || db_dest="$(anchor "${db_dest}")"
[[ -z "${GE_BACKUP_CAS_DEST:-}" ]] || cas_dest="$(anchor "${cas_dest}")"
[[ -z "${GE_BACKUP_MIRROR_DEST:-}" ]] || mirror_dest="$(anchor "${mirror_dest}")"
if [[ "$(real_path "${mirror_dest}")" == "$(real_path "${cas_dest}")" ]]; then
  echo "GE_BACKUP_MIRROR_DEST must be its own folder, not the CAS folder ${cas_dest}" >&2
  exit 2
fi
# jobs/ is the batch bucket's run data (manifests, transcripts) and exists nowhere else.
mirrors="${GE_BACKUP_MIRRORS:-${instance%%:*}-batch/jobs ${instance%%:*}-batch/skill2env}"
[[ "${mirrors}" =~ [^[:space:]] ]] || {
  echo "GE_BACKUP_MIRRORS is blank; unset it for the default, or name bucket/prefix entries" >&2
  exit 2
}
# Split with filename expansion off, so `b/*` is checked as written, not as a folder it matches.
set -f
mirror_list=(${mirrors})
set +f
for spec in "${mirror_list[@]}"; do
  # Review (2026-10-05): the bucket part is not checked against every GCS naming rule; the
  # default list is derived from the instance, and a mistyped custom bucket fails loudly in gcloud.
  segment='[A-Za-z0-9._-]+'
  [[ "${spec}" =~ ^[a-z0-9][a-z0-9._-]*/${segment}(/${segment})*$ && "${spec}" != *..* ]] || {
    echo "GE_BACKUP_MIRRORS entries must be bucket/prefix, not ${spec}" >&2
    exit 2
  }
done
# Saved settings are read back one per line, so the list is saved on a single line.
mirrors="${mirror_list[*]}"
hour="${GE_BACKUP_HOUR:-4}"
[[ "${hour}" =~ ^([0-9]|1[0-9]|2[0-3])$ ]] || {
  echo "GE_BACKUP_HOUR must be an hour from 0 to 23, not ${hour}" >&2
  exit 2
}
min_free_gb="${GE_BACKUP_MIN_FREE_GB:-50}"
# Plain decimal, at most six digits: bash reads a leading 0 as octal, and a huge value overflows.
[[ "${min_free_gb}" =~ ^(0|[1-9][0-9]{0,5})$ ]] || {
  echo "GE_BACKUP_MIN_FREE_GB must be a whole number of GiB (0 to 999999), not ${min_free_gb}" >&2
  exit 2
}

mkdir -p "${agents}" "${HOME}/Library/Logs"
install -m 0644 "${here}/libpq.sh" "${support}/libpq.sh"
install -m 0755 "${here}/dump.sh" "${support}/dump.sh"
install -m 0755 "${here}/nightly.sh" "${support}/nightly.sh"
# The default folders are created here; a custom one (an external drive) never is.
for pair in "GE_DB_DUMP_DEST:${db_dest}" "GE_BACKUP_CAS_DEST:${cas_dest}" \
  "GE_BACKUP_MIRROR_DEST:${mirror_dest}"; do
  name="${pair%%:*}" folder="${pair#*:}"
  if [[ -z "${!name:-}" ]]; then
    (umask 077 && mkdir -p "${folder}")
    chmod 700 "${folder}" # an existing folder keeps its mode under mkdir -p
  elif [[ ! -d "${folder}" ]]; then
    echo "note: ${folder} does not exist now; each run logs and fails until it does" >&2
  fi
done

if [[ -f "${plist}" ]]; then
  cp -p "${plist}" "${previous}.new"
  mv -f "${previous}.new" "${previous}"
else
  : >"${initial}"
fi
python3 - "${plist}" "${label}" "${support}/nightly.sh" "${hour}" \
  "${search}/usr/bin:/bin" "${HOME}/Library/Logs/ge-backup.log" \
  "GE_DB_DUMP_INSTANCE=${instance}" "GE_DB_DUMP_USER=${dump_user}" \
  "GE_DB_DUMP_IMPERSONATE=${dump_account}" "GE_DB_DUMP_DEST=${db_dest}" \
  "GE_BACKUP_CAS_BUCKET=${cas_bucket}" "GE_BACKUP_CAS_DEST=${cas_dest}" \
  "GE_BACKUP_MIN_FREE_GB=${min_free_gb}" "GE_BACKUP_MIRROR_DEST=${mirror_dest}" \
  "GE_BACKUP_MIRRORS=${mirrors}" <<'PY'
import os, plistlib, sys

path, label, script, hour, search, log, *pairs = sys.argv[1:]
env = dict(pair.split("=", 1) for pair in pairs)
env["PATH"] = search
with open(f"{path}.new", "wb") as handle:
    plistlib.dump({
        "Label": label,
        "ProgramArguments": ["/bin/bash", script],
        "EnvironmentVariables": env,
        "StartCalendarInterval": {"Hour": int(hour), "Minute": 0},
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }, handle)
os.replace(f"{path}.new", path)  # a failed write never leaves the installed plist empty
PY

launchctl bootout "${domain}/${label}" 2>/dev/null || true
if ! launchctl bootstrap "${domain}" "${plist}"; then
  restore_accepted_plist
  if [[ -f "${plist}" ]]; then
    if launchctl bootstrap "${domain}" "${plist}"; then
      rm -f "${previous}"
      echo "replacement failed; restored the previous agent ${plist}" >&2
    else
      echo "replacement failed; restored ${plist}, but could not reload the previous agent" >&2
    fi
  else
    echo "could not load the new agent ${plist}" >&2
  fi
  exit 1
fi
rm -f "${previous}" "${initial}"
echo "installed ${label}: daily at ${hour}:00 into ${db_dest}, ${cas_dest} and ${mirror_dest}"
echo "log: ~/Library/Logs/ge-backup.log"
