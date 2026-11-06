"""Keep the polling inventory explicit and selected by the affected-surface gate."""

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from scripts import polling_policy as policy
from scripts import run_touched_tests

# The gate selects this single suite for the shared inventory across source types.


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
        (
            "def run():\n script = 'while :; do read; sleep 5; done'\n",
            "shell-loop-sleep",
            1,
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
    "source,kind",
    [
        ("function poll() { window.setInterval(read, 1000); }", "interval"),
        ("function poll() { setTimeout(poll, 1000); }", "recursive-timeout"),
        (
            "const poll = () => { setTimeout(() => poll(), 1000); };",
            "recursive-timeout",
        ),
        ("const poll = () => setTimeout(poll, 1000);", "recursive-timeout"),
        (
            "const poll = state => { setTimeout(() => poll(state), 1000); };",
            "recursive-timeout",
        ),
        (
            "const poll = async state => { setTimeout(() => poll(state), 1000); };",
            "recursive-timeout",
        ),
        (
            "class Client { open() { setTimeout(() => this.open(), 1000); } }",
            "recursive-timeout",
        ),
        (
            "async function poll() { while (true) { "
            "await new Promise(r => setTimeout(r, 1000)); } }",
            "loop-timeout",
        ),
        ("const query = { refetchInterval: 1000 };", "refetch-interval"),
        ('const query = { "refetchInterval": 1000 };', "refetch-interval"),
        ("const query = { 'refetchInterval': 1000 };", "refetch-interval"),
        ("const poll = function () { setTimeout(poll, 1000); };", "recursive-timeout"),
        ("async function poll() { while (true) { await sleep(1000); } }", "loop-sleep"),
    ],
)
def test_javascript_recurrence(source: str, kind: str) -> None:
    """Find intervals, direct recursion and timeout loops."""
    sites = policy.scan_source("services/zero/src/example.ts", source)
    assert sum(value for site, value in sites.items() if site.kind == kind) == 1


def test_javascript_deadlines_and_comment_examples_are_not_recurrence() -> None:
    """Leave one-shot aborts, disabled query intervals and comment examples alone."""
    source = """
    // setInterval(read, 5);
    const example = 'setInterval(read, 5)';
    function request() { setTimeout(() => abort(), 5000); }
    const query = { refetchInterval: false as const };
    """
    assert not policy.scan_source("web/src/example.ts", source)


@pytest.mark.parametrize(
    "source,count",
    [
        ("const x = `${setInterval(read, 1000)}`;", 1),
        ("const x = `outer ${`inner ${setInterval(read, 1000)}`}`;", 1),
        ('const x = `outer ${{text: "}", id: setInterval(read, 1)}.id}`;', 1),
        ("const x = `setInterval(read, 1000)`;", 0),
        (r"const x = `\${setInterval(read, 1000)}`;", 0),
        ('const x = `${"setInterval(read, 1000)"}`;', 0),
        ("const x = `${/* setInterval(read, 1) */ value}`;", 0),
    ],
)
def test_template_interpolations_keep_only_executed_timers(source, count):
    """Only timer calls executed by template expressions enter the inventory."""
    assert sum(policy.scan_source("web/src/example.ts", source).values()) == count


def test_template_mask_preserves_offsets_and_function_owner():
    """Multiline template masking keeps offsets and timer ownership stable."""
    source = "function poll() {\n const x = `head\n${setInterval(read, 1)}\ntail`;\n}"
    masked = policy.mask_javascript(source)
    assert len(masked) == len(source)
    assert [i for i, char in enumerate(masked) if char == "\n"] == [
        i for i, char in enumerate(source) if char == "\n"
    ]
    assert policy.scan_source("web/src/example.ts", source) == Counter(
        {policy.Site("web/src/example.ts", "poll", "interval"): 1}
    )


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
    "path,source",
    [
        ("infra/start.sh", "while :; do\n read_state\n sleep 5\ndone\n"),
        (
            "infra/main-vm/compose.yaml",
            "command: |\n  while :; do\n    read_state\n    sleep 5\n  done\n",
        ),
        (
            "mise.toml",
            "[tasks.read]\nrun = '''\nwhile :; do\n read_state\n sleep 5\ndone\n'''\n",
        ),
    ],
)
def test_shell_waits_in_scripts_and_embedded_configuration(
    path: str, source: str
) -> None:
    """Deployment commands remain visible when they live inside configuration."""
    sites = policy.scan_source(path, source)
    assert sites == Counter({policy.Site(path, "<shell>", "shell-loop-sleep"): 1})


def test_hidden_polling_configuration_is_counted() -> None:
    """Count watchfiles polling and Zero authorization recurrence."""
    source = (
        "export WATCHFILES_FORCE_POLLING=true\n"
        "ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS: '5'\n"
        "ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS: '5'"
    )
    assert sum(policy.scan_source("mise.toml", source).values()) == 3
    assert not policy.scan_source("mise.toml", "WATCHFILES_FORCE_POLLING=false")


@pytest.mark.parametrize(
    "path,source",
    [
        ("infra/run.sh", 'echo "WATCHFILES_FORCE_POLLING=true"'),
        ("infra/job.yaml", 'description: "Example: WATCHFILES_FORCE_POLLING=true"'),
        ("infra/job.yaml", "run: 'echo \"WATCHFILES_FORCE_POLLING=true\"'"),
    ],
)
def test_quoted_configuration_examples_do_not_enable_polling(path, source):
    """Quoted diagnostics and descriptions do not set runtime configuration."""
    assert not policy.scan_source(path, source)


