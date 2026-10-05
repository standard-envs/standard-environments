#!/usr/bin/env bash
# The nightly local backup: the database dump, then new CAS objects copied to this Mac.
# Both always run; any failure exits non-zero and raises a macOS notification.
set -uo pipefail
umask 077 # run data and the dump stay readable only by this user

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
cas_bucket="${GE_BACKUP_CAS_BUCKET:?GE_BACKUP_CAS_BUCKET is required}"
cas_dest="${GE_BACKUP_CAS_DEST:?GE_BACKUP_CAS_DEST is required}"

log() {
  printf '%s ge-backup: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

# Review (2026-10-04): no separate stale-backup alarm; the Mac runs always-on, every failed
# run notifies here and logs, and a missed night shows as an old dumped_at in current/ge.json.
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

# CAS objects are named by their SHA-256. Pass 1 copies only objects this Mac lacks, never
# replacing a file; pass 2 repairs a local copy whose size or mtime differs from the cloud's.
# Only the files pass 2 lists are hashed, never all ~350 GiB. Neither pass deletes anything.
cas_copy() {
  gcloud storage rsync --recursive --no-clobber "gs://${cas_bucket}" "${cas_dest}" || return 1
  local listed
  listed="$(gcloud storage rsync --recursive --dry-run "gs://${cas_bucket}" "${cas_dest}" 2>&1)" ||
    return 1
  GE_CAS_DIFFER="$(printf '%s\n' "${listed}" |
    sed -n 's|^Would copy \(gs://[^#]*\)#[0-9]* to file://\(.*\)$|\1	\2|p')" python3 - <<'PY'
import datetime, hashlib, os, subprocess, sys

def cloud(url):
    """The object's creation time (rsync's mtime for a copy) and size, or None."""
    out = subprocess.run(
        ["gcloud", "storage", "objects", "describe", url, "--format=value(creation_time,size)"],
        capture_output=True, text=True,
    )
    if out.returncode != 0:
        return None
    created, size = out.stdout.split()
    when = datetime.datetime.strptime(created, "%Y-%m-%dT%H:%M:%S%z").timestamp()
    return when, int(size)

def digest(path):
    sha = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            sha.update(block)
    return sha.hexdigest()

failed = False
for line in filter(None, os.environ["GE_CAS_DIFFER"].splitlines()):
    url, local = line.split("\t")
    name = os.path.basename(local)
    meta = cloud(url)
    if os.path.exists(local) and digest(local) == name:
        if meta and meta[1] == os.path.getsize(local):
            os.utime(local, (meta[0], meta[0]))  # only the time drifted
            continue
        # A good backup outlives a cloud object rewritten in place; say so instead.
        print(f"ge-backup: {url} differs from the verified local copy; kept the local copy")
        failed = True
        continue
    part = f"{local}.partial"
    fetched = meta and subprocess.run(["gcloud", "storage", "cp", url, part]).returncode == 0
    if fetched and digest(part) == name:
        os.utime(part, (meta[0], meta[0]))
        os.replace(part, local)
        print(f"ge-backup: repaired {name}")
        continue
    if os.path.exists(part):
        os.remove(part)
    print(f"ge-backup: {url} did not hash to its name; local copy left as it was")
    failed = True
sys.exit(1 if failed else 0)
PY
}

if [[ ! -d "${cas_dest}" ]]; then
  log "CAS destination ${cas_dest} is missing (drive not mounted?)"
  failed+=("CAS copy")
elif cas_copy; then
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
