"""The shared process log format, and a later call that changes its level."""

import re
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


def test_the_api_setup_prints_our_info_lines_and_keeps_libraries_quiet() -> None:
    """The API's setup in a fresh process: our packages at INFO, and not the root."""
    code = (
        "import logging\n"
        "from ge_core.process_logging import configure_api_logging\n"
        "configure_api_logging()\n"
        "for name in ('ge_api.services.x', 'ge_core.adapters.y', 'httpx'):\n"
        "    logging.getLogger(name).info('probe')\n"
        "logging.getLogger('httpx').warning('loud')\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )

    assert [line.split()[2:] for line in completed.stderr.splitlines()] == [
        ["INFO", "[ge_api.services.x]", "probe"],
        ["INFO", "[ge_core.adapters.y]", "probe"],
        ["WARNING", "[httpx]", "loud"],
    ]


def test_the_cpu_line_reaches_a_warning_root_and_counts_the_work() -> None:
    """The API's root stays at WARNING, and the dashboard reads this line from it."""
    code = (
        "import logging, time\n"
        "from ge_core.process_logging import (\n"
        "    configure_process_logging, start_cpu_line,\n"
        ")\n"
        "configure_process_logging(logging.WARNING)\n"
        "stop = start_cpu_line(0.1)\n"
        "end = time.monotonic() + 0.5\n"
        "while time.monotonic() < end:\n"
        "    pass\n"
        "stop.set()\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )

    lines = completed.stderr.splitlines()
    assert lines
    assert all(line.split()[2:4] == ["INFO", "[ge_core.process_cpu]"] for line in lines)
    shares = [float(re.findall(r"process_cpu percent=([0-9.]+)$", s)[0]) for s in lines]
    assert max(shares) > 20
