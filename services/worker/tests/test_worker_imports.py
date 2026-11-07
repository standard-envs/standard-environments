"""The worker's import footprint stays small enough for its restart memory budget."""

from __future__ import annotations

import subprocess
import sys

#: Heavy libraries the worker loads on first use, never at import (about 150 MiB).
DEFERRED = ("litellm", "openai")


def test_worker_main_leaves_the_pricing_libraries_unloaded() -> None:
    """Importing the worker loads LiteLLM and OpenAI only when a price is asked for."""
    probe = (
        "import sys, ge_worker.main; "
        f"print(sorted(m for m in sys.modules if m.split('.')[0] in {DEFERRED!r}))"
    )
    loaded = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert loaded == "[]"