@pytest.mark.parametrize(
    "path,source",
    [
        ("infra/run.sh", 'export WATCHFILES_FORCE_POLLING="true"'),
        ("infra/run.sh", 'echo "$(WATCHFILES_FORCE_POLLING=true run)"'),
        ("infra/job.yaml", 'run: "export WATCHFILES_FORCE_POLLING=true"'),
        ("infra/job.yaml", "run: 'echo \"$(WATCHFILES_FORCE_POLLING=true run)\"'"),
        ("infra/job.yaml", '"WATCHFILES_FORCE_POLLING": "true"'),
        (
            "infra/job.yaml",
            'env:\n  - name: "WATCHFILES_FORCE_POLLING"\n    value: "true"',
        ),
    ],
)
def test_quoted_configuration_values_and_commands_still_count(path, source):
    """Real shell assignments and YAML setting keys remain visible."""
    assert sum(policy.scan_source(path, source).values()) == 1


def test_deleted_extensionless_source_selects_guard(tmp_path, monkeypatch):
    """A removed extensionless runtime file still selects the stale-row guard."""
    guard = tmp_path / "cli/tests/test_polling_policy.py"
    guard.parent.mkdir(parents=True)
    guard.touch()
    monkeypatch.chdir(tmp_path)
    assert (
        "cli/tests/test_polling_policy.py"
        in run_touched_tests._shared_guard_readers("images/new/run")
    )


def test_new_and_increased_sites_fail_and_removal_retires_the_allowance() -> None:
    """Reject extra delays and retire removed waits."""
    site = policy.Site("services/api/src/example.py", "poll", "loop-sleep")
    recorded = {site: 1}
    assert not policy.violations(Counter({site: 1}), recorded)
    assert policy.violations(Counter({site: 2}), recorded)
    assert policy.violations(Counter(), recorded)
    assert policy.violations(
        Counter({policy.Site(site.path, "new_poll", site.kind): 1}), recorded
    )


@pytest.mark.parametrize("category", ["retry", "blocking", "outstanding"])
def test_purpose_categories_are_explicit_and_do_not_exempt_new_sites(
    tmp_path: Path, category: str
) -> None:
    """Require reviewed rows for retry and blocking deadline syntax."""
    path = tmp_path / "policy.json"
    row = dict(
        path="services/api/src/example.py",
        symbol="request",
        kind="loop-timeout",
        count=1,
        category=category,
        reason="Each item has a bounded request deadline.",
    )
    path.write_text(json.dumps({"version": 1, "sites": [row]}))
    recorded = policy.read_policy(path)
    site = next(iter(recorded))
    assert recorded[site] == 1
    assert not policy.violations(Counter({site: 1}), recorded)
    assert policy.violations(Counter({site: 2}), recorded)
    row["path"] = "services/*"
    path.write_text(json.dumps({"version": 1, "sites": [row]}))
    with pytest.raises(ValueError, match="runtime file"):
        policy.read_policy(path)


