#!/bin/bash
set -euo pipefail
python3 -I /tests/runtime.py verify "${WRITING_STAGE:?missing expected stage}" --root /tests
