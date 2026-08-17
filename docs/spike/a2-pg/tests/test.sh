#!/bin/bash
# Grades purely from artifacts handed off into this separate verifier container.
set -uo pipefail

mkdir -p /logs/verifier

echo "--- what this verifier container can actually see ---"
echo "sidecar dump  : $([ -f /tmp/sidecar-dump.sql ] && echo PRESENT || echo MISSING)"
echo "main dump     : $([ -f /tmp/main-dump.sql ] && echo PRESENT || echo MISSING)"
echo "agent file    : $([ -f /app/agent-written.txt ] && echo PRESENT || echo MISSING)"
echo "agent scratch : $([ -f /tmp/agent-only.txt ] && echo LEAKED || echo absent)"
echo "postgres reachable: $(getent hosts postgres >/dev/null 2>&1 && echo YES || echo NO)"
echo "psql binary   : $(command -v psql >/dev/null 2>&1 && echo PRESENT || echo absent)"
echo "--- sidecar dump contents ---"
cat /tmp/sidecar-dump.sql 2>/dev/null | grep -i 'INSERT INTO' || echo "(no INSERT lines)"
echo "--- end ---"

reward=1
fail() { echo "FAIL: $1"; reward=0; }

[ -f /tmp/sidecar-dump.sql ] || fail "sidecar pg_dump artifact missing"
[ -f /tmp/main-dump.sql ] || fail "main collect hook artifact missing"
[ -f /app/agent-written.txt ] || fail "agent-written artifact missing"
[ -e /tmp/agent-only.txt ] && fail "agent scratch leaked into verifier"

n=$(grep -ci 'INSERT INTO public.orders' /tmp/sidecar-dump.sql 2>/dev/null || echo 0)
[ "$n" -eq 3 ] || fail "expected 3 INSERT rows in sidecar dump, got $n"

echo "$reward" > /logs/verifier/reward.txt
echo "REWARD=$reward"