def test_inventory_reads_new_runtime_files_without_grandfathering_them(
    tmp_path: Path,
) -> None:
    """Reject a new poll even when it is already committed in HEAD."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    source = tmp_path / "services/new/src/poll.py"
    source.parent.mkdir(parents=True)
    source.write_text("async def poll():\n while True:\n  await asyncio.sleep(1)\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Guard",
            "-c",
            "user.email=guard@example.invalid",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            "fixture",
        ],
        cwd=tmp_path,
        check=True,
    )
    assert policy.violations(policy.inventory(tmp_path), {})


@pytest.mark.parametrize(
    "path",
    [
        "services/new/src/poll.py",
        "web/src/new.tsx",
        "services/zero/src/new.ts",
        "landing/src/new.js",
        "ramp-up/app/layout.jsx",
        "scripts/new.mjs",
        "scripts/new.cjs",
        "web/src/new.mts",
        "web/src/new.cts",
        "landing/src/new.astro",
        "scripts/new.py",
        "infra/new.sh",
        "infra/new.toml",
        "infra/new.yaml",
        ".github/workflows/new.yml",
        "images/control-plane/Dockerfile",
        "Makefile",
        ".githooks/pre-push",
        "mise.toml",
        "scripts/polling_policy.py",
        "scripts/polling_policy.json",
    ],
)
def test_gate_selects_the_guard_for_direct_source_and_configuration_changes(
    path: str,
) -> None:
    """Select the inventory test from each affected surface."""
    assert (
        "cli/tests/test_polling_policy.py"
        in run_touched_tests._shared_guard_readers(path)
    )
    assert (
        "cli/tests/test_polling_policy.py"
        in run_touched_tests.touched_surfaces([path])[0]
    )


@pytest.mark.parametrize(
    "path",
    [
        "pyproject.toml",
        "README.md",
        ".githooks/README.md",
        "services/api/tests/test_example.py",
        "web/src/example.test.ts",
        "packages/x/fixtures/example.toml",
    ],
)
def test_unrelated_inputs_do_not_select_polling_guard(path, monkeypatch):
    """The shared gate selects this guard only for files the scanner reads."""
    monkeypatch.setattr(
        run_touched_tests,
        "_suite_texts",
        lambda _root: [("cli/tests/test_polling_policy.py", repr(path))],
    )
    assert not policy.runtime_source(path)
    assert (
        "cli/tests/test_polling_policy.py"
        not in run_touched_tests._shared_guard_readers(path)
    )
    assert (
        "cli/tests/test_polling_policy.py"
        not in run_touched_tests.touched_surfaces([path])[0]
    )


@pytest.mark.parametrize("path", ["ramp-up/app/layout.jsx", ".githooks/pre-push"])
def test_jsx_and_extensionless_hooks_are_scanned(path):
    """Both existing runtime forms participate in the scanner and gate."""
    assert policy.runtime_source(path)


@pytest.mark.parametrize(
    "source",
    ["for ((;;)); do sleep 1; done", "for ((i=0;i<3;i++)); do\n sleep 1\ndone"],
)
def test_c_style_shell_loops(source):
    """Semicolons inside a Bash loop header do not hide the delayed loop."""
    assert sum(policy.shell_sites("infra/example.sh", source).values()) == 1


def test_nested_javascript_declarations_are_not_loop_timeouts():
    """Defining a callback in a loop does not execute its one-shot timer."""
    source = (
        "for (const item of items) { "
        "function later() { setTimeout(done, 1000); } callbacks.push(later); }"
    )
    assert not policy.scan_source("services/zero/src/example.ts", source)


@pytest.mark.parametrize(
    "path,source",
    [
        ("mise.toml", "# WATCHFILES_FORCE_POLLING=true is forbidden"),
        (
            "services/zero/src/example.ts",
            "// Do not set WATCHFILES_FORCE_POLLING=true here",
        ),
        (
            "services/zero/src/example.ts",
            'const example = "WATCHFILES_FORCE_POLLING=true";',
        ),
    ],
)
def test_configuration_comments_and_examples_are_not_settings(path, source):
    """Commented settings and JavaScript example strings enable no recurrence."""
    assert not policy.scan_source(path, source)


def test_environment_name_value_pairs_are_counted():
    """Deployment env-list entries count just like direct mapping entries."""
    source = "env:\n  - name: WATCHFILES_FORCE_POLLING\n    value: 'true'\n"
    assert sum(policy.scan_source("infra/deployment.yaml", source).values()) == 1


def test_python_docstrings_are_not_embedded_commands():
    """Usage text in module, class and function docstrings is not shell execution."""
    source = (
        '"""while true; do sleep 5; done"""\n'
        'class Example:\n """while true; do sleep 5; done"""\n'
        ' def run(self):\n  """while true; do sleep 5; done"""\n'
    )
    assert not policy.scan_source("services/api/src/example.py", source)


@pytest.mark.parametrize(
    "name",
    ["ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS", "ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS"],
)
def test_zero_interval_remains_a_security_recurrence(name):
    """Pinned Zero uses now plus zero; only undefined disables its interval."""
    assert sum(policy.scan_source("infra/example.yaml", f"{name}: 0").values()) == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("reason", None),
        ("reason", {}),
        ("reason", []),
        ("reason", 3),
        ("reason", True),
        ("reason", ""),
        ("reason", "  "),
        ("count", 0),
        ("count", -1),
        ("count", "1"),
        ("count", True),
        ("count", 1.5),
        ("category", "unknown"),
    ],
)
def test_malformed_policy_rows_are_rejected(tmp_path, field, value):
    """Reasons must be strings, categories supported and counts positive integers."""
    row = dict(
        path="services/api/src/example.py",
        symbol="poll",
        kind="loop-sleep",
        count=1,
        category="outstanding",
        reason="Existing poll awaits removal.",
    )
    row[field] = value
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"version": 1, "sites": [row]}))
    with pytest.raises(ValueError, match="invalid polling policy row"):
        policy.read_policy(path)


def test_duplicate_rows_and_unsupported_version_are_rejected(tmp_path):
    """Duplicate allowances and unknown ledger versions cannot enter the ratchet."""
    row = dict(
        path="services/api/src/example.py",
        symbol="poll",
        kind="loop-sleep",
        count=1,
        category="outstanding",
        reason="Existing poll awaits removal.",
    )
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"version": 1, "sites": [row, row]}))
    with pytest.raises(ValueError, match="invalid polling policy row"):
        policy.read_policy(path)
    path.write_text(json.dumps({"version": 2, "sites": [row]}))
    with pytest.raises(ValueError, match="unsupported polling policy version"):
        policy.read_policy(path)


def test_scanner_limits_are_visible() -> None:
    """Leave dynamic aliases and indirect recursion for code review."""
    assert not policy.scan_source(
        "services/api/src/example.py",
        "pause = asyncio.sleep\nasync def poll():\n while True:\n  await pause(1)\n",
    )
    assert not policy.scan_source(
        "services/zero/src/example.ts",
        "function poll() { setTimeout(scheduleAgain, 1000); }",
    )


def test_runtime_polling_inventory_matches_reviewed_rows() -> None:
    """Prevent new runtime waits while the explicitly outstanding sites are removed."""
    assert not policy.violations(
        policy.inventory(policy.ROOT), policy.read_policy(policy.POLICY)
    )


@pytest.mark.parametrize(
    "source",
    [
        "const poll = function tick() { setTimeout(tick, 1000); };",
        "const poll = function tick() { setTimeout(poll, 1000); };",
        "const poll = ({id}) => { setTimeout(() => poll({id}), 1000); };",
        "function poll({id}) { setTimeout(() => poll({id}), 1000); }",
        "const poll = function tick({id}) { setTimeout(() => tick({id}), 1000); };",
    ],
)
def test_common_function_bindings_keep_recursive_timers(source):
    """Assigned names, internal names and flat destructuring retain direct recursion."""
    sites = policy.scan_source("services/zero/src/example.ts", source)
    assert (
        sum(count for site, count in sites.items() if site.kind == "recursive-timeout")
        == 1
    )


def test_function_ownership_preserves_callback_parameter_types():
    """The studio retry helper retains its owner with function-typed arguments."""
    source = (
        "function readWithRetries(read: () => Promise<void>, stopped: () => boolean) "
        "{ setTimeout(() => readWithRetries(read, stopped), 1000); }"
    )
    assert policy.scan_source("web/src/example.ts", source) == Counter(
        {policy.Site("web/src/example.ts", "readWithRetries", "recursive-timeout"): 1}
    )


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


def test_actual_custom_dockerfile_is_a_scanner_and_gate_input():
    """The checked-in production toolchain Dockerfile has the same guard as images."""
    path = "infra/runner-builder/toolchain.Dockerfile"
    assert (policy.ROOT / path).is_file()
    assert policy.runtime_source(path)
    assert (
        "cli/tests/test_polling_policy.py"
        in run_touched_tests._shared_guard_readers(path)
    )


@pytest.mark.parametrize("value,count", [("true", 1), ("false", 0)])
def test_space_separated_docker_environment(value, count):
    """Docker ENV key value declarations enable the same setting as key=value."""
    sites = policy.scan_source(
        "images/example/Dockerfile", f"ENV WATCHFILES_FORCE_POLLING {value}\n"
    )
    assert sum(sites.values()) == count


@pytest.mark.parametrize(
    "source",
    [
        "while true; do echo '# waiting'; sleep 1; done",
        'while true; do echo "# waiting"; sleep 1; done # comment',
    ],
)
def test_quoted_shell_hashes_do_not_hide_waits(source):
    """A quoted hash does not start a shell comment or swallow later commands."""
    assert sum(policy.shell_sites("infra/example.sh", source).values()) == 1


@pytest.mark.parametrize(
    "source,count",
    [
        ('while true; do echo "done"; read_state; sleep 5; done', 1),
        ('while true; do echo "sleep 5 done"; sleep 5; sleep 10; done', 2),
        ('echo "while true; do sleep 5; done"', 0),
        ('while true; do sleep "5"; done', 1),
        ('while true; do echo "done\nstill data"; sleep 5; done', 1),
        ('echo "while true; do\nsleep 5; done"', 0),
        ('echo "$(while true; do sleep "5"; done)"', 1),
        ('echo "$(echo "$(while true; do sleep 5; done)")"', 1),
        ('echo "$(echo "done"; while true; do sleep 5; done)"', 1),
        ("echo '$(while true; do sleep 5; done)'", 0),
        (r'while true; do echo "say \"done\""; sleep 5; done', 1),
    ],
)
def test_shell_loop_keywords_inside_quoted_data_are_ignored(source, count):
    """Ignore shell syntax in quoted arguments while counting real delayed loops."""
    assert sum(policy.shell_sites("infra/example.sh", source).values()) == count


@pytest.mark.parametrize(
    "body,count",
    [
        ('while true; do\n  echo "done\n  still data"\n  sleep 5\ndone', 1),
        ('echo "while true; do\nsleep 5; done"', 0),
    ],
)
def test_yaml_shell_blocks_keep_their_own_quote_context(body, count):
    """Workflow titles cannot open shell quotes across multiline run blocks."""
    source = (
        "steps:\n  - name: Wait for worker's readiness\n    run: |\n"
        + "".join(f"      {line}\n" for line in body.splitlines())
        + "  - name: Report worker's readiness\n    run: echo ready\n"
    )
    sites = policy.shell_sites(".github/workflows/example.yml", source)
    assert sum(sites.values()) == count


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


@pytest.mark.parametrize("commented", [False, True])
def test_javascript_template_shell_commands(commented):
    """Literal template shell commands count; the same text in a comment does not."""
    source = "const script = `while true; do sleep 1; done`;"
    sites = policy.scan_source(
        "scripts/example.mjs", ("// " if commented else "") + source
    )
    assert sum(
        count for site, count in sites.items() if site.kind == "shell-loop-sleep"
    ) == (0 if commented else 1)


@pytest.mark.parametrize(
    "name",
    ["ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS", "ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS"],
)
def test_zero_environment_word_undefined_is_not_a_disabled_interval(name):
    """Environment text is parsed as a numeric interval, not JavaScript undefined."""
    assert (
        sum(policy.scan_source("infra/example.yaml", f"{name}: undefined").values())
        == 1
    )


@pytest.mark.parametrize("header", ["for await (const item of stream)", "do"])
@pytest.mark.parametrize(
    "call,kind", [("sleep(1)", "loop-sleep"), ("setTimeout(read, 1)", "loop-timeout")]
)
def test_javascript_block_loop_forms(header, call, kind):
    """Async iteration and do-while blocks repeat their direct waits."""
    source = f"{header} {{ await {call}; }}" + (
        " while (pending());" if header == "do" else ""
    )
    assert policy.scan_source("scripts/example.mjs", source) == Counter(
        {policy.Site("scripts/example.mjs", "<module>", kind): 1}
    )


@pytest.mark.parametrize(
    "callback,count",
    [
        ("poll", 1),
        ("() => poll()", 1),
        ("() => consume(poll)", 0),
        ("() => poll", 0),
        ("() => other.poll()", 0),
        ("consume, poll()", 0),
    ],
)
def test_recursive_timeouts_require_callback_invocation(callback, count):
    """Passing a function object or invoking it as the delay is not recursion."""
    source = f"function poll() {{ setTimeout({callback}, 1000); }}"
    assert sum(policy.scan_source("scripts/example.mjs", source).values()) == count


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


@pytest.mark.parametrize(
    "source,count",
    [
        ("until ready; do sleep 1; done", 1),
        ("for item in items; do sleep 1; done", 1),
        ("while test -n ${value#prefix}; do\n sleep 1\ndone", 1),
        ("while :; do echo done; sleep 1; done", 1),
        ("while :; do echo sleep; done", 0),
        (r"while :; do \bsleep\b; done", 0),
    ],
)
def test_shell_commands_and_parameter_hashes(source, count):
    """Only command-position keywords alter loops; parameter hashes remain data."""
    assert sum(policy.shell_sites("scripts/example.sh", source).values()) == count


@pytest.mark.parametrize(
    "source",
    [
        '[tasks.poll]\nrun = "while :; do sleep 1; done"\n',
        "[tasks.poll]\nrun = 'while :; do sleep 1; done'\n",
        '[tasks.poll]\nrun = """\nwhile :; do\nsleep 1\ndone\n"""\n',
        "[tasks.poll]\nrun = '''\nwhile :; do\nsleep 1\ndone\n'''\n",
        '[tasks.poll]\nrun = ["echo ready", "while :; do sleep 1; done"]\n',
        'run = "while :; do sleep 1; done"\n',
    ],
)
def test_toml_run_values_are_shell_commands(source):
    """Task strings and component commands execute after TOML removes quotes."""
    assert sum(policy.scan_source("infra/tasks.toml", source).values()) == 1


@pytest.mark.parametrize(
    "value",
    [
        '"while :; do echo \\"done\\"; sleep 1; done"',
        "'while :; do echo ''done''; sleep 1; done'",
        "while :; do sleep 1; done",
    ],
)
def test_yaml_run_values_are_shell_commands(value):
    """Workflow scalar quotes surround the command, not its shell arguments."""
    sites = policy.scan_source(".github/workflows/example.yml", f"run: {value}\n")
    assert sum(sites.values()) == 1


@pytest.mark.parametrize("operator", ["==", "===", "!=", "!=="])
def test_setting_comparisons_are_not_assignments(operator):
    """Checks of a polling option do not enable a scheduler."""
    assert not policy.scan_source(
        "scripts/example.mjs", f"WATCHFILES_FORCE_POLLING {operator} false"
    )


def test_deployment_poll_interval_is_inventoried():
    """Temporal's literal dynamic-config interval declares recurring file reads."""
    assert policy.scan_source(
        "infra/service.yaml", "dynamicConfigClient:\n  pollInterval: 60s\n"
    ) == Counter(
        {policy.Site("infra/service.yaml", "pollInterval", "polling-config"): 1}
    )


