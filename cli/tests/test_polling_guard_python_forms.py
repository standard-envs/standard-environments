"""Verify additional Python polling hints and embedded shell handoff."""

from collections import Counter

import pytest

from scripts.polling_guard.common import Site
from scripts.polling_guard.python import scan_python


@pytest.mark.parametrize(
    "source,count",
    [
        ("loop.call_later(5, finish)\n", 0),
        ("threading.Timer(5, finish).start()\n", 0),
        ("while running:\n loop.call_at(5, finish)\n", 1),
        ("schedule = loop.call_later\nwhile running:\n schedule(5, finish)\n", 1),
        ("def tick():\n loop.call_later(5, tick)\n", 1),
        ("def tick():\n loop.call_later(5, callback=tick)\n", 1),
        (
            "class Watch:\n @staticmethod\n def tick():\n"
            "  loop.call_later(5, Watch.tick)\n",
            1,
        ),
        ("class Watch:\n def tick(self):\n  threading.Timer(5, self.tick)\n", 1),
        ("class Watch:\n def tick(self):\n  loop.call_later(5, other.tick)\n", 0),
        ("while running:\n def once():\n  loop.call_later(5, finish)\n", 0),
    ],
)
def test_scheduled_callbacks_require_recurrence(source: str, count: int) -> None:
    """Leave one-shot and deferred callbacks outside the recurring hint."""
    sites = scan_python("scripts/example.py", source).sites
    assert (
        sum(n for site, n in sites.items() if site.kind == "scheduled-callback")
        == count
    )


@pytest.mark.parametrize(
    "args,count",
    [
        ("signal.ITIMER_REAL, 5", 0),
        ("signal.ITIMER_REAL, 5, 2", 1),
        ("signal.ITIMER_REAL, 5, 0", 0),
        ("signal.ITIMER_REAL, 0, 2", 0),
        ("signal.ITIMER_REAL, 5, interval=delay", 1),
    ],
)
def test_signal_timers_require_an_armed_interval(args: str, count: int) -> None:
    """Zero seconds or interval disables a recurring signal timer."""
    source = f"import signal\ntimer = signal.setitimer\ntimer({args})\n"
    assert sum(scan_python("scripts/example.py", source).sites.values()) == count


@pytest.mark.parametrize(
    "name",
    ["Sweep", "ScheduleIntervalSpec", "ScheduleSpec", "CronTrigger", "IntervalTrigger"],
)
def test_schedule_constructors_are_candidates(name: str) -> None:
    """Retain the literal schedule label as part of its owner."""
    sites = scan_python("scripts/example.py", f'{name}("refresh")\n').sites
    assert sites == Counter(
        {Site("scripts/example.py", "<module>[refresh]", "schedule"): 1}
    )


def test_configuration_writes_and_inert_text() -> None:
    """Count settings in assignment and mapping syntax, not display text."""
    source = (
        'HELP = "WATCHFILES_FORCE_POLLING=true"\n'
        'WATCHFILES_FORCE_POLLING = "disabled"\n'
        "WATCHFILES_FORCE_POLLING = dynamic\n"
        'os.environ["ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS"] = "0"\n'
        'settings = {"ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS": "5"}\n'
        'dict(WATCHFILES_FORCE_POLLING="true")\n'
        "from os import environ as env\n"
        'env.setdefault("WATCHFILES_FORCE_POLLING", "true")\n'
        'env.update(WATCHFILES_FORCE_POLLING="false")\n'
    )
    sites = scan_python("scripts/example.py", source).sites
    assert sites == Counter(
        {
            Site("scripts/example.py", "WATCHFILES_FORCE_POLLING", "polling-config"): 3,
            Site(
                "scripts/example.py",
                "ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS",
                "polling-config",
            ): 1,
            Site(
                "scripts/example.py",
                "ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS",
                "polling-config",
            ): 1,
        }
    )


def test_shell_literals_exclude_docstrings_and_include_fstring_expressions() -> None:
    """Retain command shapes and visit evaluated expressions once."""
    source = (
        '"""module example"""\n'
        'class Example:\n """class example"""\n'
        ' def launch(self):\n  """function example"""\n'
        "  for item in items:\n"
        '   command = f"while true; do sleep {time.sleep(1)}; done"\n'
        '  return "echo done"\n'
    )
    result = scan_python("scripts/example.py", source)
    assert result.shell_literals == (
        ("Example.launch", "while true; do sleep __GE_DYNAMIC__; done"),
        ("Example.launch", "echo done"),
    )
    assert result.sites == Counter(
        {Site("scripts/example.py", "Example.launch", "loop-sleep"): 1}
    )


@pytest.mark.parametrize(
    "call,count",
    [
        ("await asyncio.sleep(0)", 0),
        ("await asyncio.sleep(delay=0)", 0),
        ("time.sleep(0)", 0),
        ("await asyncio.sleep(1)", 1),
    ],
)
def test_zero_delay_sleep_in_a_loop_is_a_yield(call: str, count: int) -> None:
    """A zero-delay sleep yields to other tasks; it does not wait to reread state."""
    source = (
        "import asyncio\nimport time\n\n\nasync def page():\n"
        f"    while True:\n        {call}\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == count
