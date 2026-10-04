#!/usr/bin/env bash
# The nightly local backup: the database dump, then new CAS objects copied to this Mac.
# Both always run; any failure exits non-zero and raises a macOS notification.
set -uo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
cas_bucket="${GE_BACKUP_CAS_BUCKET:?GE_BACKUP_CAS_BUCKET is required}"
cas_dest="${GE_BACKUP_CAS_DEST:?GE_BACKUP_CAS_DEST is required}"

log() {
  printf '%s ge-backup: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

# Review (2026-10-04): no separate stale-backup alarm; the Mac runs always-on, every failed
# run notifies here and logs, and a missed night shows as an old dumped_at in ge.json.
notify() {
  # A notification is best-effort: a headless session has no Notification Center.
  osascript -e "display notification \"$1\" with title \"GE backup failed\"" 2>/dev/null || true
}

failed=()
if bash "${here}/dump.sh"; then
  log "database dump ok"
else
  failed+=("database dump")
fi

# Copies objects this Mac lacks; rsync never deletes here, so a cloud delete stays recoverable.
if [[ ! -d "${cas_dest}" ]]; then
  log "CAS destination ${cas_dest} is missing (drive not mounted?)"
  failed+=("CAS copy")
elif gcloud storage rsync --recursive --no-clobber "gs://${cas_bucket}" "${cas_dest}"; then
  log "CAS copy ok"
else
  failed+=("CAS copy")
fi

if ((${#failed[@]})); then
  log "failed: ${failed[*]}"
  notify "${failed[*]} failed; see ~/Library/Logs/ge-backup.log"
  exit 1
fi
log "backup complete"