@pytest.mark.parametrize(
    "path",
    [
        "catalog/mcp/clock/server.py",
        "catalog/mcp/notes/component.toml",
        "images/minimal/runtime/ge-entrypoint",
        "images/minimal/mcp/echo/run",
    ],
)
def test_shipped_catalog_and_extensionless_scripts_select_guard(path):
    """The source catalog and image launchers share inventory and gate coverage."""
    assert policy.runtime_source(path)
    assert (
        "cli/tests/test_polling_policy.py"
        in run_touched_tests._shared_guard_readers(path)
    )


def test_extensionless_shebang_sources_use_the_inventory_root(tmp_path, monkeypatch):
    """Only executable shell inputs enter the inventory among extensionless data."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    script = tmp_path / "images/new/run"
    script.parent.mkdir(parents=True)
    script.write_text("#!/usr/bin/env bash\nwhile :; do sleep 1; done\n")
    data = script.with_name("roots")
    data.write_text("/state\n")
    guard = tmp_path / "cli/tests/test_polling_policy.py"
    guard.parent.mkdir(parents=True)
    guard.touch()
    subprocess.run(["git", "add", "images/new/run"], cwd=tmp_path, check=True)
    monkeypatch.chdir(tmp_path)
    assert policy.runtime_source("images/new/run")
    assert not policy.runtime_source("images/new/roots")
    assert (
        "cli/tests/test_polling_policy.py"
        in run_touched_tests._shared_guard_readers("images/new/run")
    )
    assert policy.inventory(tmp_path) == Counter(
        {policy.Site("images/new/run", "<shell>", "shell-loop-sleep"): 1}
    )
    assert not policy.runtime_source("catalog/datasets/example.py")


@pytest.mark.parametrize("version", [True, 1.0])
def test_policy_version_requires_an_integer(tmp_path, version):
    """Boolean and floating metadata are not the version-one integer schema."""
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"version": version, "sites": []}))
    with pytest.raises(ValueError, match="unsupported polling policy version"):
        policy.read_policy(path)


def test_inventory_cli_prints_json_without_editing_policy():
    """The documented inventory command prints candidate rows without allowances."""
    before = policy.POLICY.read_bytes()
    result = subprocess.run(
        [sys.executable, str(policy.ROOT / "scripts/polling_policy.py"), "--inventory"],
        cwd=policy.ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    rows = json.loads(result.stdout)
    assert rows and all(set(row) == {"path", "symbol", "kind", "count"} for row in rows)
    assert all(type(row["count"]) is int and row["count"] > 0 for row in rows)
    assert rows == sorted(
        rows, key=lambda row: (row["path"], row["symbol"], row["kind"])
    )
    assert policy.POLICY.read_bytes() == before


def test_javascript_jsx_apostrophe_does_not_hide_later_timer():
    """A JSX apostrophe cannot open a string extending into the next line."""
    source = (
        "const text = <p>You can't do this</p>\n"
        "setInterval(read, 1000)\nconst text2 = 'example'"
    )
    assert policy.scan_source("web/src/example.tsx", source) == Counter(
        {policy.Site("web/src/example.tsx", "<module>", "interval"): 1}
    )


@pytest.mark.parametrize("params", ["()", "(\n value: () => number,\n)"])
def test_adjacent_arrow_functions_keep_their_own_bodies(params):
    """An earlier expression arrow does not own a later recursive block arrow."""
    source = (
        f"const identity = (x) => x\nconst poll = {params} => {{ setTimeout(poll, 1) }}"
    )
    assert policy.scan_source("web/src/example.ts", source) == Counter(
        {policy.Site("web/src/example.ts", "poll", "recursive-timeout"): 1}
    )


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


def test_mise_shorthand_task_runs_shell_command():
    """String task entries are executed; unrelated task metadata is not."""
    source = (
        '[tasks]\npoll = "while true; do sleep 5; done"\n[tasks.build]\n'
        'description = "while true; do sleep 5; done"\nrun = "echo ok"\n'
    )
    assert sum(policy.scan_source("mise.toml", source).values()) == 1


@pytest.mark.parametrize("suffix", ["mts", "cts"])
def test_typescript_module_suffixes_scan_timers(suffix):
    """Both TypeScript module formats scan runtime recurrence."""
    assert (
        sum(
            policy.scan_source(
                f"web/src/example.{suffix}", "setInterval(read, 5)"
            ).values()
        )
        == 1
    )


@pytest.mark.parametrize("suffix", ["mts", "cts"])
def test_typescript_module_suffixes_reach_code_fallback(suffix):
    """The fallback recognizes both TypeScript module suffixes."""
    assert f".{suffix}" in run_touched_tests.CODE_SUFFIXES


def test_astro_frontmatter_and_scripts_scan_runtime_code():
    """Inspect executable blocks without treating rendered prose as code."""
    source = (
        "---\nsetInterval(serverRead, 5)\n---\n"
        "<p>setInterval(example, 5)</p>\n"
        "<script>setInterval(browserRead, 5)</script>\n"
        '<script is:inline>const text = "setInterval(example, 5)"</script>'
    )
    assert sum(policy.scan_source("landing/src/example.astro", source).values()) == 2


def test_astro_click_handler_does_not_inherit_registration_loop():
    """A click handler runs later, but a loop inside the handler still repeats."""
    path = "landing/src/components/CopyCode.astro"
    source = (policy.ROOT / path).read_text()
    assert not policy.scan_source(path, source)
    source = (
        '<script>for (const button of buttons) { button.addEventListener("click", '
        "() => { while (pending()) { setTimeout(read, 1); } }); }</script>"
    )
    assert sum(policy.scan_source(path, source).values()) == 1


def test_javascript_click_handler_does_not_inherit_registration_loop():
    """A one-shot click timer does not run during the registration loop."""
    source = (
        'for (const button of buttons) { button.addEventListener("click", '
        "() => { setTimeout(reset, 1); }); }"
    )
    assert not policy.scan_source("web/src/example.ts", source)


def test_inventory_uses_index_and_ignores_untracked_scratch(tmp_path):
    """Indexed files participate in the inventory; untracked files do not."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "tracked.py").write_text("while True:\n time.sleep(1)\n")
    (scripts / "scratch.py").write_text("while True:\n time.sleep(1)\n")
    subprocess.run(["git", "add", "scripts/tracked.py"], cwd=tmp_path, check=True)
    assert policy.inventory(tmp_path) == Counter(
        {policy.Site("scripts/tracked.py", "<module>", "loop-sleep"): 1}
    )


