"""Verify the Python-only polling scanner and its execution scopes."""

from collections import Counter

import pytest

from scripts import polling_policy as policy
from scripts.polling_guard.python import scan_python


@pytest.mark.parametrize(
    "source,kind,count",
    [
        (
            "async def poll():\n while True:\n  await asyncio.sleep(1)\n",
            "loop-sleep",
            1,
        ),
        (
            "from asyncio import sleep as pause\n"
            "async def poll():\n for _ in range(3):\n  await pause(1)\n",
            "loop-sleep",
            1,
        ),
        (
            "async def poll():\n while True:\n"
            "  await asyncio.wait_for(stop.wait(), 5)\n",
            "loop-timeout",
            1,
        ),
        ("def poll():\n while not stop.wait(5):\n  read()\n", "loop-timeout", 1),
        (
            "def schedules():\n"
            " return [Sweep('a', period, 'read'), Sweep('b', period, 'read')]\n",
            "schedule",
            2,
        ),
    ],
)
def test_python_wait_candidates(source: str, kind: str, count: int) -> None:
    """Count syntax candidates even when a bounded loop might be a valid retry."""
    sites = policy.scan_source("services/api/src/example.py", source)
    assert sum(value for site, value in sites.items() if site.kind == kind) == count


@pytest.mark.parametrize(
    "source",
    [
        "async def wait():\n await asyncio.wait_for(queue.get(), 5)\n",
        "async def wait():\n while True:\n  await queue.get()\n",
        "async def wait():\n for item in work:\n"
        "  await asyncio.wait(tasks, return_when=FIRST_COMPLETED)\n",
        "async def wait():\n while True:\n  await asyncio.wait(tasks, timeout=None)\n",
        "def wait():\n while True:\n  stop.wait(None)\n",
        "async def wait():\n while True:\n  await asyncio.wait_for(task, None)\n",
        "def build():\n for _ in work:\n  def later():\n   time.sleep(1)\n",
    ],
)
def test_one_shot_and_blocking_waits_are_not_periodic(source: str) -> None:
    """A deadline, indefinite event wait or declaration inside a loop is not a poll."""
    assert not policy.scan_source("services/api/src/example.py", source)


@pytest.mark.parametrize(
    "body,count",
    [
        ("async def poll():\n while True:\n  await pause(1)\n", 1),
        ("async def poll(pause):\n while True:\n  await pause(1)\n", 0),
        ("async def poll():\n pause = other\n while True:\n  await pause(1)\n", 0),
        (
            "def outer(pause):\n async def poll():\n  while True:\n   await pause(1)\n",
            0,
        ),
        (
            "async def poll():\n from asyncio import sleep as pause\n"
            " while True:\n  await pause(1)\n",
            1,
        ),
    ],
)
def test_later_module_timing_import_respects_function_bindings(body, count):
    """Later module imports resolve unless a local binding shadows them."""
    source = body + "from asyncio import sleep as pause\n"
    assert (
        sum(policy.scan_source("services/api/src/example.py", source).values()) == count
    )


def test_later_module_import_does_not_apply_to_function_defaults():
    """Function defaults execute at definition, before a later module import."""
    source = (
        "for item in items:\n def make(delay=pause(1)):\n  pass\n"
        "from asyncio import sleep as pause\n"
    )
    assert not policy.scan_source("services/api/src/example.py", source)


@pytest.mark.parametrize(
    "block",
    [
        "if enabled:\n from time import sleep as pause\n",
        "try:\n from time import sleep as pause\nexcept ImportError:\n pass\n",
    ],
)
def test_deferred_functions_resolve_module_imports_inside_blocks(block):
    """Module imports in control-flow blocks are available when a function runs."""
    source = "def poll():\n while True:\n  pause(1)\n" + block
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


def test_reassignment_replaces_a_module_timing_alias():
    """A later module assignment changes a deferred function lookup."""
    source = (
        "from time import sleep as pause\n"
        "def poll():\n while True:\n  pause(1)\n"
        "pause = print\n"
    )
    assert not policy.scan_source("scripts/example.py", source)


