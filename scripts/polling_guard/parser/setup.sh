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
cd "$package_dir"
expected_bun=$(cat "$repo_dir/.bun-version")
expected_bun=${expected_bun%"$(printf '\r')"}
actual_bun=$(bun --version 2>/dev/null || true)
if [ "$actual_node" != "v$expected_node" ]; then
  echo "polling parser setup requires Node $expected_node on PATH (found ${actual_node:-none})" >&2
  exit 1
fi
if [ "$actual_bun" != "$expected_bun" ]; then
  echo "polling parser setup requires Bun $expected_bun from .bun-version on PATH (found ${actual_bun:-none})" >&2
  exit 1
fi
# Bun's plain frozen install left a replaced manifest in place, so a damaged tree gets --force.
force=
if python3 "$repo_dir/scripts/polling_parser_install.py" --damaged "$package_dir"; then
  force=--force
fi
# The receipt goes first and returns only after the install and its pin check pass.
rm -f node_modules/.bun-install-receipt.json
bun install $force --frozen-lockfile --ignore-scripts
exec python3 "$repo_dir/scripts/polling_parser_install.py" "$package_dir"