def test_astro_html_comments_do_not_create_script_candidates():
    """Ignore commented tags while scanning actual scripts and frontmatter."""
    source = (
        '---\nconst x = "<!--"; setInterval(read, 1)\n---\n'
        "<!-- <script>setInterval(read, 1)</script> -->\n"
        "<script>setInterval(read, 1)</script>"
    )
    assert sum(policy.scan_source("landing/src/example.astro", source).values()) == 2


def test_yaml_apostrophes_do_not_keep_commented_configuration():
    """A plain scalar apostrophe cannot quote a later YAML comment."""
    source = (
        "- name: Wait for worker's readiness\n"
        "  # ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS: 5 is forbidden\n"
        "- name: Report worker's readiness\n"
        "  WATCHFILES_FORCE_POLLING: true\n"
    )
    assert policy.scan_source("infra/example.yaml", source) == Counter(
        {
            policy.Site(
                "infra/example.yaml", "WATCHFILES_FORCE_POLLING", "polling-config"
            ): 1
        }
    )


def test_typescript_type_members_are_not_runtime_settings():
    """Simple type declarations do not schedule runtime intervals."""
    source = (
        "type Options = { refetchInterval: number };\n"
        "interface Config { pollInterval: number }\n"
        "const query = { refetchInterval: 1000 };\n"
        "const config = { pollInterval: 5 };\n"
    )
    assert policy.scan_source("web/src/example.ts", source) == Counter(
        {
            policy.Site("web/src/example.ts", "<module>", "refetch-interval"): 1,
            policy.Site("web/src/example.ts", "pollInterval", "polling-config"): 1,
        }
    )


