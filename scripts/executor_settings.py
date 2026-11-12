"""Write a plugin role's Claude Code settings from the principal's own
`~/.claude/settings.json`, keeping only keys that work off the Mac.

    uv run python scripts/executor_settings.py \
        packages/plugins/alert-triage/src/config/executor-settings.json

Hooks, plugins, LifeOS paths, UI and personal fields stay behind (Production rule 1):
plugins ship as pinned skills (`[[roles.claude_plugins]]`), the model comes per run.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

#: Top-level keys copied as they are.
KEYS = (
    "attribution",
    "autoCompactEnabled",
    "autoCompactWindow",
    "includeGitInstructions",
)
#: `env` keys copied: the API and Bash timeouts a long gate run needs.
ENV_KEYS = ("API_TIMEOUT_MS", "BASH_DEFAULT_TIMEOUT_MS")


def portable(settings: dict[str, object]) -> dict[str, object]:
    """The keys of *settings* a cloud session can use, in a stable order."""
    out: dict[str, object] = {k: settings[k] for k in KEYS if k in settings}
    env = settings.get("env")
    if isinstance(env, dict):
        kept = {k: env[k] for k in ENV_KEYS if k in env}
        if kept:
            out["env"] = kept
    return out


def main(argv: list[str]) -> int:
    """Write the portable settings to the path in *argv*."""
    source = Path.home() / ".claude" / "settings.json"
    target = Path(argv[1])
    data = portable(json.loads(source.read_text()))
    target.write_text(json.dumps(data, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
