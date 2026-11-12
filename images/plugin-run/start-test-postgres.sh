#!/bin/sh
# Start the image's Postgres for a target's pre-push gate, with the `ge` login its test
# databases use (CLAUDE.md Database rule 2). Safe to run again: a running cluster is left alone.
# pg_ctlcluster runs the server as `postgres`, since the role's container runs as root.
set -eu
# A role's PATH has no sbin, where Debian keeps runuser; this root-only setup adds it.
PATH="/usr/local/sbin:/usr/sbin:/sbin:$PATH"
export PATH
cluster=$(pg_lsclusters --no-header | awk 'NR == 1 { print $1, $2 }')
if [ -z "$cluster" ]; then
  pg_createcluster "$(ls /usr/lib/postgresql | sort -n | tail -n 1)" main
  cluster=$(pg_lsclusters --no-header | awk 'NR == 1 { print $1, $2 }')
fi
# shellcheck disable=SC2086 # "<version> <name>", two arguments
pg_ctlcluster $cluster status >/dev/null 2>&1 || pg_ctlcluster $cluster start
runuser -u postgres -- psql -q -v ON_ERROR_STOP=1 -c "DO \$\$ BEGIN
  CREATE ROLE ge LOGIN SUPERUSER PASSWORD 'ge';
EXCEPTION WHEN duplicate_object THEN NULL; END \$\$;"
echo "start-test-postgres: $cluster up on 5432 with role ge"