@pytest.mark.parametrize("function", ["function ()", "function()"])
def test_anonymous_function_callbacks_are_deferred(function):
    """Callbacks registered in a loop execute later; inner loops still repeat."""
    source = (
        'for (const b of buttons) { b.addEventListener("click", '
        f"{function} {{ setTimeout(reset, 1); }}); }}"
    )
    assert not policy.scan_source("web/src/example.ts", source)
    nested = source.replace(
        "setTimeout(reset, 1);", "while (pending()) { setTimeout(reset, 1); }"
    )
    assert sum(policy.scan_source("web/src/example.ts", nested).values()) == 1
    immediate = (
        f"for (const b of buttons) {{ ({function} {{ setTimeout(reset, 1); }})(); }}"
    )
    assert sum(policy.scan_source("web/src/example.ts", immediate).values()) == 1


@pytest.mark.parametrize("executor", ["function(resolve)", "(resolve) =>"])
def test_promise_executor_inherits_loop_scope(executor):
    """A Promise executor runs immediately within its enclosing loop."""
    source = (
        f"while (pending()) {{ await new Promise({executor} "
        "{ setTimeout(resolve, 1); }); }"
    )
    assert sum(policy.scan_source("web/src/example.ts", source).values()) == 1


def test_assigned_javascript_regex_is_not_a_timer():
    """Mask simple assigned regex literals without hiding division or real timers."""
    source = (
        "const pattern = /setInterval(read, 1000)/; "
        "const ratio = total / count; setInterval(read, 1);"
    )
    assert sum(policy.scan_source("web/src/example.ts", source).values()) == 1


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


