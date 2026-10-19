"""The shared process log format, and a later call that changes its level."""

import subprocess
import sys


def test_a_second_call_applies_its_level() -> None:
    """The early INFO install, then the configured DEBUG level, both take effect."""
    code = (
        "import logging\n"
        "from ge_core.process_logging import configure_process_logging\n"
        "configure_process_logging()\n"
        "configure_process_logging('DEBUG')\n"
        "logging.getLogger('ge.x').debug('fine detail')\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )

    [line] = completed.stderr.splitlines()
    assert line.split()[2:] == ["DEBUG", "[ge.x]", "fine", "detail"]
