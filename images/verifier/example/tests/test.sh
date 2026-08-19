#!/bin/bash
# No `uvx --with ...` -- rewardkit and ge-criteria are already in the image.
# The evidence file makes the example judge run (rather than taking the empty
# evidence guard), and the absent credential proves its failure does not erase
# the two programmatic dimensions.
set -euo pipefail

printf 'example evidence\n' > /app/example-evidence.txt
ge-rewardkit /tests/tests

python - <<'PY'
import json
from pathlib import Path

out = Path("/logs/verifier")
rewards = json.loads((out / "reward.json").read_text())
errors = json.loads((out / "reward-errors.json").read_text())
assert set(rewards) == {"correctness", "formatting"}, rewards
assert errors["judged"]["status"] == "errored", errors
assert errors["reward"]["kind"] == "aggregate", errors
print(json.dumps(rewards, sort_keys=True))
print(json.dumps(errors, sort_keys=True))
PY