def test_shell_function_body_has_independent_loop_scope():
    """A deferred function does not inherit its definition's enclosing loop."""
    source = "while read x; do later() { sleep 1; }; done"
    assert not policy.shell_sites("infra/example.sh", source)
    source = "while read x; do later() { while true; do sleep 1; done; }; done"
    assert policy.shell_sites("infra/example.sh", source) == Counter(
        {policy.Site("infra/example.sh", "<shell>.later", "shell-loop-sleep"): 1}
    )


def test_shell_loop_after_one_line_function_has_outer_owner():
    """A closed one-line function does not own a following loop."""
    source = "mark() { stat file; }\nwhile changed; do sleep 1; done\n"
    assert policy.shell_sites("infra/example.sh", source) == Counter(
        {policy.Site("infra/example.sh", "<shell>", "shell-loop-sleep"): 1}
    )


@pytest.mark.parametrize("wrapper", ["command", "env", "time"])
def test_shell_execution_wrappers_keep_waits_visible(wrapper):
    """Shell command wrappers do not conceal a delayed loop command."""
    assert (
        sum(
            policy.shell_sites(
                "infra/example.sh", f"while true; do {wrapper} sleep 1; done"
            ).values()
        )
        == 1
    )
    assert not policy.shell_sites("infra/example.sh", f"echo {wrapper} sleep 1")


@pytest.mark.parametrize("option", ["-v", "-V"])
def test_shell_command_lookup_does_not_wait(option):
    """Command lookup describes sleep without executing it."""
    source = f"while read item; do command {option} sleep; done"
    assert not policy.shell_sites("infra/example.sh", source)


def test_shell_environment_assignments_keep_wrapped_waits_visible():
    """Environment options and assignments can precede the real command."""
    assert (
        sum(
            policy.shell_sites(
                "infra/example.sh", "while true; do env -i RATE=1 sleep 1; done"
            ).values()
        )
        == 1
    )


def test_terraform_cloud_scheduler_resource_and_cadence():
    """Only actual scheduler resources count, with the declared schedule in the key."""
    source = (
        '# resource "google_cloud_scheduler_job" "example" { schedule = "* * * * *" }\n'
        'resource "google_cloud_run_v2_job" "example" { schedule = "* * * * *" }\n'
        'resource "google_cloud_scheduler_job" "poll" {\n schedule = "0 */6 * * *"\n}\n'
    )
    path = "infra/example.tf"
    assert policy.scan_source(path, source) == Counter(
        {
            policy.Site(
                path, "google_cloud_scheduler_job.poll[0 */6 * * *]", "schedule"
            ): 1
        }
    )
    assert policy.violations(
        policy.scan_source(path, source.replace("0 */6", "5 */6")),
        dict(policy.scan_source(path, source)),
    )


@pytest.mark.parametrize(
    "path",
    [
        "infra/zero/env.example",
        "infra/example/.env",
        "infra/example/.env.example",
        "infra/example/main.tf",
    ],
)
def test_deployment_templates_select_polling_guard(path, tmp_path):
    """Deployment templates share scanner and affected-surface selection."""
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_text("WATCHFILES_FORCE_POLLING=true\n")
    assert policy.runtime_source(path, root=tmp_path)
    assert (
        "cli/tests/test_polling_policy.py"
        in run_touched_tests.touched_surfaces([path])[0]
    )


def test_catalog_runtime_file_reaches_final_gate_routing():
    """The catalog owner selects the guard and does not remain unmapped code."""
    path = "catalog/mcp/clock/server.py"
    roots, _, unknown = run_touched_tests.touched_surfaces([path])
    assert "cli/tests/test_polling_policy.py" in roots
    assert path not in unknown


