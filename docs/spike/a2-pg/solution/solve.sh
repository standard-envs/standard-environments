#!/bin/bash
set -euo pipefail

export PGPASSWORD=postgres

psql -h postgres -U postgres -d app <<'SQL'
CREATE TABLE orders (id int primary key, item text);
INSERT INTO orders VALUES (1, 'widget'), (2, 'gadget'), (3, 'doohickey');
SQL

echo "agent done" > /app/agent-written.txt

# Scratch state that must NOT reach the separate verifier.
echo "agent scratch" > /tmp/agent-only.txt