def test_function_declaration_replaces_timing_alias():
    """A function declaration rebinds an earlier imported name."""
    source = (
        "from time import sleep as pause\ndef pause(value):\n pass\n"
        "def poll():\n while True:\n  pause(1)\n"
    )
    assert not policy.scan_source("scripts/example.py", source)


def test_try_handler_can_keep_an_import_from_a_body_prefix():
    """A handler may run after an import and before a later rebind."""
    source = (
        "try:\n from time import sleep as pause\n operation()\n pause = print\n"
        "except Exception:\n pass\ndef poll():\n while True:\n  pause(1)\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


def test_try_handler_scans_imported_prefix_alias():
    """An exception handler sees imports completed before the exception."""
    source = (
        "try:\n from time import sleep as pause\n operation()\n"
        "except Exception:\n while True:\n  pause(1)\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


def test_function_handler_scans_imported_prefix_alias():
    """A function handler also sees an import completed before failure."""
    source = (
        "def poll():\n try:\n  from time import sleep as pause\n  operation()\n"
        " except Exception:\n  while True:\n   pause(1)\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


@pytest.mark.parametrize("keyword", ["with", "async with"])
def test_context_manager_target_shadows_import(keyword):
    """A context target is bound before its body runs."""
    source = (
        "from time import sleep as pause\nasync def poll():\n"
        " from time import sleep as pause\n while True:\n"
        f"  {keyword} callback() as pause:\n   pause(1)\n"
    )
    assert not policy.scan_source("scripts/example.py", source)


@pytest.mark.parametrize("keyword", ["with", "async with"])
def test_context_target_rebinds_alias_before_deferred_function(keyword):
    """A context target remains rebound when a later closure runs."""
    source = (
        "async def outer():\n from time import sleep as pause\n"
        f" {keyword} manager() as pause:\n  pass\n"
        " def poll():\n  while True:\n   pause(1)\n"
    )
    assert not policy.scan_source("scripts/example.py", source)


@pytest.mark.parametrize(
    "binding",
    ["import time\npause = time.sleep\n", "from asyncio import sleep\npause = sleep\n"],
)
def test_direct_assignment_preserves_timing_primitive(binding):
    """A direct alias to a known timing primitive remains a candidate."""
    source = binding + "def poll():\n while True:\n  pause(1)\n"
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


def test_direct_assignment_of_non_timer_stays_non_timing():
    """Ordinary callback aliases are not promoted to timer aliases."""
    source = "pause = print\ndef poll():\n while True:\n  pause(1)\n"
    assert not policy.scan_source("scripts/example.py", source)


@pytest.mark.parametrize("loop", ["for item in items:", "while ready():"])
def test_break_can_skip_loop_else_rebinding(loop):
    """A break preserves the imported alias when else does not execute."""
    source = (
        "from time import sleep as pause\n"
        + loop
        + "\n break\nelse:\n pause = print\ndef poll():\n while True:\n  pause(1)\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


def test_branch_sleep_is_not_hidden_by_other_timing_import():
    """A possible sleep stays visible beside a different timer alias."""
    source = (
        "if enabled:\n from asyncio import wait as pause\n"
        "else:\n from time import sleep as pause\n"
        "def poll():\n while True:\n  pause(1)\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


def test_unguarded_wildcard_match_has_no_no_match_path():
    """An exhaustive wildcard always replaces the prior alias."""
    source = (
        "from time import sleep as pause\nmatch value:\n"
        " case _:\n  pause = print\ndef poll():\n while True:\n  pause(1)\n"
    )
    assert not policy.scan_source("scripts/example.py", source)


def test_guarded_wildcard_can_leave_the_timer_unchanged():
    """A guarded wildcard can fail and leave the incoming alias intact."""
    source = (
        "from time import sleep as pause\nmatch value:\n"
        " case _ if enabled:\n  pause = print\n"
        "def poll():\n while True:\n  pause(1)\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


def test_loop_else_rebinding_without_break_replaces_timer():
    """An else block runs when the loop has no direct break."""
    source = (
        "from time import sleep as pause\nfor item in items:\n pass\n"
        "else:\n pause = print\ndef poll():\n while True:\n  pause(1)\n"
    )
    assert not policy.scan_source("scripts/example.py", source)


def test_try_without_timing_import_stays_non_timing():
    """Exception alternatives do not create a timing alias by themselves."""
    source = (
        "try:\n pause = print\n operation()\nexcept Exception:\n pass\n"
        "def poll():\n while True:\n  pause(1)\n"
    )
    assert not policy.scan_source("scripts/example.py", source)


def test_annotated_reassignment_replaces_a_timing_alias():
    """A value-bearing annotated assignment replaces the imported timer."""
    source = (
        "from time import sleep as pause\n"
        "pause: object = print\n"
        "def poll():\n while True:\n  pause(1)\n"
    )
    assert not policy.scan_source("scripts/example.py", source)


def test_annotated_assignment_preserves_timing_alias():
    """A value-bearing annotation can bind a known timer."""
    source = (
        "import time\npause: object = time.sleep\n"
        "def poll():\n while True:\n  pause(1)\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


def test_exception_group_keeps_no_exception_alias():
    """An except-star fallback does not erase the no-exception path."""
    source = (
        "from time import sleep as pause\ntry:\n operation()\n"
        "except* Exception:\n pause = print\n"
        "def poll():\n while True:\n  pause(1)\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


def test_temporal_wait_condition_counts_only_timed_loop_waits():
    """A Temporal deadline recurs; an indefinite condition wait does not."""
    source = (
        "from temporalio import workflow\nasync def poll():\n while True:\n"
        "  await workflow.wait_condition(ready, timeout=5)\n"
        "  await workflow.wait_condition(ready)\n"
        "  await workflow.wait_condition(ready, timeout=None)\n"
    )
    sites = policy.scan_source("scripts/example.py", source)
    assert sum(sites.values()) == 1
    assert next(iter(sites)).kind == "loop-timeout"


def test_direct_scheduler_alias_counts_recurring_callback():
    """An assigned scheduler retains its callback timer behavior."""
    source = "schedule = loop.call_later\nwhile True:\n schedule(5, callback)\n"
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


def test_direct_scheduler_alias_keeps_one_shot_callback_unclassified():
    """Assigning a scheduler does not itself make a callback recurrent."""
    source = "schedule = loop.call_later\nschedule(5, callback)\n"
    assert not policy.scan_source("scripts/example.py", source)


def test_nested_definition_default_can_call_current_owner():
    """A nested default executes on each recursive outer invocation."""
    source = "def poll():\n time.sleep(1)\n def later(value=poll()):\n  pass\n"
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


def test_nested_deferred_body_does_not_make_outer_recursive():
    """A nested function body is not executed by defining the function."""
    source = "def poll():\n time.sleep(1)\n def later():\n  poll()\n"
    assert not policy.scan_source("scripts/example.py", source)


@pytest.mark.parametrize("loop", ["for item in callbacks:", "while enabled:"])
def test_zero_iteration_loop_preserves_possible_prior_alias(loop):
    """A loop body may not execute before a deferred lookup."""
    source = (
        "from time import sleep as pause\n"
        f"{loop}\n pause = print\n"
        "def poll():\n while True:\n  pause(1)\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


def test_import_inside_loop_can_reach_following_poll():
    """An executed loop can make a timing import available afterward."""
    source = (
        "for item in items:\n from time import sleep as pause\nwhile True:\n pause(1)\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


@pytest.mark.parametrize("pattern", ["pause", "[pause]", "{'key': pause}", "[*pause]"])
def test_match_capture_shadows_import_inside_function(pattern):
    """Pattern captures bind function-local names rather than module imports."""
    source = (
        "from time import sleep as pause\n"
        f"def poll(value):\n match value:\n  case {pattern}:\n   pass\n"
        " while True:\n  pause(1)\n"
    )
    assert not policy.scan_source("scripts/example.py", source)


def test_match_cases_preserve_possible_timing_imports():
    """Exclusive match cases retain a timer from any viable branch."""
    source = (
        "def poll(value):\n match value:\n"
        "  case 1:\n   from time import sleep as pause\n"
        "  case _:\n   pause = print\n"
        " while True:\n  pause(1)\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


def test_immediately_called_lambda_inherits_enclosing_loop():
    """Only an immediately invoked lambda runs in the surrounding loop."""
    source = "for item in items:\n (lambda: time.sleep(1))()\n"
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


@pytest.mark.parametrize("target", ["callbacks[pause]", "callbacks.attribute"])
def test_assignment_target_reads_do_not_rebind_timing_alias(target):
    """Subscript and attribute targets do not bind names used to address them."""
    source = (
        "from time import sleep as pause\n"
        f"{target} = handler\n"
        "def poll():\n while True:\n  pause(1)\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


def test_assignment_value_runs_before_timing_alias_is_rebound():
    """A recurring right-hand side uses the alias before assignment."""
    source = (
        "from time import sleep as pause\nwhile True:\n"
        " pause = (pause(1) or time.sleep)\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


@pytest.mark.parametrize("name", ["pause", "sleep"])
def test_loop_target_shadows_timing_import_in_body(name):
    """For targets replace timing aliases inside the repeated body."""
    source = f"from time import sleep as {name}\nfor {name} in callbacks:\n {name}(1)\n"
    assert not policy.scan_source("scripts/example.py", source)


@pytest.mark.parametrize("environment", ["os.environ", "env"])
def test_environ_setdefault_detects_enabled_configuration(environment):
    """Environment setdefault writes are configuration candidates."""
    source = (
        "from os import environ as env\n"
        f'{environment}.setdefault("WATCHFILES_FORCE_POLLING", "true")\n'
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


def test_nested_function_sees_later_enclosing_import():
    """A deferred closure resolves its enclosing import when called."""
    source = (
        "def outer():\n"
        " def poll():\n  while True:\n   pause(1)\n"
        " from time import sleep as pause\n return poll\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


@pytest.mark.parametrize(
    "branch",
    [
        "if enabled:\n from time import sleep as pause\nelse:\n pause = print\n",
        "try:\n from time import sleep as pause\nexcept ImportError:\n pause = print\n",
    ],
)
def test_deferred_function_keeps_possible_timing_import_across_branches(branch):
    """A non-timing fallback does not erase an alternate timing import."""
    source = branch + "def poll():\n while True:\n  pause(1)\n"
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


@pytest.mark.parametrize(
    "branch,count",
    [
        (
            "if enabled:\n  from time import sleep as pause\n"
            " else:\n  from builtins import print as pause\n",
            1,
        ),
        (
            "try:\n  from time import sleep as pause\n"
            " except ImportError:\n  from builtins import print as pause\n",
            1,
        ),
        (
            "if enabled:\n  from builtins import print as pause\n"
            " else:\n  pause = print\n",
            0,
        ),
    ],
)
def test_function_scan_retains_possible_timing_import_across_branches(branch, count):
    """An alternative fallback cannot erase a possible in-function timer."""
    source = "def poll():\n " + branch + " while True:\n  pause(1)\n"
    assert sum(policy.scan_source("scripts/example.py", source).values()) == count


def test_nested_class_method_ignores_all_class_aliases():
    """Methods do not capture names from either enclosing class body."""
    source = (
        "from time import sleep as pause\n"
        "class Outer:\n from builtins import print as pause\n"
        " class Inner:\n  def poll(self):\n   while True:\n    pause(1)\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


@pytest.mark.parametrize(
    "args,count", [("pending", 0), ("pending, 5", 1), ("pending, timeout=5", 1)]
)
def test_futures_wait_timeout_position(args, count):
    """The futures collection is not itself a timeout."""
    source = (
        "from concurrent.futures import wait as until\n"
        f"def poll():\n while True:\n  until({args})\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == count


@pytest.mark.parametrize(
    "prefix",
    ["import concurrent.futures\n", "def outer():\n import concurrent.futures\n"],
)
def test_unaliased_dotted_import_resolves_top_level_binding(prefix):
    """Unaliased dotted imports bind their top-level package only."""
    indent = " " if prefix.startswith("def outer") else ""
    source = prefix + (
        f"{indent}def poll():\n{indent} while True:\n"
        f"{indent}  concurrent.futures.wait(pending)\n"
    )
    assert not policy.scan_source("scripts/example.py", source)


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
def test_setitimer_only_counts_recurring_armed_timers(args, count):
    """A nonzero recurring interval matters only for an armed timer."""
    source = f"import signal\nsignal.setitimer({args})\n"
    assert sum(policy.scan_source("scripts/example.py", source).values()) == count


def test_python_docstrings_are_not_embedded_commands():
    """Usage text in module, class and function docstrings is not shell execution."""
    source = (
        '"""while true; do sleep 5; done"""\n'
        'class Example:\n """while true; do sleep 5; done"""\n'
        ' def run(self):\n  """while true; do sleep 5; done"""\n'
    )
    assert not policy.scan_source("services/api/src/example.py", source)


@pytest.mark.parametrize("api,keyword", [("timeout", "delay"), ("timeout_at", "when")])
@pytest.mark.parametrize("value,count", [("5", 1), ("None", 0)])
def test_asyncio_timeout_keyword_names(api, keyword, value, count):
    """Use each timing API's real keyword while preserving None as indefinite."""
    source = (
        "async def run():\n while True:\n"
        f"  async with asyncio.{api}({keyword}={value}):\n"
        "   await read()\n"
    )
    sites = policy.scan_source("services/api/src/example.py", source)
    assert sum(n for site, n in sites.items() if site.kind == "loop-timeout") == count


@pytest.mark.parametrize(
    "source,count",
    [
        (
            "for item in items:\n callbacks.append(lambda: time.sleep(1))\n",
            0,
        ),
        (
            "for item in items:\n"
            " callbacks.append(lambda delay=time.sleep(1): delay)\n",
            1,
        ),
        (
            "for item in items:\n"
            " callbacks.append(lambda: [time.sleep(1) for _ in items])\n",
            1,
        ),
    ],
)
def test_lambda_body_has_its_own_loop_scope(source, count):
    """Lambda defaults keep their defining scope; body comprehensions add loops."""
    sites = policy.scan_source("services/api/src/example.py", source)
    assert (
        sum(value for site, value in sites.items() if site.kind == "loop-sleep")
        == count
    )


@pytest.mark.parametrize(
    "expression,kind",
    [
        ("[await asyncio.sleep(1) for item in items]", "loop-sleep"),
        ("{await asyncio.sleep(1) for item in items}", "loop-sleep"),
        ("(await asyncio.sleep(1) for item in items)", "loop-sleep"),
        (
            "{item: await asyncio.wait_for(read(item), 5) for item in items}",
            "loop-timeout",
        ),
        (
            "[item for item in items if await asyncio.wait_for(ready(item), 5)]",
            "loop-timeout",
        ),
    ],
)
def test_comprehension_bodies_count_repeated_waits(expression, kind):
    """Native comprehension bodies and filters are bounded loop contexts."""
    sites = policy.scan_source(
        "services/api/src/example.py", f"async def run():\n return {expression}\n"
    )
    assert sum(count for site, count in sites.items() if site.kind == kind) == 1


def test_comprehension_outer_iterable_deadline_is_one_shot():
    """Fetching a comprehension's outer iterable once is not a repeated wait."""
    source = (
        "async def run():\n return [item for item in "
        "await asyncio.wait_for(read_items(), 5)]\n"
    )
    assert not policy.scan_source("services/api/src/example.py", source)


@pytest.mark.parametrize(
    "body,count",
    [
        ("for item in await asyncio.wait_for(read_items(), 5):\n  consume(item)", 0),
        ("for item in items:\n  consume(item)\n else:\n  await asyncio.sleep(1)", 0),
        ("while pending():\n  consume()\n else:\n  await asyncio.sleep(1)", 0),
        ("for item in items:\n  await asyncio.sleep(1)", 1),
        ("while await asyncio.wait_for(pending(), 5):\n  consume()", 1),
        ("for item in items:\n  def later(delay=time.sleep(1)):\n   pass", 1),
        ("for item in items:\n  async def later(*, delay=time.sleep(1)):\n   pass", 1),
        ("for item in items:\n  def later():\n   time.sleep(1)", 0),
        (
            "for outer in items:\n"
            "  for item in await asyncio.wait_for(read_items(), 5):\n   pass",
            1,
        ),
    ],
)
def test_python_definition_and_loop_execution_scopes(body, count):
    """Definition defaults repeat in an outer loop; iterable and else run once."""
    sites = policy.scan_source("scripts/example.py", f"async def run():\n {body}\n")
    assert sum(sites.values()) == count


def test_python_docstring_settings_are_not_configuration():
    """Exclude docstring examples while retaining settings outside docstrings."""
    source = (
        '"""é WATCHFILES_FORCE_POLLING=true"""\n'
        'class C:\n """WATCHFILES_FORCE_POLLING=true"""\n'
        ' def run(self):\n  """WATCHFILES_FORCE_POLLING=true"""\n'
        "WATCHFILES_FORCE_POLLING = True\n"
    )
    assert policy.scan_source("scripts/example.py", source) == Counter(
        {
            policy.Site(
                "scripts/example.py", "WATCHFILES_FORCE_POLLING", "polling-config"
            ): 1
        }
    )


def test_python_class_evaluation_inherits_loop_scope():
    """Class creation repeats in a loop; method bodies execute later."""
    source = (
        "for item in items:\n"
        " @decorate(time.sleep(1))\n"
        " class C(base(time.sleep(1))):\n"
        "  time.sleep(1)\n"
        "  def later(self):\n   time.sleep(1)\n"
    )
    sites = policy.scan_source("scripts/example.py", source)
    assert sum(sites.values()) == 3
    assert all(site.kind == "loop-sleep" for site in sites)


def test_class_decorator_uses_enclosing_scope_before_class_body():
    """Class decorators execute before the class body rebinds its aliases."""
    source = (
        "from time import sleep as pause\n"
        "for item in items:\n @decorate(pause(1))\n"
        " class C:\n  pause = print\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


def test_class_import_does_not_override_enclosing_timing_alias():
    """Class-local imports do not change later module or function lookups."""
    source = (
        "from time import sleep as pause\n"
        "class Local:\n from builtins import print as pause\n"
        " def method(self):\n  while True:\n   pause(1)\n"
        "def poll():\n while True:\n  pause(1)\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 2


@pytest.mark.parametrize(
    "expression,count",
    [
        ("[pause(x) for pause in callbacks]", 0),
        ("[pause(x) for x in callbacks]", 1),
        ("[pause(x) for x in callbacks for pause in x]", 0),
        ("[x for x in callbacks for pause in pause(1)]", 1),
    ],
)
def test_comprehension_targets_shadow_aliases_after_their_iterable(expression, count):
    """Each target takes effect after its iterable and only inside the comprehension."""
    source = (
        "from time import sleep as pause\n"
        f"{expression}\n"
        "for item in items:\n pause(1)\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == count + 1


def test_comprehension_can_shadow_an_unaliased_sleep():
    """A callback named sleep is local to the comprehension."""
    source = (
        "from time import sleep\n"
        "[sleep(x) for sleep in callbacks]\n"
        "for item in items:\n sleep(1)\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


def test_configuration_keywords_are_inventory_candidates():
    """Keyword-based environment mappings count enabled settings only."""
    source = (
        'dict(WATCHFILES_FORCE_POLLING="true")\n'
        'dict(WATCHFILES_FORCE_POLLING="false")\n'
        'dict(ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS="5")\n'
    )
    sites = policy.scan_source("scripts/example.py", source)
    assert sum(sites.values()) == 2
    assert all(site.kind == "polling-config" for site in sites)


@pytest.mark.parametrize("value", ["False", '"disable"', '"disabled"'])
def test_watchfiles_false_values_do_not_enable_polling(value):
    """Watchfiles disables forced polling for false, disable and disabled."""
    assert not policy.scan_source(
        "scripts/example.py", f"WATCHFILES_FORCE_POLLING = {value}\n"
    )


@pytest.mark.parametrize("value", ['"0"', '"no"'])
def test_watchfiles_other_nonempty_values_enable_polling(value):
    """Watchfiles treats zero and no as nonempty enabling values."""
    assert (
        sum(
            policy.scan_source(
                "scripts/example.py", f"WATCHFILES_FORCE_POLLING = {value}\n"
            ).values()
        )
        == 1
    )


def test_zero_auth_interval_is_due_now():
    """Zero is a valid immediate Zero interval rather than a disabled flag."""
    sites = policy.scan_source(
        "scripts/example.py", "ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS = 0\n"
    )
    assert sum(sites.values()) == 1


@pytest.mark.parametrize("value", ["false", "disable", "disabled", "0", "no", "true"])
def test_watchfiles_values_match_installed_dependency(value, monkeypatch):
    """The inventory agrees with installed watchfiles environment handling."""
    from watchfiles.main import _default_force_polling

    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", value)
    source = f"WATCHFILES_FORCE_POLLING = {value!r}\n"
    assert bool(
        policy.scan_source("scripts/example.py", source)
    ) is _default_force_polling(None)


@pytest.mark.parametrize("platform_default", [False, True])
def test_empty_watchfiles_setting_keeps_platform_dependent_candidate(
    platform_default, monkeypatch
):
    """An empty setting defers to the platform, so it cannot be ruled out."""
    import importlib

    watchfiles = importlib.import_module("watchfiles.main")
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", "")
    monkeypatch.setattr(watchfiles, "_auto_force_polling", lambda: platform_default)
    assert watchfiles._default_force_polling(None) is platform_default
    assert policy.scan_source("scripts/example.py", 'WATCHFILES_FORCE_POLLING = ""\n')


@pytest.mark.parametrize(
    "source,count",
    [
        (
            "async def poll():\n await asyncio.sleep(5)\n"
            " asyncio.create_task(poll())\n",
            1,
        ),
        (
            "async def poll():\n await asyncio.sleep(5)\n"
            " asyncio.create_task(other())\n",
            0,
        ),
        ("class Watch:\n def tick(self):\n  loop.call_later(5, self.tick)\n", 1),
        ("class Watch:\n def tick(self):\n  loop.call_later(5, other.tick)\n", 0),
        (
            "class Watch:\n @staticmethod\n def tick():\n"
            "  loop.call_later(5, Watch.tick)\n",
            1,
        ),
        ("class Watch:\n def tick(this):\n  loop.call_later(5, this.tick)\n", 1),
        ("def poll(poll):\n time.sleep(1)\n poll()\n", 0),
        ("def poll():\n time.sleep(1)\n poll()\n", 1),
        ("class Watch:\n def tick(self):\n  time.sleep(1)\n  self.tick()\n", 1),
        (
            "class Watch:\n @classmethod\n def tick(cls):\n"
            "  time.sleep(1)\n  cls.tick()\n",
            1,
        ),
        ("class Watch:\n def tick(self):\n  time.sleep(1)\n  other.tick()\n", 0),
        (
            "class Watch:\n @staticmethod\n def tick():\n"
            "  time.sleep(1)\n  Watch.tick()\n",
            1,
        ),
    ],
)
def test_direct_rescheduling_matches_the_current_owner(source, count):
    """Only direct self-scheduling makes a one-shot timer recurrent."""
    assert sum(policy.scan_source("scripts/example.py", source).values()) == count


def test_embedded_fstring_keeps_its_static_shell_shape_and_visits_expression():
    """Collect one command shape while scanning executed interpolation expressions."""
    source = (
        "for item in items:\n command = f'while true; do sleep {time.sleep(1)}; done'\n"
    )
    scan = scan_python("scripts/example.py", source)
    assert scan.shell_literals == (
        ("<module>", "while true; do sleep __GE_DYNAMIC__; done"),
    )
    assert sum(scan.sites.values()) == 1
    assert next(iter(scan.sites)).kind == "loop-sleep"


def test_python_display_strings_do_not_enable_settings():
    """Display text is inert while assignments and environment mappings count."""
    source = (
        'HELP = "Set WATCHFILES_FORCE_POLLING=true only for debugging"\n'
        'example = "WATCHFILES_FORCE_POLLING=true"\n'
        "WATCHFILES_FORCE_POLLING = True\n"
        'os.environ["ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS"] = "5"\n'
        'settings = {"ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS": "5"}\n'
    )
    sites = policy.scan_source("scripts/example.py", source)
    assert sum(sites.values()) == 3


@pytest.mark.parametrize(
    "source,count",
    [
        (
            "from asyncio import sleep as pause\n"
            "(lambda pause: [pause() for _ in items])(callback)\n",
            0,
        ),
        (
            "from asyncio import sleep as pause\n"
            "(lambda other: [pause(1) for _ in items])(callback)\n",
            1,
        ),
        (
            "from asyncio import sleep as pause\n"
            "(lambda pause=[pause(1) for _ in items]: None)()\n",
            1,
        ),
    ],
)
def test_lambda_parameters_shadow_timing_aliases_but_defaults_do_not(source, count):
    """Parameters shadow imports only in the lambda body, not its defaults."""
    assert sum(policy.scan_source("services/example.py", source).values()) == count


@pytest.mark.parametrize(
    "source,count",
    [
        ("loop.call_later(5, finish)\n", 0),
        ("loop.call_later(5, lambda: finish())\n", 0),
        ("threading.Timer(5, finish).start()\n", 0),
        ("while running:\n loop.call_later(5, finish)\n", 1),
        ("def tick():\n loop.call_later(5, tick)\n", 1),
        ("class Watch:\n def tick(self):\n  loop.call_later(5, self.tick)\n", 1),
        ("while running:\n def once():\n  loop.call_later(5, finish)\n", 0),
    ],
)
def test_python_scheduled_callbacks_require_recurrence(source, count):
    """Count loop and self-rescheduled callbacks, leaving one-shot deadlines alone."""
    sites = policy.scan_source("services/example.py", source)
    assert (
        sum(value for site, value in sites.items() if site.kind == "scheduled-callback")
        == count
    )


def test_embedded_shell_literals_are_collected_but_not_scanned():
    """Keep non-docstring source and owner for the future shell stage."""
    source = (
        '"""while true; do sleep 2; done"""\n'
        'def launch():\n  """while true; do sleep 3; done"""\n'
        "  command = 'while true; do sleep 5; done'\n"
    )
    result = scan_python("services/api/src/example.py", source)
    assert result.sites == Counter()
    assert result.shell_literals == (("launch", "while true; do sleep 5; done"),)


@pytest.mark.parametrize("loop", ["for item in items:", "while ready():"])
def test_break_body_alias_does_not_reach_loop_else(loop):
    """A guaranteed break leaves else reachable only without entering the body."""
    source = (
        "pause = print\n" + loop + "\n from time import sleep as pause\n break\n"
        "else:\n while True:\n  pause(1)\n"
    )
    assert not policy.scan_source("scripts/example.py", source)


@pytest.mark.parametrize("ending", ["pass", "continue"])
def test_loop_else_keeps_entered_fallthrough_alias(ending):
    """A body that can reach else may leave its imported timer visible."""
    source = (
        "pause = print\nfor item in items:\n from time import sleep as pause\n "
        + ending
        + "\nelse:\n while True:\n  pause(1)\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1


def test_conditional_continue_preserves_loop_else_alias():
    """A continuing iteration can later exhaust the loop with its timer alias."""
    source = (
        "pause = print\nfor item in items:\n from time import sleep as pause\n"
        " if ready:\n  continue\n break\nelse:\n while True:\n  pause(1)\n"
    )
    assert sum(policy.scan_source("scripts/example.py", source).values()) == 1
