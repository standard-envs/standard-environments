#!/usr/bin/env bash
set -euo pipefail

readonly VERSION="1.8.1"
readonly TOOL_ROOT=".ge-data/tools/temporal/${VERSION}"
readonly ARCHIVE="${TOOL_ROOT}/temporal.tar.gz"
readonly BINARY="${TOOL_ROOT}/temporal"

case "$(uname -s)" in
  Linux)
    readonly OS="linux"
    ;;
  *)
    echo "unsupported Temporal CLI operating system: $(uname -s)" >&2
    exit 2
    ;;
esac

case "$(uname -m)" in
  x86_64|amd64)
    readonly ARCH="amd64"
    readonly EXPECTED="b94417b9a8760b30217f4b881dabce4b16a76a38b5e99e2eca3ce358b8030f06"
    ;;
  arm64|aarch64)
    readonly ARCH="arm64"
    readonly EXPECTED="f622eba969aa58fdbe8a7b58feba7578b3fc935305079eb071d34bac12ffa5bb"
    ;;
  *)
    echo "unsupported Temporal CLI architecture: $(uname -m)" >&2
    exit 2
    ;;
esac

mkdir -p "${TOOL_ROOT}"
if [[ ! -f "${ARCHIVE}" ]] \
  || ! printf '%s  %s\n' "${EXPECTED}" "${ARCHIVE}" \
    | sha256sum --check --status; then
  # A throwaway download: staged outside the checkout, removed once the archive is kept.
  readonly STAGING_ROOT="${HOME}/.cache/ge-temporal-dev"
  mkdir -p "${STAGING_ROOT}"
  TEMPORAL_TMP="$(mktemp -d "${STAGING_ROOT}/download.XXXXXX")"
  readonly TEMPORAL_TMP
  trap 'rm -rf -- "${TEMPORAL_TMP}"' EXIT
  curl --fail --location --retry 5 --retry-delay 2 --proto '=https' --tlsv1.2 \
    "https://github.com/temporalio/cli/releases/download/v${VERSION}/temporal_cli_${VERSION}_${OS}_${ARCH}.tar.gz" \
    --output "${TEMPORAL_TMP}/temporal.tar.gz"
  printf '%s  %s\n' "${EXPECTED}" "${TEMPORAL_TMP}/temporal.tar.gz" \
    | sha256sum --check --status
  install -m 0644 "${TEMPORAL_TMP}/temporal.tar.gz" "${ARCHIVE}"
  # The `exec` below never runs the EXIT trap, so the staging folder goes now.
  rm -rf -- "${TEMPORAL_TMP}"
  trap - EXIT
fi

# Extract from the verified archive every time so a modified executable cannot
# survive behind a still-valid version string.
tar -xzf "${ARCHIVE}" -C "${TOOL_ROOT}" temporal
chmod 0755 "${BINARY}"

if (($#)); then
  exec "${BINARY}" "$@"
fi
mkdir -p .ge-data/temporal
exec "${BINARY}" server start-dev \
  --db-filename .ge-data/temporal/temporal.db \
  --namespace default
