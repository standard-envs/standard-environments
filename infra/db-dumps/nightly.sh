#!/usr/bin/env bash
# The nightly local backup: the database dump, then new CAS objects copied to this Mac.
# Both always run; any failure exits non-zero and raises a macOS notification.
set -uo pipefail
umask 077 # run data and the dump stay readable only by this user

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
cas_bucket="${GE_BACKUP_CAS_BUCKET:?GE_BACKUP_CAS_BUCKET is required}"
cas_dest="${GE_BACKUP_CAS_DEST:?GE_BACKUP_CAS_DEST is required}"

# Print a UTC-stamped line to the agent's log.
log() {
  printf '%s ge-backup: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

# Review (2026-10-04): no separate stale-backup alarm; the Mac runs always-on, every failed
# run notifies here and logs, and a missed night shows as an old dumped_at in current/ge.json.

# Raise a macOS notification; best-effort, since a headless session has no Notification Center.
notify() {
  osascript -e "display notification \"$1\" with title \"GE backup failed\"" 2>/dev/null || true
}

failed=()
if bash "${here}/dump.sh"; then
  log "database dump ok"
else
  failed+=("database dump")
fi

# Review (2026-10-04): same-size, same-mtime bit rot is not scanned for here; a periodic full
# hash is a separate scheduled job the principal decides on, not part of the nightly copy.

# Mirror sha256/ (never the staging/ uploads), hashing only new or changed files against their
# names; a verified local copy is never replaced, and nothing good is ever deleted.
cas_copy() {
  local src="gs://${cas_bucket}/sha256" dst="${cas_dest}/sha256"
  local pending="${cas_dest}/.ge-cas-unverified" listed status=0
  # One run at a time: the unverified list and repairs belong to the run holding the lock.
  exec 8>>"${cas_dest}/.ge-backup.lock"
  python3 -c 'import fcntl; fcntl.flock(8, fcntl.LOCK_EX | fcntl.LOCK_NB)' 2>/dev/null || {
    log "another backup run holds ${cas_dest}"
    return 1
  }
  mkdir -p "${dst}"
  # Under the lock, a hidden file in the tree is a repair download a killed run left behind.
  find "${dst}" -type f -name '.*' -delete
  # Pass 1 copies only what is missing; its copy lines are kept until hashed, so a killed run's
  # copies are checked next night. `8>&-`: a transfer outliving this run must not keep the lock.
  if ! gcloud storage rsync --recursive --no-clobber "${src}" "${dst}" \
    >>"${pending}" 2>&1 8>&-; then
    tail -n 20 "${pending}" >&2 # the copy lines are in the list; show gcloud's error too
    status=1
  fi
  # Pass 2 lists local files whose size or mtime differ from the cloud's, for repair below.
  listed="$(gcloud storage rsync --recursive --dry-run "${src}" "${dst}" 2>&1 8>&-)" || return 1
  GE_CAS_PENDING="${pending}" GE_CAS_DIFFER="$(printf '%s\n' "${listed}" |
    sed -n 's|^Would copy \(gs://[^#]*\)#[0-9]* to file://\(.*\)$|\1	\2|p')" python3 - <<'PY' ||
import datetime, hashlib, os, re, subprocess, sys, tempfile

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
    """The hex SHA-256 of the file at *path*, read in 1 MiB blocks."""
    sha = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            sha.update(block)
    return sha.hexdigest()

failed = False
pending = os.environ["GE_CAS_PENDING"]
copied = re.compile(r"^Copying (gs://\S+?)(?:#\d+)? to file://(.+)$")
with open(pending) as handle:
    fresh = [m.group(2) for m in map(copied.match, handle.read().splitlines()) if m]
for local in fresh:
    if os.path.exists(local) and digest(local) != os.path.basename(local):
        os.remove(local)  # a first copy with no earlier good copy behind it
        print(f"ge-backup: {local} did not hash to its name; removed the fresh copy")
        failed = True
os.remove(pending)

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
    # Each run downloads to its own file, so overlapping repairs never share one.
    handle, part = tempfile.mkstemp(dir=os.path.dirname(local), prefix=f".{name}.")
    os.close(handle)
    fetched = meta and subprocess.run(["gcloud", "storage", "cp", url, part]).returncode == 0
    if fetched and digest(part) == name:
        os.utime(part, (meta[0], meta[0]))
        os.replace(part, local)
        print(f"ge-backup: repaired {name}")
        continue
    os.remove(part)
    print(f"ge-backup: {url} did not hash to its name; local copy left as it was")
    failed = True
sys.exit(1 if failed else 0)
PY
    status=1
  return "${status}"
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
