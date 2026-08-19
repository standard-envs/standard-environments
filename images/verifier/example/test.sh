#!/bin/bash
# Standalone image acceptance mounts this example directory at /tests. Real
# Harbor tasks mount their own tests/ contents directly and do not use this
# one-level wrapper.
set -euo pipefail
exec /tests/tests/test.sh
