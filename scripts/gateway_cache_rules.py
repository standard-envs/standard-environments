#!/usr/bin/env python3
"""Write the gateway hook's cache rules file from the provider upstream registry.
Run it after a `ProviderUpstream` row's cache marker fields or
`one_system_message` change."""

from __future__ import annotations

import json
from pathlib import Path

from ge_cli_core.models.provider_upstreams import gateway_cache_rules

RULES_FILE = (
    Path(__file__).resolve().parents[1]
    / "infra"
    / "litellm"
    / "callbacks"
    / "ge_cache_rules.json"
)


def main() -> None:
    """Replace the rules file with the registry's current rules."""
    text = json.dumps(gateway_cache_rules(), indent=2, sort_keys=True)
    RULES_FILE.write_text(text + "\n", encoding="utf-8")
    print(f"wrote {RULES_FILE.relative_to(RULES_FILE.parents[3])}")


if __name__ == "__main__":
    main()