@pytest.mark.parametrize(
    "path,source,kind,count",
    [
        (
            "infra/check.sh",
            "while sleep 5; do read_state; done\n",
            "shell-loop-sleep",
            1,
        ),
        (
            "infra/check.sh",
            "while echo sleep; do read_state; done\n",
            "shell-loop-sleep",
            0,
        ),
        (
            "images/base.Dockerfile",
            "RUN while true; do sleep 1; done\n",
            "shell-loop-sleep",
            1,
        ),
        (
            "images/base.Dockerfile",
            "CMD while true; do sleep 1; done\n",
            "shell-loop-sleep",
            1,
        ),
        (
            "images/base.Dockerfile",
            "ENTRYPOINT while true; do sleep 1; done\n",
            "shell-loop-sleep",
            1,
        ),
        (
            "infra/check.sh",
            "while true; do delay=$((sleep + 1)); done\n",
            "shell-loop-sleep",
            0,
        ),
        (
            "infra/check.sh",
            "while true; do echo $(sleep 1); done\n",
            "shell-loop-sleep",
            1,
        ),
        (
            "infra/check.sh",
            "while true; do delay=$(( $(sleep 1) + 1 )); done\n",
            "shell-loop-sleep",
            1,
        ),
        (
            "infra/compose.yaml",
            "command: [sh, -c, 'while true; do sleep 5; done']\n",
            "shell-loop-sleep",
            1,
        ),
        (
            "infra/compose.yaml",
            "description: 'while true; do sleep 5; done'\n",
            "shell-loop-sleep",
            0,
        ),
        (
            "scripts/check.ts",
            "while (pending()) { await new Promise(async resolve => { "
            "setTimeout(resolve, 1000); }); }",
            "loop-timeout",
            1,
        ),
        (
            "infra/check.timer",
            "[Timer]\nOnBootSec=2min\nOnUnitActiveSec=5min\n",
            "schedule",
            1,
        ),
        (
            "infra/compose.yaml",
            "services:\n  web:\n    healthcheck:\n"
            "      test: [CMD, curl, /ready]\n      interval: 30s\n",
            "healthcheck",
            1,
        ),
        (
            "infra/compose.yaml",
            "services:\n  web:\n    healthcheck:\n"
            "      test: [CMD, curl, /ready]\n      disable: true\n",
            "healthcheck",
            0,
        ),
    ],
)
def test_deployment_and_loop_syntax_keeps_executable_waits(path, source, kind, count):
    """Scan executed waits and cadences without counting literal shell text."""
    sites = policy.scan_source(path, source)
    assert sum(value for site, value in sites.items() if site.kind == kind) == count


def test_deployment_cadence_and_probe_changes_reach_the_guard():
    """Timer cadence and Compose probe identity are part of each reviewed site."""
    timer = "infra/check.timer"
    assert run_touched_tests.polling_runtime_source(timer)
    assert policy.scan_source(
        timer, "[Timer]\nOnUnitActiveSec=5min\n"
    ) != policy.scan_source(timer, "[Timer]\nOnUnitActiveSec=10min\n")
    path = "infra/compose.yaml"
    base = (
        "services:\n  web:\n    healthcheck:\n"
        "      test: [CMD, curl, /ready]\n      interval: 30s\n"
    )
    assert policy.scan_source(path, base) != policy.scan_source(
        path, base.replace("/ready", "/other")
    )
    assert policy.scan_source(path, base) != policy.scan_source(
        path, base.replace("30s", "45s")
    )


@pytest.mark.parametrize("path", ["mise.toml", "infra/job.tf"])
def test_quoted_descriptions_do_not_enable_polling_in_toml_or_terraform(path):
    """A quoted example does not set an actual polling variable."""
    source = 'description = "Example: WATCHFILES_FORCE_POLLING=true"\n'
    assert not policy.scan_source(path, source)


def test_toml_run_command_keeps_quoted_executable_setting():
    """Decoded task commands still expose actual polling assignments."""
    source = '[tasks.watch]\nrun = "WATCHFILES_FORCE_POLLING=true ./watch"\n'
    assert policy.Site("mise.toml", "WATCHFILES_FORCE_POLLING", "polling-config") in (
        policy.scan_source("mise.toml", source)
    )
    multiline = '[tasks.watch]\nrun = """\nWATCHFILES_FORCE_POLLING=true ./watch\n"""\n'
    assert sum(policy.scan_source("mise.toml", multiline).values()) == 1


@pytest.mark.parametrize(
    "source,count",
    [
        ("while true; do /usr/bin/sleep 1; done\n", 1),
        ("while /bin/sleep 1; do read_state; done\n", 1),
        ("while true; do echo /usr/bin/sleep; done\n", 0),
    ],
)
def test_path_qualified_shell_sleep_at_command_position(source, count):
    """Literal paths identify sleep only where a command executes."""
    assert sum(policy.scan_source("infra/check.sh", source).values()) == count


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
    "test_value,disabled,count",
    [
        ("\n        - CMD\n        - curl\n        - /ready", "", 1),
        ('["NONE"]', "", 0),
        ("\n        - 'NONE'", "", 0),
        ("[CMD, curl, /ready]", "      disable: true # intentionally off\n", 0),
    ],
)
def test_compose_healthcheck_multiline_and_disabled_forms(test_value, disabled, count):
    """Track actual probes, including multiline lists, and ignore disabled checks."""
    source = (
        "services:\n  web:\n    healthcheck:\n"
        f"      test: {test_value}\n{disabled}      interval: 30s\n"
    )
    sites = policy.scan_source("infra/compose.yaml", source)
    assert (
        sum(value for site, value in sites.items() if site.kind == "healthcheck")
        == count
    )
    if count:
        assert sites != policy.scan_source(
            "infra/compose.yaml", source.replace("/ready", "/other")
        )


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
