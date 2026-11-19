#!/bin/sh
set -eu

package_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
repo_dir=$(CDPATH= cd -- "$package_dir/../../.." && pwd)
expected_node=$(cat "$repo_dir/.nvmrc")
case $expected_node in
  '' | *[!0-9.]*)
    echo "polling parser setup: .nvmrc must hold a version (found '$expected_node')" >&2
    exit 1
    ;;
esac
actual_node=$(node --version 2>/dev/null || true)
if [ "$actual_node" != "v$expected_node" ]; then
  # Use mise's install of the .nvmrc release when PATH carries another Node, as the launcher does.
  mise_data=${MISE_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/mise}
  pinned="$mise_data/installs/node/$expected_node"
  if [ -x "$pinned/bin/node" ]; then
    PATH="$pinned/bin:$PATH"
    export PATH
    actual_node=$(node --version 2>/dev/null || true)
  fi
fi
actual_pnpm=$(pnpm --dir "$package_dir" --version 2>/dev/null || true)
if [ "$actual_node" != "v$expected_node" ]; then
  echo "polling parser setup requires Node $expected_node on PATH (found ${actual_node:-none})" >&2
  exit 1
fi
if [ "$actual_pnpm" != "10.32.1" ]; then
  echo "polling parser setup requires pnpm 10.32.1 for the parser package (found ${actual_pnpm:-none})" >&2
  exit 1
fi
exec pnpm --dir "$package_dir" install --frozen-lockfile --ignore-scripts
