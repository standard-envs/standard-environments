#!/bin/bash
set -euo pipefail
python3 -I /opt/writing/runtime.py oracle "${1:-0}"
