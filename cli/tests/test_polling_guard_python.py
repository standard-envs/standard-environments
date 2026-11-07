"""Verify the Python-only polling scanner and its execution scopes."""

# Scope regressions stay together; the repository has no per-file line cap.

import pytest

from scripts.polling_guard.common import Site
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
        (
            "async def poll():\n while True:\n  await asyncio.wait(tasks, timeout=5)\n",
            "loop-timeout",
            1,
        ),
        ("def poll():\n while not stop.wait(5):\n  read()\n", "loop-timeout", 1),
    ],
)
def test_python_wait_candidates(source: str, kind: str, count: int) -> None:
    """Count syntax candidates even when a bounded loop might be a valid retry."""
    sites = scan_python("services/api/src/example.py", source).sites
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
    assert not scan_python("services/api/src/example.py", source).sites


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
        sum(scan_python("services/api/src/example.py", source).sites.values()) == count
    )


def test_later_module_import_does_not_apply_to_function_defaults():
    """Function defaults execute at definition, before a later module import."""
    source = (
        "for item in items:\n def make(delay=pause(1)):\n  pass\n"
        "from asyncio import sleep as pause\n"
    )
    assert not scan_python("services/api/src/example.py", source).sites


@pytest.mark.parametrize("prefix", ["def", "async def"])
def test_decorator_binding_applies_to_function_default(prefix):
    """Decorators are evaluated before defaults in the surrounding loop."""
    source = (
        "for item in items:\n @((pause := time.sleep) and decorator)\n"
        f" {prefix} nested(value=pause(1)):\n  pass\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_postponed_function_annotation_is_not_evaluated_in_loop():
    """Postponed annotations do not execute at function definition."""
    source = (
        "from __future__ import annotations\n"
        "for item in items:\n @((pause := time.sleep) and decorator)\n"
        " def nested(value: pause(1)):\n  pass\n"
    )
    assert not scan_python("scripts/example.py", source).sites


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
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_reassignment_replaces_a_module_timing_alias():
    """A later module assignment changes a deferred function lookup."""
    source = (
        "from time import sleep as pause\n"
        "def poll():\n while True:\n  pause(1)\n"
        "pause = print\n"
    )
    assert not scan_python("scripts/example.py", source).sites


def test_function_declaration_replaces_timing_alias():
    """A function declaration rebinds an earlier imported name."""
    source = (
        "from time import sleep as pause\ndef pause(value):\n pass\n"
        "def poll():\n while True:\n  pause(1)\n"
    )
    assert not scan_python("scripts/example.py", source).sites


@pytest.mark.parametrize(
    "binding",
    [
        "sleep = print\n",
        "sleep: object = print\n",
        "def sleep(value):\n pass\n",
        "class sleep:\n pass\n",
    ],
)
def test_module_nontimer_binding_masks_deferred_bare_timer(binding):
    """A known non-timer module binding remains masked in a later function."""
    source = binding + "def poll():\n while ready():\n  sleep(1)\n"
    assert not scan_python("scripts/example.py", source).sites


def test_later_module_timer_import_replaces_nontimer_binding():
    """A later real import replaces a prior module non-timer marker."""
    source = (
        "sleep = print\ndef poll():\n while ready():\n  sleep(1)\n"
        "from time import sleep\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_valued_module_binding_replaces_timer_in_deferred_function():
    """A later direct assignment masks an earlier timing import."""
    source = (
        "from time import sleep\nsleep = print\n"
        "def poll():\n while ready():\n  sleep(1)\n"
    )
    assert not scan_python("scripts/example.py", source).sites


@pytest.mark.parametrize("name", ["sleep", "wait"])
@pytest.mark.parametrize("scope", ["module", "class"])
def test_local_declaration_masks_bare_timer_spelling(name, scope):
    """A local callback declaration does not become a timer by its name."""
    body = f"def {name}(value):\n pass\nwhile ready():\n {name}(1)\n"
    source = (
        body if scope == "module" else "class Watch:\n " + body.replace("\n", "\n ")
    )
    assert not scan_python("scripts/example.py", source).sites


def test_local_timer_import_remains_a_candidate():
    """A real imported timer still produces a syntactic candidate."""
    source = "from time import sleep\nwhile ready():\n sleep(1)\n"
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_try_handler_can_keep_an_import_from_a_body_prefix():
    """A handler may run after an import and before a later rebind."""
    source = (
        "try:\n from time import sleep as pause\n operation()\n pause = print\n"
        "except Exception:\n pass\ndef poll():\n while True:\n  pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_try_handler_scans_imported_prefix_alias():
    """An exception handler sees imports completed before the exception."""
    source = (
        "try:\n from time import sleep as pause\n operation()\n"
        "except Exception:\n while True:\n  pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_function_handler_scans_imported_prefix_alias():
    """A function handler also sees an import completed before failure."""
    source = (
        "def poll():\n try:\n  from time import sleep as pause\n  operation()\n"
        " except Exception:\n  while True:\n   pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


@pytest.mark.parametrize("keyword", ["with", "async with"])
def test_context_manager_target_shadows_import(keyword):
    """A context target is bound before its body runs."""
    source = (
        "from time import sleep as pause\nasync def poll():\n"
        " from time import sleep as pause\n while True:\n"
        f"  {keyword} callback() as pause:\n   pause(1)\n"
    )
    assert not scan_python("scripts/example.py", source).sites


@pytest.mark.parametrize("keyword", ["with", "async with"])
def test_context_target_rebinds_alias_before_deferred_function(keyword):
    """A context target remains rebound when a later closure runs."""
    source = (
        "async def outer():\n from time import sleep as pause\n"
        f" {keyword} manager() as pause:\n  pass\n"
        " def poll():\n  while True:\n   pause(1)\n"
    )
    assert not scan_python("scripts/example.py", source).sites


@pytest.mark.parametrize("declaration", ["def first():", "class First:"])
@pytest.mark.parametrize(
    "timer_import", ["from time import *", "from time import sleep"]
)
def test_context_target_does_not_leak_into_later_declaration(declaration, timer_import):
    """An earlier declaration's context target cannot mask a later timer."""
    source = (
        f"{timer_import}\nfrom contextlib import nullcontext as manager\n"
        f"{declaration}\n with manager() as sleep:\n  pass\n"
        "def poll():\n while ready():\n  sleep(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_context_target_stays_bound_through_its_function():
    """A with target masks a timer inside and after the context block."""
    source = (
        "from time import sleep\nfrom contextlib import nullcontext as manager\n"
        "def poll():\n with manager() as sleep:\n  while ready():\n   sleep(1)\n"
        " while ready():\n  sleep(1)\n"
    )
    assert not scan_python("scripts/example.py", source).sites


def test_context_target_stays_bound_in_nested_function():
    """A nested function retains the parent function's context target."""
    source = (
        "from time import sleep\nfrom contextlib import nullcontext as manager\n"
        "def outer():\n with manager() as sleep:\n  pass\n"
        " def poll():\n  while ready():\n   sleep(1)\n"
    )
    assert not scan_python("scripts/example.py", source).sites


@pytest.mark.parametrize(
    "binding",
    ["import time\npause = time.sleep\n", "from asyncio import sleep\npause = sleep\n"],
)
def test_direct_assignment_preserves_timing_primitive(binding):
    """A direct alias to a known timing primitive remains a candidate."""
    source = binding + "def poll():\n while True:\n  pause(1)\n"
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_direct_assignment_of_non_timer_stays_non_timing():
    """Ordinary callback aliases are not promoted to timer aliases."""
    source = "pause = print\ndef poll():\n while True:\n  pause(1)\n"
    assert not scan_python("scripts/example.py", source).sites


@pytest.mark.parametrize("loop", ["for item in items:", "while ready():"])
def test_break_can_skip_loop_else_rebinding(loop):
    """A break preserves the imported alias when else does not execute."""
    source = (
        "from time import sleep as pause\n"
        + loop
        + "\n break\nelse:\n pause = print\ndef poll():\n while True:\n  pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_branch_sleep_is_not_hidden_by_other_timing_import():
    """A possible sleep stays visible beside a different timer alias."""
    source = (
        "if enabled:\n from asyncio import wait as pause\n"
        "else:\n from time import sleep as pause\n"
        "def poll():\n while True:\n  pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_unguarded_wildcard_match_has_no_no_match_path():
    """An exhaustive wildcard always replaces the prior alias."""
    source = (
        "from time import sleep as pause\nmatch value:\n"
        " case _:\n  pause = print\ndef poll():\n while True:\n  pause(1)\n"
    )
    assert not scan_python("scripts/example.py", source).sites


@pytest.mark.parametrize("pattern", ["sleep", "_ as sleep"])
def test_irrefutable_module_capture_masks_bare_timer(pattern):
    """An exhaustive module capture replaces the imported timer."""
    source = (
        "from time import sleep\nmatch callback:\n"
        f" case {pattern}:\n  pass\nwhile ready():\n sleep(1)\n"
    )
    assert not scan_python("scripts/example.py", source).sites


def test_noncapturing_module_match_retains_bare_timer():
    """An exhaustive wildcard without a capture retains the imported timer."""
    source = (
        "from time import sleep\nmatch value:\n"
        " case _:\n  pass\nwhile ready():\n sleep(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_partial_capture_keeps_possible_timer():
    """An earlier noncapturing case can preserve the incoming timer."""
    source = (
        "from time import sleep\nmatch value:\n"
        " case int():\n  pass\n case sleep:\n  pass\n"
        "while ready():\n sleep(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_guarded_wildcard_can_leave_the_timer_unchanged():
    """A guarded wildcard can fail and leave the incoming alias intact."""
    source = (
        "from time import sleep as pause\nmatch value:\n"
        " case _ if enabled:\n  pause = print\n"
        "def poll():\n while True:\n  pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_failed_irrefutable_guard_keeps_capture_for_later_case():
    """A failed guard leaves its irrefutable capture bound in later cases."""
    source = (
        "from time import sleep as pause\nmatch callback:\n"
        " case pause if False:\n  pass\n"
        " case _:\n  while ready():\n   pause(1)\n"
    )
    assert not scan_python("scripts/example.py", source).sites


def test_failed_refutable_pattern_can_leave_timer_for_later_case():
    """A failed refutable pattern may leave the imported timer unchanged."""
    source = (
        "from time import sleep as pause\nmatch value:\n"
        " case 0 if enabled:\n  pass\n"
        " case _:\n  while ready():\n   pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


@pytest.mark.parametrize("loop", ["for item in items:", "while ready():"])
def test_break_only_import_does_not_reach_loop_else(loop):
    """An alias introduced on a definite break path cannot reach loop else."""
    source = (
        "pause = print\n" + loop + "\n if item:\n"
        "  from time import sleep as pause\n  break\n"
        "else:\n while ready():\n  pause(1)\n"
    )
    assert not scan_python("scripts/example.py", source).sites


def test_nonbreaking_import_can_reach_loop_else():
    """A timer imported on the nonbreaking path can reach loop else."""
    source = (
        "pause = print\nfor item in items:\n if item:\n  break\n"
        " from time import sleep as pause\n"
        "else:\n while ready():\n  pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


@pytest.mark.parametrize(
    "initial,message,count",
    [
        ("time.sleep", "print", 1),
        ("print", "time.sleep", 0),
    ],
)
def test_assert_message_does_not_rebind_success_path(initial, message, count):
    """A successful assertion skips its message and keeps the prior binding."""
    source = (
        f"pause = {initial}\nwhile ready():\n"
        f" assert condition, (pause := {message})\n pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == count


def test_loop_else_rebinding_without_break_replaces_timer():
    """An else block runs when the loop has no direct break."""
    source = (
        "from time import sleep as pause\nfor item in items:\n pass\n"
        "else:\n pause = print\ndef poll():\n while True:\n  pause(1)\n"
    )
    assert not scan_python("scripts/example.py", source).sites


def test_try_without_timing_import_stays_non_timing():
    """Exception alternatives do not create a timing alias by themselves."""
    source = (
        "try:\n pause = print\n operation()\nexcept Exception:\n pass\n"
        "def poll():\n while True:\n  pause(1)\n"
    )
    assert not scan_python("scripts/example.py", source).sites


def test_annotated_reassignment_replaces_a_timing_alias():
    """A value-bearing annotated assignment replaces the imported timer."""
    source = (
        "from time import sleep as pause\n"
        "pause: object = print\n"
        "def poll():\n while True:\n  pause(1)\n"
    )
    assert not scan_python("scripts/example.py", source).sites


def test_annotated_assignment_preserves_timing_alias():
    """A value-bearing annotation can bind a known timer."""
    source = (
        "import time\npause: object = time.sleep\n"
        "def poll():\n while True:\n  pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


@pytest.mark.parametrize("assignment", ["sleep = print", "sleep: object = print"])
@pytest.mark.parametrize("scope", ["module", "class"])
def test_rebound_bare_timer_is_not_a_candidate(assignment, scope):
    """Module and class assignments mask a rebound bare timer name."""
    body = f"{assignment}\nwhile ready():\n sleep(1)\n"
    source = "from time import sleep\n" + (
        body if scope == "module" else "class Watch:\n " + body.replace("\n", "\n ")
    )
    assert not scan_python("scripts/example.py", source).sites


@pytest.mark.parametrize("prefix", ["", "def poll():\n "])
@pytest.mark.parametrize(
    "target", ["items[time.sleep(1)]", "holder(time.sleep(1)).field"]
)
def test_valueless_annotation_evaluates_target(prefix, target):
    """A value-less attribute or subscript annotation still evaluates its target."""
    indent = " " if prefix else ""
    source = f"{prefix}while ready():\n {indent}{target}: int\n"
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


@pytest.mark.parametrize("suffix", ["", " = 1"])
def test_local_annotation_does_not_create_recursion(suffix):
    """A local variable annotation does not call the enclosing function."""
    source = f"def poll():\n time.sleep(1)\n item: poll(){suffix}\n"
    assert not scan_python("scripts/example.py", source).sites


def test_local_annotated_value_can_call_current_owner():
    """An evaluated value still makes the enclosing function recursive."""
    source = "def poll():\n time.sleep(1)\n item: int = poll()\n"
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_lazy_type_alias_does_not_execute_its_value_in_loop():
    """A Python 3.13 type-alias value is not evaluated at declaration."""
    source = "while ready():\n type Alias = tuple[time.sleep(1)]\n"
    assert not scan_python("scripts/example.py", source).sites


def test_lazy_type_alias_does_not_create_recursion():
    """A call inside a type-alias value does not execute at declaration."""
    source = "def poll():\n time.sleep(1)\n type Alias = tuple[poll()]\n"
    assert not scan_python("scripts/example.py", source).sites


def test_comprehension_target_can_contain_repeated_wait():
    """A subscript target is evaluated for each comprehension item."""
    source = "values = [item for slots[time.sleep(1)] in items]\n"
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_comprehension_target_can_call_current_owner():
    """A comprehension target expression can call its enclosing function."""
    source = (
        "def poll():\n time.sleep(1)\n values = [item for slots[poll()] in items]\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


@pytest.mark.parametrize(
    "target,statement_count,comprehension_count",
    [
        ("pause, slots[pause(1)]", 0, 0),
        ("slots[pause(1)], pause", 1, 0),
        ("[pause, [slots[pause(1)], *rest]]", 0, 0),
        ("[*pause, slots[pause(1)]]", 0, 0),
    ],
)
@pytest.mark.parametrize("kind", ["comprehension", "assignment", "for", "with"])
def test_target_bindings_follow_runtime_order(
    target, statement_count, comprehension_count, kind
):
    """Statement targets bind in order; comprehension locals mask outer names."""
    statements = {
        "comprehension": f"values = [0 for {target} in items]\n",
        "assignment": f"while ready():\n {target} = pair\n",
        "for": f"for {target} in items:\n pass\n",
        "with": f"while ready():\n with manager() as ({target}):\n  pass\n",
    }
    source = "from time import sleep as pause\n" + statements[kind]
    expected = comprehension_count if kind == "comprehension" else statement_count
    assert sum(scan_python("scripts/example.py", source).sites.values()) == expected


@pytest.mark.parametrize(
    "target", ["callback, slots[pause(1)]", "slots[pause(1)], callback"]
)
def test_comprehension_target_can_read_an_unshadowed_outer_timer(target):
    """A different target name does not mask the timer used by an index."""
    source = f"from time import sleep as pause\nvalues = [0 for {target} in items]\n"
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_comprehension_target_binding_does_not_escape():
    """A comprehension target leaves its enclosing timer binding intact."""
    source = (
        "from time import sleep as pause\n"
        "values = [0 for pause, slots[pause(1)] in items]\n"
        "while ready():\n pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


@pytest.mark.parametrize("target", ["poll, slots[poll()]", "slots[poll()], poll"])
def test_recursive_comprehension_target_bindings_follow_runtime_order(target):
    """Comprehension locals mask the outer owner throughout the inner scope."""
    source = f"def poll():\n time.sleep(1)\n values = [0 for {target} in items]\n"
    assert not scan_python("scripts/example.py", source).sites


def test_recursive_comprehension_target_shadow_does_not_escape():
    """A later self-call remains visible after a comprehension target."""
    source = (
        "def poll():\n time.sleep(1)\n"
        " values = [0 for poll, slots[poll()] in items]\n poll()\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_temporal_wait_condition_assignment_retains_timing_alias():
    """A direct alias keeps timed Temporal waits visible in a loop."""
    source = (
        "from temporalio import workflow\npause = workflow.wait_condition\n"
        "async def poll():\n while ready():\n"
        "  await pause(ready, timeout=5)\n"
        "  await pause(ready)\n"
        "  await pause(ready, timeout=None)\n"
    )
    sites = scan_python("scripts/example.py", source).sites
    assert sum(sites.values()) == 1
    assert next(iter(sites)).kind == "loop-timeout"


def test_exception_group_keeps_no_exception_alias():
    """An except-star fallback does not erase the no-exception path."""
    source = (
        "from time import sleep as pause\ntry:\n operation()\n"
        "except* Exception:\n pause = print\n"
        "def poll():\n while True:\n  pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_temporal_wait_condition_counts_only_timed_loop_waits():
    """A Temporal deadline recurs; an indefinite condition wait does not."""
    source = (
        "from temporalio import workflow\nasync def poll():\n while True:\n"
        "  await workflow.wait_condition(ready, timeout=5)\n"
        "  await workflow.wait_condition(ready)\n"
        "  await workflow.wait_condition(ready, timeout=None)\n"
    )
    sites = scan_python("scripts/example.py", source).sites
    assert sum(sites.values()) == 1
    assert next(iter(sites)).kind == "loop-timeout"


def test_nested_definition_default_can_call_current_owner():
    """A nested default executes on each recursive outer invocation."""
    source = "def poll():\n time.sleep(1)\n def later(value=poll()):\n  pass\n"
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_nested_deferred_body_does_not_make_outer_recursive():
    """A nested function body is not executed by defining the function."""
    source = "def poll():\n time.sleep(1)\n def later():\n  poll()\n"
    assert not scan_python("scripts/example.py", source).sites


@pytest.mark.parametrize(
    "expression",
    [
        "(poll() for item in items)",
        "(item for item in items if poll())",
        "(item for item in items for other in poll())",
    ],
)
def test_deferred_generator_body_does_not_make_outer_recursive(expression):
    """Generator bodies and later iterables do not run at construction."""
    source = f"def poll():\n time.sleep(1)\n pending = {expression}\n"
    assert not scan_python("scripts/example.py", source).sites


def test_generator_outer_iterable_can_make_owner_recursive():
    """A generator's outer iterable executes when the generator is created."""
    source = "def poll():\n time.sleep(1)\n pending = (item for item in poll())\n"
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


@pytest.mark.parametrize("late_import,count", [(False, 1), (True, 0)])
def test_finally_scans_aliases_in_statement_order(late_import, count):
    """A later finally binding cannot affect an earlier wait."""
    initial = "pause = print" if late_import else "from time import sleep as pause"
    later = "from time import sleep as pause" if late_import else "pause = print"
    source = (
        f"def poll():\n {initial}\n try:\n  pass\n finally:\n"
        f"  while enabled:\n   pause(1)\n  {later}\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == count


@pytest.mark.parametrize("loop", ["for item in items:", "while enabled:"])
@pytest.mark.parametrize("late_import,count", [(False, 1), (True, 0)])
def test_loop_else_scans_aliases_in_statement_order(loop, late_import, count):
    """A later else binding cannot affect an earlier wait."""
    initial = "pause = print" if late_import else "from time import sleep as pause"
    later = "from time import sleep as pause" if late_import else "pause = print"
    source = (
        f"def poll():\n {initial}\n {loop}\n  pass\n else:\n"
        f"  while ready:\n   pause(1)\n  {later}\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == count


@pytest.mark.parametrize(
    "body",
    [
        "def poll(sleep):\n while ready:\n  sleep(1)\n",
        "def poll(wait):\n while ready:\n  wait(1)\n",
        "while ready:\n (lambda sleep: sleep(1))(callback)\n",
        "def poll():\n def sleep(value):\n  pass\n while ready:\n  sleep(1)\n",
    ],
)
def test_shadowed_bare_timer_name_is_not_a_candidate(body):
    """Parameters and local callbacks do not inherit a timer-like spelling."""
    assert not scan_python("scripts/example.py", body).sites


def test_local_imported_bare_timer_still_reports_a_candidate():
    """A known local timer import remains visible despite its local binding."""
    source = "def poll():\n from time import sleep\n while ready:\n  sleep(1)\n"
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


@pytest.mark.parametrize("late_binding,count", [("print", 1), ("time.sleep", 0)])
def test_dictionary_pairs_are_scanned_in_runtime_order(late_binding, count):
    """A later key cannot rebind a name before an earlier value executes."""
    initial = "time.sleep" if late_binding == "print" else "print"
    source = (
        f"pause = {initial}\nwhile ready:\n"
        f" value = {{0: pause(1), (pause := {late_binding}): None}}\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == count


@pytest.mark.parametrize("suffix", ["", " = 1"])
def test_function_local_annotation_is_not_evaluated(suffix):
    """A function-local variable annotation does not execute."""
    source = f"def poll():\n while ready:\n  item: time.sleep(1){suffix}\n"
    assert not scan_python("scripts/example.py", source).sites


@pytest.mark.parametrize("prefix", ["", "class Watch:\n "])
def test_module_and_class_annotations_remain_evaluated(prefix):
    """Module and class annotations execute in their surrounding loop."""
    source = f"{prefix}while ready:\n {' ' if prefix else ''}item: time.sleep(1)\n"
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


@pytest.mark.parametrize(
    "expression",
    [
        "enabled and (pause := print)",
        "(pause := print) if enabled else None",
        "left < middle < (pause := print)",
    ],
)
def test_short_circuit_retains_possible_timing_alias(expression):
    """A skipped expression cannot erase a viable prior timing alias."""
    source = (
        f"from time import sleep as pause\nwhile ready:\n {expression}\n pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_conditional_branches_that_both_rebind_clear_timer():
    """An unconditional replacement on both expression paths clears the alias."""
    source = (
        "from time import sleep as pause\nwhile ready:\n"
        " (pause := print) if enabled else (pause := print)\n pause(1)\n"
    )
    assert not scan_python("scripts/example.py", source).sites


@pytest.mark.parametrize(
    "statement",
    [
        "(lambda: poll())()",
        "callback = lambda value=poll(): None",
        "(lambda poll=poll(): poll())()",
        "@poll()\n class Later:\n  pass",
        "class Later(poll()):\n  pass",
        "class Later(metaclass=poll()):\n  pass",
    ],
)
def test_executed_nested_expressions_can_call_current_owner(statement):
    """Immediate lambda and class-header calls execute within the outer function."""
    source = f"def poll():\n time.sleep(1)\n {statement}\n"
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


@pytest.mark.parametrize(
    "statement", ["callback = lambda: poll()", "(lambda poll: poll())(callback)"]
)
def test_deferred_or_shadowed_lambda_does_not_make_outer_recursive(statement):
    """A deferred body or shadowed parameter does not call the outer owner."""
    source = f"def poll():\n time.sleep(1)\n {statement}\n"
    assert not scan_python("scripts/example.py", source).sites


def test_immediate_lambda_receiver_shadows_recursive_method():
    """A lambda parameter also shadows the receiver of a method call."""
    source = (
        "class Watch:\n def poll(self):\n  time.sleep(1)\n"
        "  (lambda self: self.poll())(other)\n"
    )
    assert not scan_python("scripts/example.py", source).sites


def test_nested_class_body_is_outside_direct_recursion_hint():
    """Nested class bodies remain outside the direct-recursion hint."""
    source = "def poll():\n time.sleep(1)\n class Later:\n  poll()\n"
    assert not scan_python("scripts/example.py", source).sites


@pytest.mark.parametrize("loop", ["for item in callbacks:", "while enabled:"])
def test_zero_iteration_loop_preserves_possible_prior_alias(loop):
    """A loop body may not execute before a deferred lookup."""
    source = (
        "from time import sleep as pause\n"
        f"{loop}\n pause = print\n"
        "def poll():\n while True:\n  pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_import_inside_loop_can_reach_following_poll():
    """An executed loop can make a timing import available afterward."""
    source = (
        "for item in items:\n from time import sleep as pause\nwhile True:\n pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


@pytest.mark.parametrize("pattern", ["pause", "[pause]", "{'key': pause}", "[*pause]"])
def test_match_capture_shadows_import_inside_function(pattern):
    """Pattern captures bind function-local names rather than module imports."""
    source = (
        "from time import sleep as pause\n"
        f"def poll(value):\n match value:\n  case {pattern}:\n   pass\n"
        " while True:\n  pause(1)\n"
    )
    assert not scan_python("scripts/example.py", source).sites


def test_match_cases_preserve_possible_timing_imports():
    """Exclusive match cases retain a timer from any viable branch."""
    source = (
        "def poll(value):\n match value:\n"
        "  case 1:\n   from time import sleep as pause\n"
        "  case _:\n   pause = print\n"
        " while True:\n  pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_immediately_called_lambda_inherits_enclosing_loop():
    """Only an immediately invoked lambda runs in the surrounding loop."""
    source = "for item in items:\n (lambda: time.sleep(1))()\n"
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


@pytest.mark.parametrize("target", ["callbacks[pause]", "callbacks.attribute"])
def test_assignment_target_reads_do_not_rebind_timing_alias(target):
    """Subscript and attribute targets do not bind names used to address them."""
    source = (
        "from time import sleep as pause\n"
        f"{target} = handler\n"
        "def poll():\n while True:\n  pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_assignment_value_runs_before_timing_alias_is_rebound():
    """A recurring right-hand side uses the alias before assignment."""
    source = (
        "from time import sleep as pause\nwhile True:\n"
        " pause = (pause(1) or time.sleep)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


@pytest.mark.parametrize("name", ["pause", "sleep"])
@pytest.mark.parametrize("operation", ["del {name}", "{name} += replacement"])
def test_deleted_or_augmented_timer_binding_is_cleared(name, operation):
    """Deletion and augmented assignment replace a known bare timer binding."""
    source = (
        f"from time import sleep as {name}\nwhile ready:\n"
        f" {operation.format(name=name)}\n {name}(1)\n"
    )
    assert not scan_python("scripts/example.py", source).sites


@pytest.mark.parametrize("operation", ["del callbacks[pause]", "callbacks[pause] += 1"])
def test_mutating_a_container_does_not_rebind_its_index_alias(operation):
    """Deleting or changing a subscript does not rebind its index variable."""
    source = f"from time import sleep as pause\nwhile ready:\n {operation}\n pause(1)\n"
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_augmented_assignment_visits_value_before_rebinding_timer():
    """A timer call in the value runs before the assigned name is replaced."""
    source = (
        "from time import sleep as pause\nwhile ready:\n pause += pause(1)\n pause(2)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


@pytest.mark.parametrize("name", ["pause", "sleep"])
def test_loop_target_shadows_timing_import_in_body(name):
    """For targets replace timing aliases inside the repeated body."""
    source = f"from time import sleep as {name}\nfor {name} in callbacks:\n {name}(1)\n"
    assert not scan_python("scripts/example.py", source).sites


def test_nested_function_sees_later_enclosing_import():
    """A deferred closure resolves its enclosing import when called."""
    source = (
        "def outer():\n"
        " def poll():\n  while True:\n   pause(1)\n"
        " from time import sleep as pause\n return poll\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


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
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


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
    assert sum(scan_python("scripts/example.py", source).sites.values()) == count


def test_nested_class_method_ignores_all_class_aliases():
    """Methods do not capture names from either enclosing class body."""
    source = (
        "from time import sleep as pause\n"
        "class Outer:\n from builtins import print as pause\n"
        " class Inner:\n  def poll(self):\n   while True:\n    pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


@pytest.mark.parametrize(
    "args,count", [("pending", 0), ("pending, 5", 1), ("pending, timeout=5", 1)]
)
def test_futures_wait_timeout_position(args, count):
    """The futures collection is not itself a timeout."""
    source = (
        "from concurrent.futures import wait as until\n"
        f"def poll():\n while True:\n  until({args})\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == count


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
    assert not scan_python("scripts/example.py", source).sites


@pytest.mark.parametrize("api,keyword", [("timeout", "delay"), ("timeout_at", "when")])
@pytest.mark.parametrize("value,count", [("5", 1), ("None", 0)])
def test_asyncio_timeout_keyword_names(api, keyword, value, count):
    """Use each timing API's real keyword while preserving None as indefinite."""
    source = (
        "async def run():\n while True:\n"
        f"  async with asyncio.{api}({keyword}={value}):\n"
        "   await read()\n"
    )
    sites = scan_python("services/api/src/example.py", source).sites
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
    sites = scan_python("services/api/src/example.py", source).sites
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
    sites = scan_python(
        "services/api/src/example.py", f"async def run():\n return {expression}\n"
    ).sites
    assert sum(count for site, count in sites.items() if site.kind == kind) == 1


def test_comprehension_outer_iterable_deadline_is_one_shot():
    """Fetching a comprehension's outer iterable once is not a repeated wait."""
    source = (
        "async def run():\n return [item for item in "
        "await asyncio.wait_for(read_items(), 5)]\n"
    )
    assert not scan_python("services/api/src/example.py", source).sites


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
    sites = scan_python("scripts/example.py", f"async def run():\n {body}\n").sites
    assert sum(sites.values()) == count


def test_python_class_evaluation_inherits_loop_scope():
    """Class creation repeats in a loop; method bodies execute later."""
    source = (
        "for item in items:\n"
        " @decorate(time.sleep(1))\n"
        " class C(base(time.sleep(1))):\n"
        "  time.sleep(1)\n"
        "  def later(self):\n   time.sleep(1)\n"
    )
    sites = scan_python("scripts/example.py", source).sites
    assert sum(sites.values()) == 3
    assert all(site.kind == "loop-sleep" for site in sites)


def test_class_decorator_uses_enclosing_scope_before_class_body():
    """Class decorators execute before the class body rebinds its aliases."""
    source = (
        "from time import sleep as pause\n"
        "for item in items:\n @decorate(pause(1))\n"
        " class C:\n  pause = print\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_class_import_does_not_override_enclosing_timing_alias():
    """Class-local imports do not change later module or function lookups."""
    source = (
        "from time import sleep as pause\n"
        "class Local:\n from builtins import print as pause\n"
        " def method(self):\n  while True:\n   pause(1)\n"
        "def poll():\n while True:\n  pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 2


@pytest.mark.parametrize(
    "expression,count",
    [
        ("[pause(x) for pause in callbacks]", 0),
        ("[pause(x) for x in callbacks]", 1),
        ("[pause(x) for x in callbacks for pause in x]", 0),
        ("[x for x in callbacks for pause in pause(1)]", 0),
    ],
)
def test_comprehension_targets_shadow_aliases_after_their_iterable(expression, count):
    """Comprehension targets stay local and preserve the outer alias afterward."""
    source = (
        "from time import sleep as pause\n"
        f"{expression}\n"
        "for item in items:\n pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == count + 1


def test_later_comprehension_iterable_does_not_call_outer_timer():
    """A later iterable reads the comprehension local before it is assigned."""
    calls = []

    def pause(value):
        """Record any unexpected access to the outer timer."""
        calls.append(value)
        return [value]

    expression = compile(
        "[x for x in callbacks for pause in pause(1)]", "<later-iterable>", "eval"
    )
    with pytest.raises(UnboundLocalError):
        eval(expression, {"callbacks": [0], "pause": pause})
    assert calls == []


def test_first_comprehension_iterable_reads_outer_timer():
    """The first iterable executes before the comprehension's local scope."""
    source = (
        "from time import sleep as pause\nwhile ready():\n"
        " values = [item for pause in pause(1)]\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_comprehension_can_shadow_an_unaliased_sleep():
    """A callback named sleep is local to the comprehension."""
    source = (
        "from time import sleep\n"
        "[sleep(x) for sleep in callbacks]\n"
        "for item in items:\n sleep(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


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
def test_direct_recursion_matches_the_current_owner(source, count):
    """Recognize directly recursive waits for the current function or method."""
    assert sum(scan_python("scripts/example.py", source).sites.values()) == count


@pytest.mark.parametrize(
    "expression",
    [
        "[poll() for poll in callbacks]",
        "{poll() for poll in callbacks}",
        "{poll(): item for poll in callbacks}",
        "[item for poll in callbacks for item in poll()]",
    ],
)
def test_comprehension_target_shadows_recursive_function(expression):
    """Calls through eager-comprehension targets are not self-calls."""
    source = f"def poll():\n time.sleep(1)\n result = {expression}\n"
    assert not scan_python("scripts/example.py", source).sites


def test_comprehension_iterable_can_call_unshadowed_owner():
    """The first iterable is evaluated before the comprehension target binds."""
    source = "def poll():\n time.sleep(1)\n result = [poll for poll in poll()]\n"
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_comprehension_shadow_does_not_escape_its_scope():
    """A later call outside the comprehension still resolves to the owner."""
    source = (
        "def poll():\n time.sleep(1)\n result = [poll() for poll in callbacks]\n"
        " poll()\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_comprehension_target_shadows_recursive_method_receiver():
    """A comprehension target can shadow a method's receiver."""
    source = (
        "class Watch:\n def poll(self):\n  time.sleep(1)\n"
        "  result = [self.poll() for self in callbacks]\n"
    )
    assert not scan_python("scripts/example.py", source).sites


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
    assert sum(scan_python("services/example.py", source).sites.values()) == count


@pytest.mark.parametrize("loop", ["for item in items:", "while ready():"])
def test_break_body_alias_does_not_reach_loop_else(loop):
    """A guaranteed break leaves else reachable only without entering the body."""
    source = (
        "pause = print\n" + loop + "\n from time import sleep as pause\n break\n"
        "else:\n while True:\n  pause(1)\n"
    )
    assert not scan_python("scripts/example.py", source).sites


@pytest.mark.parametrize("ending", ["pass", "continue"])
def test_loop_else_keeps_entered_fallthrough_alias(ending):
    """A body that can reach else may leave its imported timer visible."""
    source = (
        "pause = print\nfor item in items:\n from time import sleep as pause\n "
        + ending
        + "\nelse:\n while True:\n  pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_conditional_continue_preserves_loop_else_alias():
    """A continuing iteration can later exhaust the loop with its timer alias."""
    source = (
        "pause = print\nfor item in items:\n from time import sleep as pause\n"
        " if ready:\n  continue\n break\nelse:\n while True:\n  pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_nested_class_body_uses_outer_lexical_scope():
    """A nested class does not inherit aliases from an enclosing class body."""
    source = (
        "from time import sleep as pause\nclass Outer:\n pause = print\n"
        " class Inner:\n  while enabled:\n   pause(1)\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_handler_target_shadows_timing_alias():
    """An exception target replaces an imported callable in its handler."""
    source = (
        "from time import sleep\ntry:\n operation()\n"
        "except CallableError as sleep:\n while enabled:\n  sleep(1)\n"
    )
    assert not scan_python("scripts/example.py", source).sites


def test_named_expression_callable_and_later_binding_are_counted():
    """A named expression invokes and retains a direct timer alias."""
    source = "import time\nwhile enabled:\n (pause := time.sleep)(1)\n pause(1)\n"
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 2


def test_future_annotations_do_not_execute_but_defaults_do():
    """Deferred annotations do not hide evaluated function defaults."""
    source = (
        "from __future__ import annotations\nfrom time import sleep\nwhile enabled:\n"
        " def parse(value: sleep(1) = sleep(2)) -> sleep(3):\n  pass\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


def test_named_expression_non_timer_does_not_count():
    """Replacing a timer name with an ordinary callable does not report a wait."""
    source = "from time import sleep\nwhile enabled:\n (sleep := print)(1)\n sleep(1)\n"
    assert not scan_python("scripts/example.py", source).sites


def test_eager_annotations_remain_executable_without_future_import():
    """Ordinary annotations and defaults execute in the surrounding loop."""
    source = (
        "from time import sleep\nwhile enabled:\n"
        " def parse(value: sleep(1) = sleep(2)) -> sleep(3):\n  pass\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 3


def test_sites_keep_declaration_identity_and_multiplicity():
    """Identify repeated candidates by path, owner and wait kind."""
    source = (
        "import time\n"
        "class Watch:\n def poll(self):\n  while True:\n"
        "   time.sleep(1)\n   time.sleep(2)\n   stop.wait(3)\n"
    )
    sites = scan_python("scripts/example.py", source).sites
    assert sites == {
        Site("scripts/example.py", "Watch.poll", "loop-sleep"): 2,
        Site("scripts/example.py", "Watch.poll", "loop-timeout"): 1,
    }


def test_fstring_interpolation_is_evaluated_in_the_enclosing_loop():
    """Inspect executable string interpolations without collecting shell strings."""
    source = "for item in items:\n command = f'{time.sleep(1)}'\n"
    assert sum(scan_python("scripts/example.py", source).sites.values()) == 1


@pytest.mark.parametrize(
    "future,count", [("", 1), ("from __future__ import annotations\n", 0)]
)
def test_nested_annotations_only_trigger_recursion_when_evaluated(future, count):
    """Postponed nested annotations cannot make an outer wait recursive."""
    source = (
        future + "def poll():\n time.sleep(1)\n"
        " def nested(value: poll()) -> poll():\n  pass\n"
    )
    assert sum(scan_python("scripts/example.py", source).sites.values()) == count


@pytest.mark.parametrize(
    "assignment",
    ["sleep, extra = time.sleep, None", "[sleep, extra] = [time.sleep, None]"],
)
def test_unpacked_module_timer_retains_conservative_bare_name(assignment):
    """Unresolved unpacking does not establish a definite non-timer binding."""
    source = (
        f"import time\n{assignment}\n"
        "def poll():\n    while ready():\n        sleep(1)\n"
    )
    assert sum(scan_python("example.py", source).sites.values()) == 1


@pytest.mark.parametrize("scope", ["module", "function"])
@pytest.mark.parametrize("level", [".", ".."])
def test_relative_workflow_import_is_not_a_temporal_wait(scope, level):
    """Local workflow helpers retain their relative package identity."""
    body = (
        f"from {level}workflow import wait_condition as pause\n"
        "while ready():\n    pause(check, timeout=1)\n"
    )
    if scope == "function":
        body = "def poll():\n" + "".join(
            "    " + line for line in body.splitlines(True)
        )
    assert not scan_python("example.py", body).sites


@pytest.mark.parametrize("value,count", [("print", 0), ("time.sleep", 1)])
def test_direct_module_named_expression_keeps_binding_identity(value, count):
    """A direct expression mutation preserves timing and non-timing identities."""
    source = (
        f"import time\nfrom time import sleep\n(sleep := {value})\n"
        "def poll():\n    while ready():\n        sleep(1)\n"
    )
    assert sum(scan_python("example.py", source).sites.values()) == count


@pytest.mark.parametrize(
    "method,count",
    [
        ("def tick(self, Watch):\n time.sleep(1)\n Watch.tick()", 0),
        ("def tick(self):\n Watch = other\n time.sleep(1)\n Watch.tick()", 0),
        ("@staticmethod\ndef tick(Watch):\n time.sleep(1)\n Watch.tick()", 0),
        ("@classmethod\ndef tick(cls, Watch):\n time.sleep(1)\n Watch.tick()", 0),
        ("def tick(self):\n time.sleep(1)\n Watch.tick(self)", 1),
        ("def tick(Watch):\n time.sleep(1)\n Watch.tick()", 1),
    ],
)
def test_class_qualified_recursion_respects_local_binding(method, count):
    """A class spelling can be a foreign local or the actual receiver binding."""
    source = "import time\nclass Watch:\n" + "".join(
        "    " + line + "\n" for line in method.splitlines()
    )
    assert sum(scan_python("example.py", source).sites.values()) == count
