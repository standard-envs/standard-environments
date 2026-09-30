#!/usr/bin/env bash
# Copy dump objects this Mac does not have yet from the dump bucket, with the operator's
# own gcloud login; it never deletes or replaces a local or remote copy.
set -euo pipefail
umask 077 # the dumps hold user emails

bucket="${GE_DB_DUMP_BUCKET:-}"
if [[ -z "${bucket}" ]]; then
  echo "ge-db-dumps-pull: set GE_DB_DUMP_BUCKET (install-pull-agent.sh writes it)" >&2
  exit 2
fi
dest="${GE_DB_DUMP_DEST:-${HOME}/Backups/ge-db-dumps}"

log() {
  printf '%s ge-db-dumps-pull: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

# An unmounted external drive must not become a folder on the boot disk.
if [[ ! -d "${dest}" ]]; then
  log "destination ${dest} is missing (drive not mounted?); nothing copied"
  exit 1
fi

listing="$(mktemp)"
errors="$(mktemp)"
trap 'rm -f "${listing}" "${errors}"' EXIT
if ! gcloud storage ls "gs://${bucket}/ge/**" >"${listing}" 2>"${errors}"; then
  if grep -q "matched no objects" "${errors}"; then
    log "no dumps in gs://${bucket} yet"
    exit 0
  fi
  cat "${errors}" >&2
  log "listing gs://${bucket} failed"
  exit 1
fi

copied=0
failed=0
while IFS= read -r url; do
  relative="${url#"gs://${bucket}/"}"
  case "${relative}" in
    ge/*.dump | ge/*.json) ;;
    *) continue ;;
  esac
  [[ "${relative}" != *..* ]] || continue
  target="${dest}/${relative}"
  [[ -e "${target}" ]] && continue
  mkdir -p "$(dirname "${target}")"
  partial="$(dirname "${target}")/.partial-$(basename "${target}")"
  if gcloud storage cp "${url}" "${partial}" >/dev/null 2>>"${errors}" && mv -n "${partial}" "${target}"; then
    copied=$((copied + 1))
  else
    rm -f "${partial}"
    failed=$((failed + 1))
    log "copy of ${url} failed"
  fi
done <"${listing}"

[[ "${failed}" -eq 0 ]] || cat "${errors}" >&2
log "copied ${copied} new object(s) to ${dest}, ${failed} failed"
[[ "${failed}" -eq 0 ]]
