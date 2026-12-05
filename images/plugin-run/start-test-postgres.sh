#!/bin/sh
# Start the image's Postgres for a target's pre-push gate, with the `ge` login its test
# databases use (CLAUDE.md Database rule 2). Safe to run again: a running cluster is left alone.
# pg_ctlcluster runs the server as `postgres`, since the role's container runs as root.
set -eu
# A role's PATH has no sbin, where Debian keeps runuser; this root-only setup adds it.
PATH="/usr/local/sbin:/usr/sbin:/sbin:$PATH"
export PATH
# Only root can start a cluster, so a non-root caller (the eval's `triage`) finds one root started or fails.
if [ "$(id -u)" != 0 ]; then
  # Review findings shown invalid (STA-318): no connect timeout, since a refused loopback connection returns at once,
  # and psql's own error prints above our message, so the cause stays visible.
  if PGPASSWORD=ge psql -q -w -h 127.0.0.1 -p 5432 -U ge -d postgres -c 'SELECT 1' >/dev/null; then
    echo "start-test-postgres: not root; a cluster already answers on 127.0.0.1:5432 as ge, left alone"
    exit 0
  fi
  echo "start-test-postgres: not root and no cluster answers on 127.0.0.1:5432 as ge; root must start it" >&2
  exit 1
fi
cluster=$(pg_lsclusters --no-header | awk 'NR == 1 { print $1, $2 }')
if [ -z "$cluster" ]; then
  pg_createcluster "$(ls /usr/lib/postgresql | sort -n | tail -n 1)" main
  cluster=$(pg_lsclusters --no-header | awk 'NR == 1 { print $1, $2 }')
fi
# shellcheck disable=SC2086 # "<version> <name>", two arguments
if ! pg_ctlcluster $cluster status >/dev/null 2>&1; then
  # overlayfs copies an image file up on its first read-write open, and a signal fails that open with EINTR
  # (trial 4ougkZa, 2026-12-05; STA-357 r3 and r4), so the cluster is copied to a sibling and renamed into place.
  data=$(pg_lsclusters --no-header | awk 'NR == 1 { print $6 }')
  # `.new` is only ever renamed from `.tmp`, so it is a whole copy. A killed run finishes from it or starts over.
  if [ ! -d "$data.new" ]; then
    rm -rf "$data.tmp"
    # Review findings shown invalid: with `$data` missing and no `.new`, `cp` stops the script with an error naming the
    # path, as `start` did before this. The repo mounts nothing over this dir, and an empty `$data` fails at `start`.
    cp -a "$data" "$data.tmp"
    mv "$data.tmp" "$data.new"
  fi
  # Overlayfs refuses to rename the image's directory (EXDEV) and `mv` would copy and delete it,
  # so the script removes it, then renames the copy.
  rm -rf "$data"
  # Review finding shown invalid: no caller runs two at once (finish.py waits on each `gate_setup` command, the eval's
  # start.sh calls it once), so no lock is added; a second `pg_ctlcluster start` on a running cluster already exits 2.
  mv "$data.new" "$data"
  pg_ctlcluster $cluster start
fi
runuser -u postgres -- psql -q -v ON_ERROR_STOP=1 -c "DO \$\$ BEGIN
  CREATE ROLE ge LOGIN SUPERUSER PASSWORD 'ge';
EXCEPTION WHEN duplicate_object THEN NULL; END \$\$;"
echo "start-test-postgres: $cluster up on 5432 with role ge"
