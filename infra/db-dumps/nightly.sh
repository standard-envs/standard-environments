#!/usr/bin/env bash
# The nightly local backup: the database dump, new CAS objects, then each mirrored bucket prefix
# (GE_BACKUP_MIRRORS). All always run; any failure exits non-zero and raises a notification.
set -uo pipefail
umask 077 # run data and the dump stay readable only by this user

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
cas_bucket="${GE_BACKUP_CAS_BUCKET:?GE_BACKUP_CAS_BUCKET is required}"
cas_dest="${GE_BACKUP_CAS_DEST:?GE_BACKUP_CAS_DEST is required}"
min_free_gb="${GE_BACKUP_MIN_FREE_GB:-50}"
floor_kb=$((min_free_gb * 1024 * 1024))
space_check_seconds="${GE_BACKUP_SPACE_CHECK_SECONDS:-10}"
mirrors="${GE_BACKUP_MIRRORS:-}"
mirror_dest="${GE_BACKUP_MIRROR_DEST:-}"
copy_note=""
copier=""
copy_exit=0

# Print a UTC-stamped line to the agent's log.
log() {
  printf '%s ge-backup: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

# Review (2026-10-04): no separate stale-backup alarm; the Mac runs always-on, every failed
# run notifies here and logs, and a missed night shows as an old dumped_at in current/ge.json.

# Print the KiB free on the disk holding $1; fail when df gives no number.
free_kb() {
  local kb
  kb="$(df -Pk "$1" 2>/dev/null | awk 'NR == 2 {print $4}')"
  [[ "${kb}" =~ ^[0-9]+$ ]] || return 1
  echo "${kb}"
}

# Stop the background copy, if one is running, and wait for it to exit.
stop_copier() {
  trap '' TERM INT HUP
  if [[ -n "${copier}" ]]; then
    kill "${copier}" 2>/dev/null
    wait "${copier}" 2>/dev/null
  fi
  exit 143
}
# A stopped run takes its copy with it, so no copy outlives the run that holds the lock.
trap stop_copier TERM INT HUP

# Review (2026-10-05): bash has no docstrings; each function is described by the comment above it,
# the convention every script in infra/db-dumps follows.

# Print the ERROR lines of copy log $1. gcloud writes progress dots with no newline, so a line can
# start with them.
copy_errors() {
  sed 's/^\.*//' "$1" | grep '^ERROR'
}

# Launch a copy, watch the disk holding $1 and reap the child under the lock.
run_copy() {
  local dir="$1" free waited=0 status=0 stop_requested=0
  shift
  # Remember a stop until we know which child to signal. Pass the repair heredoc through.
  trap 'stop_requested=1' TERM INT HUP
  "$@" <&0 &
  copier=$!
  trap stop_copier TERM INT HUP
  ((stop_requested == 0)) || stop_copier
  while kill -0 "${copier}" 2>/dev/null; do
    sleep 1
    waited=$((waited + 1))
    ((waited % space_check_seconds == 0)) || continue
    if ! free="$(free_kb "${dir}")" || ((free < floor_kb)); then
      kill "${copier}" 2>/dev/null
      status=1 # even if the copy ends on its own before the signal lands
      copy_note="disk nearly full, copy stopped with ${free:-unknown} KiB free"
      break
    fi
  done
  wait "${copier}"
  copy_exit=$?
  copier=""
  ((status == 0 && copy_exit == 0))
}

# Run rsync in the background with this run's lock and capture its diagnostics.
watched_copy() {
  local dir="$1" out="$2"
  shift 2
  run_copy "${dir}" "$@" </dev/null >"${out}" 2>&1 && return 0
  if ((copy_exit != 0)); then
    # gcloud prints each file's error mid-run, among later copies, so the tail alone misses it.
    copy_errors "${out}" >&2
    tail -n 20 "${out}" >&2
  fi
  return 1
}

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

# Take the CAS lock and clear repair downloads a killed run left, before any space check counts
# them; one run at a time, so the marker and repairs belong to the run holding the lock.
cas_prepare() {
  local dst="${cas_dest}/sha256"
  exec 8>>"${cas_dest}/.ge-backup.lock"
  python3 -c 'import fcntl; fcntl.flock(8, fcntl.LOCK_EX | fcntl.LOCK_NB)' 2>/dev/null || {
    log "another backup run holds ${cas_dest}"
    return 1
  }
  mkdir -p "${dst}"
  # BSD find exits 0 when -delete is refused, so check that none is left.
  find "${dst}" -type f -name '.*' -delete
  if [[ -n "$(find "${dst}" -type f -name '.*' -print | head -n 1)" ]]; then
    log "could not remove a leftover repair file under ${dst}"
    return 1
  fi
}

# Mirror sha256/ (never the staging/ uploads), hashing only new or changed files against their
# names; a verified local copy is never replaced, and nothing good is ever deleted.
cas_copy() {
  local src="gs://${cas_bucket}/sha256" dst="${cas_dest}/sha256" status=0
  local before="${cas_dest}/.ge-cas-before" fresh="${cas_dest}/.ge-cas-fresh"
  local copylog="${cas_dest}/.ge-cas-copy.log" differ="${cas_dest}/.ge-cas-differ"
  # What was here before the copy; anything else afterwards is a first copy to hash, whatever the
  # drive's clock. A killed run leaves this list, so its copies are checked next night.
  if [[ ! -f "${before}" ]]; then
    local before_tmp="${before}.new"
    rm -f "${before_tmp}" || return 1
    if [[ -e "${before}" ]] || ! find "${dst}" -type f | LC_ALL=C sort >"${before_tmp}" ||
      ! mv -f "${before_tmp}" "${before}"; then
      log "could not save the CAS baseline; no objects copied"
      rm -f "${before_tmp}"
      return 1
    fi
  fi
  # Pass 1 copies only what is missing. It keeps fd 8: while it writes here, no run may start.
  watched_copy "${dst}" "${copylog}" \
    gcloud storage rsync --recursive --no-clobber "${src}" "${dst}" || status=1
  # Under the floor, repairs would only add more; the before-list keeps them for next night.
  [[ -z "${copy_note}" ]] || return 1
  # pipefail: a listing that fails never passes for "nothing new"; the before-list stays.
  if ! find "${dst}" -type f | LC_ALL=C sort | LC_ALL=C comm -13 "${before}" - >"${fresh}"; then
    log "could not list ${dst} to find this run's copies; they are checked next night"
    rm -f "${fresh}"
    return 1
  fi
  # Pass 2: pin each repair to the generation whose size we checked. Keep the listing
  # in a file because a long list in the environment would exceed macOS's exec limit.
  if ! gcloud storage objects list "${src}/**" --format="value(name,size,creation_time,generation)" \
    >"${differ}" 2>"${copylog}" 8>&-; then
    tail -n 20 "${copylog}" >&2
    rm -f "${differ}"
    return 1
  fi
  GE_CAS_BEFORE="${before}" GE_CAS_FRESH="${fresh}" GE_CAS_DIFFER_FILE="${differ}" \
    GE_CAS_FLOOR_KB="${floor_kb}" GE_CAS_SRC="${src}" GE_CAS_DST="${dst}" \
    run_copy "${dst}" python3 - <<'PY' || status=1
import datetime, hashlib, os, signal, subprocess, sys, tempfile

def stop_repair(signum, frame):
    """Stop the worker's own group, including gcloud helpers, and unwind subprocess.run."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.killpg(os.getpgrp(), signal.SIGTERM)
    raise SystemExit(143)

os.setsid()
signal.signal(signal.SIGTERM, stop_repair)

def digest(path):
    """The hex SHA-256 of the file at *path*, read in 1 MiB blocks."""
    sha = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            sha.update(block)
    return sha.hexdigest()

failed = False
# A local copy is a repair candidate when its size or rsync's mtime (the object's creation time,
# within 2 s for coarse-clock drives) differs; a missing one is pass 1's to copy next night.
src, dst = os.environ["GE_CAS_SRC"], os.environ["GE_CAS_DST"]
differ = []
with open(os.environ["GE_CAS_DIFFER_FILE"]) as handle:
    for line in handle:
        name, size, created, generation = line.rstrip("\n").split("\t")
        key = name.removeprefix("sha256/")
        local = os.path.join(dst, key)
        when = datetime.datetime.strptime(created, "%Y-%m-%dT%H:%M:%S%z").timestamp()
        if os.path.exists(local):
            stat = os.stat(local)
            if stat.st_size != int(size) or abs(stat.st_mtime - when) > 2:
                differ.append((f"{src}/{key}#{generation}", local, (when, int(size))))
os.remove(os.environ["GE_CAS_DIFFER_FILE"])
with open(os.environ["GE_CAS_FRESH"]) as handle:
    fresh = handle.read().splitlines()
for local in fresh:
    if os.path.exists(local) and digest(local) != os.path.basename(local):
        os.remove(local)  # a first copy with no earlier good copy behind it
        print(f"ge-backup: {local} did not hash to its name; removed the fresh copy")
        failed = True
os.remove(os.environ["GE_CAS_FRESH"])
os.remove(os.environ["GE_CAS_BEFORE"])

def check_space(directory, needed):
    """The old copy stays in place, so the entire download must fit above the floor."""
    free = subprocess.run(["df", "-Pk", directory], capture_output=True, text=True)
    lines = free.stdout.splitlines()
    fields = lines[1].split() if free.returncode == 0 and len(lines) > 1 else []
    kb = fields[3] if len(fields) > 3 else ""
    if not kb.isdigit() or (int(kb) - floor) * 1024 < needed:
        sys.exit(f"ge-backup: repairs stopped, {kb or 'unknown'} KiB free, "
                 f"need {needed} bytes above the {floor} KiB floor")

def fetch(url, local, name, size):
    """Download *url* into a temporary file of this run's own; its path if it hashes to *name*."""
    directory = os.path.dirname(local)
    check_space(directory, size)
    handle, part = tempfile.mkstemp(dir=directory, prefix=f".{name}.")
    os.close(handle)
    keep = False
    try:
        result = subprocess.run(["gcloud", "storage", "cp", url, part])
        check_space(directory, 0)
        keep = result.returncode == 0 and digest(part) == name
        return part if keep else None
    finally:
        if not keep:
            os.remove(part)

floor = int(os.environ["GE_CAS_FLOOR_KB"])
for url, local, meta in differ:
    name = os.path.basename(local)
    good = os.path.exists(local) and digest(local) == name
    # A verified local file is compared with the cloud bytes only when the sizes match.
    same_size = meta and (not good or meta[1] == os.path.getsize(local))
    part = fetch(url, local, name, meta[1]) if same_size else None
    if good:
        if part:
            os.remove(part)  # the cloud bytes hash to the name too: only the time drifted
            os.utime(local, (meta[0], meta[0]))
            continue
        # A good backup outlives a cloud object rewritten in place; say so instead.
        print(f"ge-backup: {url} differs from the verified local copy; kept the local copy")
        failed = True
        continue
    if part:
        os.utime(part, (meta[0], meta[0]))
        os.replace(part, local)
        print(f"ge-backup: repaired {name}")
        continue
    print(f"ge-backup: {url} did not hash to its name; local copy left as it was")
    failed = True
sys.exit(1 if failed else 0)
PY
  return "${status}"
}

if [[ ! -d "${cas_dest}" ]]; then
  log "CAS destination ${cas_dest} is missing (drive not mounted?)"
  failed+=("CAS copy")
elif ! cas_prepare; then
  failed+=("CAS copy")
elif ! free="$(free_kb "${cas_dest}")"; then
  log "CAS copy skipped: could not read free space on ${cas_dest}"
  failed+=("CAS copy (free space unknown)")
elif ((free < floor_kb)); then
  # Uploads land in the CAS unchecked, so the copy stops before it could fill this disk.
  log "CAS copy skipped: $((free / 1024 / 1024)) GiB free, under the ${min_free_gb} GiB floor"
  failed+=("CAS copy (disk nearly full, $((free / 1024 / 1024)) GiB free)")
elif cas_copy; then
  log "CAS copy ok"
else
  [[ -z "${copy_note}" ]] || log "CAS copy: ${copy_note}"
  failed+=("CAS copy${copy_note:+ (${copy_note})}")
fi

# Review (2026-10-05): rsync spots a rewritten object by its new creation time (set as mtime); the
# mirror folder is on APFS with nanosecond times, so an equal-sized rewrite is never missed there.
# Copy each mirror (bucket/prefix) as it is into <mirror dest>/<bucket>/<prefix>: run state that
# changes while a job runs, so a newer cloud file replaces the local one; nothing is deleted.
mirror_copy() {
  local spec="$1" dst="${mirror_dest}/$1" out="${mirror_dest}/.ge-mirror-copy.log" errors moved
  mkdir -p "${dst}"
  watched_copy "${dst}" "${out}" \
    gcloud storage rsync --recursive "gs://${spec}" "${dst}" && return 0
  [[ -z "${copy_note}" ]] || return 1 # the disk floor stopped it
  # A running job rewrites live files (harbor.log.tail) after rsync lists them, so a 404 for the
  # listed version means a newer one exists, copied once the job ends. Other errors fail it.
  errors="$(copy_errors "${out}" | grep -c .)"
  moved="$(copy_errors "${out}" | grep -cE '^ERROR: gs://[^ ]+#[0-9]+ not found: 404\.$')"
  # gcloud exits 1 for files it could not copy; 128+n means a signal killed it mid-copy.
  ((copy_exit == 1 && moved > 0 && moved == errors)) || return 1
  # Review (2026-11-06): an admin purge deleting files mid-copy lands here too. Those files are
  # gone from the cloud either way, so failing the night would only alert on an intended delete.
  log "mirror ${spec}: ${moved} files were replaced or removed after the listing"
}

if [[ -n "${mirrors}" ]]; then
  if [[ ! -d "${mirror_dest}" ]]; then
    log "mirror destination ${mirror_dest:-unset} is missing (drive not mounted?)"
    failed+=("mirrors")
  elif ! { exec 7>>"${mirror_dest}/.ge-backup.lock"; } 2>/dev/null; then
    log "cannot open the lock in ${mirror_dest}"
    failed+=("mirrors")
  elif ! python3 -c 'import fcntl; fcntl.flock(7, fcntl.LOCK_EX | fcntl.LOCK_NB)' 2>/dev/null; then
    log "another backup run holds ${mirror_dest}"
    failed+=("mirrors")
  else
    for spec in ${mirrors}; do
      copy_note=""
      if ! free="$(free_kb "${mirror_dest}")" || ((free < floor_kb)); then
        log "mirror ${spec} skipped: ${free:-unknown} KiB free, under the ${min_free_gb} GiB floor"
        failed+=("mirror ${spec} (disk nearly full)")
      elif mirror_copy "${spec}"; then
        log "mirror ${spec} ok"
      else
        failed+=("mirror ${spec}${copy_note:+ (${copy_note})}")
      fi
    done
  fi
fi

if ((${#failed[@]})); then
  log "failed: ${failed[*]}"
  notify "${failed[*]} failed; see ~/Library/Logs/ge-backup.log"
  exit 1
fi
log "backup complete"
