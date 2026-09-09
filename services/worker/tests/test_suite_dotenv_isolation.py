"""The suite must not inherit a parent checkout's .env through litellm's import."""

import os
import subprocess
import sys


def _probe(tmp_path, environment: dict[str, str]) -> str:
    (tmp_path / ".env").write_text("GE_LEAK_PROBE=1\n")
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import litellm, os; print(int('GE_LEAK_PROBE' in os.environ))",
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def test_the_suite_environment_keeps_litellm_from_loading_a_parent_dotenv(tmp_path):
    inherited = {k: v for k, v in os.environ.items() if k != "GE_LEAK_PROBE"}
    assert _probe(tmp_path, inherited) == "0"
    # The same import without the guard is exactly the leak the root conftest closes.
    unguarded = {k: v for k, v in inherited.items() if k != "LITELLM_MODE"}
    assert _probe(tmp_path, unguarded) == "1"
