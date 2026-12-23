"""The scheduled billing job on a build with no billing pass."""

from __future__ import annotations

import subprocess
import sys


def test_the_job_fails_and_says_this_build_has_no_billing_pass() -> None:
    """`python -m ge_worker.billing_job`, the job's command, exits non-zero with why."""
    done = subprocess.run(
        [sys.executable, "-m", "ge_worker.billing_job"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 1
    assert "this build has no billing pass" in done.stderr
