"""Verify JavaScript polling candidates and their execution scopes."""

import json
import subprocess
import sys
from collections import Counter

import pytest

from scripts import polling_policy as policy
from scripts.polling_guard import javascript
from scripts.polling_guard.common import Site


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
    sites = javascript.scan_javascript("services/zero/src/example.ts", source)
    assert sum(value for site, value in sites.items() if site.kind == kind) == 1


def test_javascript_deadlines_and_comment_examples_are_not_recurrence() -> None:
    """Leave one-shot aborts, disabled query intervals and comment examples alone."""
    source = """
    // setInterval(read, 5);
    const example = 'setInterval(read, 5)';
    function request() { setTimeout(() => abort(), 5000); }
    const query = { refetchInterval: false as const };
    """
    assert not javascript.scan_javascript("web/src/example.ts", source)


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
    assert (
        sum(javascript.scan_javascript("web/src/example.ts", source).values()) == count
    )


def test_template_mask_preserves_offsets_and_function_owner():
    """Multiline template masking keeps offsets and timer ownership stable."""
    source = "function poll() {\n const x = `head\n${setInterval(read, 1)}\ntail`;\n}"
    masked = javascript.mask_javascript(source)
    assert len(masked) == len(source)
    assert [i for i, char in enumerate(masked) if char == "\n"] == [
        i for i, char in enumerate(source) if char == "\n"
    ]
    assert javascript.scan_javascript("web/src/example.ts", source) == Counter(
        {Site("web/src/example.ts", "poll", "interval"): 1}
    )


def test_nested_javascript_declarations_are_not_loop_timeouts():
    """Defining a callback in a loop does not execute its one-shot timer."""
    source = (
        "for (const item of items) { "
        "function later() { setTimeout(done, 1000); } callbacks.push(later); }"
    )
    assert not javascript.scan_javascript("services/zero/src/example.ts", source)


def test_function_ownership_preserves_callback_parameter_types():
    """The studio retry helper retains its owner with function-typed arguments."""
    source = (
        "function readWithRetries(read: () => Promise<void>, stopped: () => boolean) "
        "{ setTimeout(() => readWithRetries(read, stopped), 1000); }"
    )
    assert javascript.scan_javascript("web/src/example.ts", source) == Counter(
        {Site("web/src/example.ts", "readWithRetries", "recursive-timeout"): 1}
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
    assert javascript.scan_javascript("scripts/example.mjs", source) == Counter(
        {Site("scripts/example.mjs", "<module>", kind): 1}
    )


@pytest.mark.parametrize("header", ["while (pending())", "for (const item of items)"])
@pytest.mark.parametrize(
    "call,kind", [("sleep(1)", "loop-sleep"), ("setTimeout(read, 1)", "loop-timeout")]
)
def test_javascript_unbraced_loop_body(header, call, kind):
    """A simple unbraced loop repeats its direct wait but not the next statement."""
    source = f"{header} {call}; setTimeout(done, 1);"
    assert javascript.scan_javascript("scripts/example.mjs", source) == Counter(
        {Site("scripts/example.mjs", "<module>", kind): 1}
    )


def test_expression_callback_does_not_inherit_registration_loop():
    """Only a deferred callback's own loop can repeat its one-shot timer."""
    source = (
        'for (const b of buttons) { b.addEventListener("click", '
        "() => setTimeout(reset, delay(1, 2))); setTimeout(next, 1); }"
    )
    assert javascript.scan_javascript("web/src/example.ts", source) == Counter(
        {Site("web/src/example.ts", "<module>", "loop-timeout"): 1}
    )


@pytest.mark.parametrize(
    "source",
    [
        "const poll = async <T>(state: T) => { setTimeout(() => poll(state), 1); };",
        "const poll = <T>(state: T) => setTimeout(() => poll(state), 1);",
    ],
)
def test_generic_arrow_owns_direct_recursive_timeout(source):
    """Type parameters do not hide the owner of its own recurring callback."""
    assert javascript.scan_javascript("web/src/example.ts", source) == Counter(
        {Site("web/src/example.ts", "poll", "recursive-timeout"): 1}
    )


@pytest.mark.parametrize(
    "body",
    [
        "new Promise(resolve => setTimeout(resolve, 1))",
        "(() => setTimeout(read, 1))()",
        "(() => { setTimeout(read, 1); })()",
    ],
)
def test_immediate_expression_callbacks_keep_loop_scope(body):
    """Promise executors and invoked arrows run within the enclosing loop."""
    source = f"while (pending()) {{ {body}; }}"
    assert javascript.scan_javascript("web/src/example.ts", source) == Counter(
        {Site("web/src/example.ts", "<module>", "loop-timeout"): 1}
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
    assert (
        sum(javascript.scan_javascript("scripts/example.mjs", source).values()) == count
    )


def test_javascript_jsx_apostrophe_does_not_hide_later_timer():
    """A JSX apostrophe cannot open a string extending into the next line."""
    source = (
        "const text = <p>You can't do this</p>\n"
        "setInterval(read, 1000)\nconst text2 = 'example'"
    )
    assert javascript.scan_javascript("web/src/example.tsx", source) == Counter(
        {Site("web/src/example.tsx", "<module>", "interval"): 1}
    )


@pytest.mark.parametrize("params", ["()", "(\n value: () => number,\n)"])
def test_adjacent_arrow_functions_keep_their_own_bodies(params):
    """An earlier expression arrow does not own a later recursive block arrow."""
    source = (
        f"const identity = (x) => x\nconst poll = {params} => {{ setTimeout(poll, 1) }}"
    )
    assert javascript.scan_javascript("web/src/example.ts", source) == Counter(
        {Site("web/src/example.ts", "poll", "recursive-timeout"): 1}
    )


@pytest.mark.parametrize("suffix", ["mts", "cts"])
def test_typescript_module_suffixes_scan_timers(suffix):
    """Both TypeScript module formats scan runtime recurrence."""
    assert (
        sum(
            javascript.scan_javascript(
                f"web/src/example.{suffix}", "setInterval(read, 5)"
            ).values()
        )
        == 1
    )


def test_astro_frontmatter_and_scripts_scan_runtime_code():
    """Inspect executable blocks without treating rendered prose as code."""
    source = (
        "---\nsetInterval(serverRead, 5)\n---\n"
        "<p>setInterval(example, 5)</p>\n"
        "<script>setInterval(browserRead, 5)</script>\n"
        '<script is:inline>const text = "setInterval(example, 5)"</script>'
    )
    assert (
        sum(javascript.scan_javascript("landing/src/example.astro", source).values())
        == 2
    )


def test_astro_click_handler_does_not_inherit_registration_loop():
    """A click handler runs later, but a loop inside the handler still repeats."""
    path = "landing/src/components/CopyCode.astro"
    source = (policy.ROOT / path).read_text()
    assert not javascript.scan_javascript(path, source)
    source = (
        '<script>for (const button of buttons) { button.addEventListener("click", '
        "() => { while (pending()) { setTimeout(read, 1); } }); }</script>"
    )
    assert sum(javascript.scan_javascript(path, source).values()) == 1


def test_javascript_click_handler_does_not_inherit_registration_loop():
    """A one-shot click timer does not run during the registration loop."""
    source = (
        'for (const button of buttons) { button.addEventListener("click", '
        "() => { setTimeout(reset, 1); }); }"
    )
    assert not javascript.scan_javascript("web/src/example.ts", source)


def test_astro_html_comments_do_not_create_script_candidates():
    """Ignore commented tags while scanning actual scripts and frontmatter."""
    source = (
        '---\nconst x = "<!--"; setInterval(read, 1)\n---\n'
        "<!-- <script>setInterval(read, 1)</script> -->\n"
        "<script>setInterval(read, 1)</script>"
    )
    assert (
        sum(javascript.scan_javascript("landing/src/example.astro", source).values())
        == 2
    )


@pytest.mark.parametrize("function", ["function ()", "function()"])
def test_anonymous_function_callbacks_are_deferred(function):
    """Callbacks registered in a loop execute later; inner loops still repeat."""
    source = (
        'for (const b of buttons) { b.addEventListener("click", '
        f"{function} {{ setTimeout(reset, 1); }}); }}"
    )
    assert not javascript.scan_javascript("web/src/example.ts", source)
    nested = source.replace(
        "setTimeout(reset, 1);", "while (pending()) { setTimeout(reset, 1); }"
    )
    assert sum(javascript.scan_javascript("web/src/example.ts", nested).values()) == 1
    immediate = (
        f"for (const b of buttons) {{ ({function} {{ setTimeout(reset, 1); }})(); }}"
    )
    assert (
        sum(javascript.scan_javascript("web/src/example.ts", immediate).values()) == 1
    )


@pytest.mark.parametrize("executor", ["function(resolve)", "(resolve) =>"])
def test_promise_executor_inherits_loop_scope(executor):
    """A Promise executor runs immediately within its enclosing loop."""
    source = (
        f"while (pending()) {{ await new Promise({executor} "
        "{ setTimeout(resolve, 1); }); }"
    )
    assert sum(javascript.scan_javascript("web/src/example.ts", source).values()) == 1


def test_assigned_javascript_regex_is_not_a_timer():
    """Mask simple assigned regex literals without hiding division or real timers."""
    source = (
        "const pattern = /setInterval(read, 1000)/; "
        "const ratio = total / count; setInterval(read, 1);"
    )
    assert sum(javascript.scan_javascript("web/src/example.ts", source).values()) == 1


def test_javascript_inventory_is_explicit_and_tracks_only_its_domain(tmp_path):
    """Language selection admits JS/TS/Astro without silently enabling other domains."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for suffix, source in {
        ".py": "while True:\n time.sleep(1)\n",
        ".js": "setInterval(read, 1);",
        ".cts": "setInterval(read, 1);",
        ".astro": "<script>setInterval(read, 1)</script>",
        ".sh": "while :; do read; sleep 1; done",
    }.items():
        (scripts / ("service" + suffix)).write_text(source)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    sites = policy.inventory(tmp_path, language="javascript")
    assert sites == Counter(
        {
            Site("scripts/service" + suffix, "<module>", "interval"): 1
            for suffix in (".js", ".cts", ".astro")
        }
    )
    assert all(site.path.endswith(".py") for site in policy.inventory(tmp_path))


def test_javascript_ledger_removal_and_growth_require_review(tmp_path):
    """Selected JavaScript rows retain exact identity and occurrence checks."""
    row = dict(
        path="scripts/service.mts",
        symbol="<module>",
        kind="interval",
        count=1,
        category="outstanding",
        reason="Existing recurring read awaits conversion.",
    )
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps({"version": 1, "sites": [row]}))
    recorded = policy.read_policy(ledger, language="javascript")
    site = Site(row["path"], row["symbol"], row["kind"])
    assert recorded == {site: 1}
    assert not policy.read_policy(ledger)
    assert not policy.violations(Counter({site: 1}), recorded)
    assert policy.violations(Counter(), recorded)
    assert policy.violations(Counter({site: 2}), recorded)


def test_javascript_cli_inventory_preserves_ledger_and_canonical_identity():
    """Direct script execution selects JavaScript using the shared Site class."""
    before = policy.POLICY.read_bytes()
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(policy.ROOT / "scripts/polling_policy.py"),
            "--language",
            "javascript",
            "--inventory",
        ],
        cwd=policy.ROOT.parent,
        capture_output=True,
        text=True,
        check=True,
    )
    rows = json.loads(result.stdout)
    assert rows and all(
        row["path"].endswith(tuple(javascript.JAVASCRIPT_SUFFIXES | {".astro"}))
        for row in rows
    )
    assert policy.POLICY.read_bytes() == before
    assert javascript.Site is policy.Site


def test_javascript_inventory_matches_reviewed_rows():
    """All supported runtime candidates retain explicitly reviewed ledger rows."""
    assert not policy.violations(
        policy.inventory(policy.ROOT, language="javascript"),
        policy.read_policy(policy.POLICY, language="javascript"),
    )


def test_embedded_shell_and_environment_settings_remain_deferred():
    """Later stages own shell literals and deployment settings inside JS source."""
    source = (
        "exec(`while :; do read; sleep 1; done`); "
        "const ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS = 300;"
    )
    assert not javascript.scan_javascript("scripts/example.ts", source)


@pytest.mark.parametrize(
    "source,expected",
    [
        ("function f() { return /setInterval(read, 1)/.test(x); }", {}),
        (
            "test(/setInterval(read, 1)/); setInterval(read, 1);",
            {("<module>", "interval"): 1},
        ),
        (
            "const x = total / count; setInterval(read, 1);",
            {("<module>", "interval"): 1},
        ),
        (
            "while (pending()) { new Promise<void>((r) => setTimeout(r, 1)); }",
            {("<module>", "loop-timeout"): 1},
        ),
        (
            "while (pending()) { new Promise<void>(function(r) "
            "{ setTimeout(r, 1); }); }",
            {("<module>", "loop-timeout"): 1},
        ),
        (
            "const poll = () => (\n setTimeout(poll, 1)\n);",
            {("poll", "recursive-timeout"): 1},
        ),
        ("while (await sleep(1)) { read(); }", {("<module>", "loop-sleep"): 1}),
        (
            "for (init(); pending(); await sleep(1)) { read(); }",
            {("<module>", "loop-sleep"): 1},
        ),
        ("for (await sleep(1); pending(); update()) { read(); }", {}),
        ("for (const x of await sleep(1)) { read(); }", {}),
        (
            "while (pending()) { (function wait() { setTimeout(read, 1); })(); }",
            {("wait", "loop-timeout"): 1},
        ),
        (
            "while (pending()) { (async () => { setTimeout(read, 1); })(); }",
            {("<module>", "loop-timeout"): 1},
        ),
        ("const help = <p>setInterval(read, 1) refetchInterval: 1000</p>;", {}),
        (
            "const help = <p>text {setInterval(read, 1)}</p>;",
            {("<module>", "interval"): 1},
        ),
        (
            "function first() { return {refetchInterval: 1000}; }",
            {("first", "refetch-interval"): 1},
        ),
        (
            "while (pending()) [1, 2].forEach(() => setTimeout(read, 1));",
            {("<module>", "loop-timeout"): 1},
        ),
        ("while (pending()) items.map(() => setTimeout(read, 1));", {}),
        (
            "const refetchInterval = 1000; useQuery({refetchInterval});",
            {("<module>", "refetch-interval"): 1},
        ),
        ("const refetchInterval = false; useQuery({refetchInterval});", {}),
        ("function poll(poll) { setTimeout(poll, 1); }", {}),
        ("function setInterval(callback, delay) { callback(); }", {}),
        ("class Clock { setInterval(callback, delay) { callback(); } }", {}),
        ("do await sleep(1); while (pending());", {("<module>", "loop-sleep"): 1}),
        (
            "class Client { poll<T>(state: T) "
            "{ setTimeout(() => this.poll(state), 1); } }",
            {("Client.poll", "recursive-timeout"): 1},
        ),
    ],
)
def test_reviewed_javascript_syntax_cases(source, expected):
    """Track bounded syntax cases while retaining adjacent non-recurring behavior."""
    path = "web/src/example.tsx"
    assert javascript.scan_javascript(path, source) == Counter(
        {Site(path, symbol, kind): count for (symbol, kind), count in expected.items()}
    )


def test_refetch_interval_movement_changes_identity():
    """A reviewed query cannot transfer its allowance to a different function."""
    path = "web/src/example.ts"
    first = javascript.scan_javascript(
        path, "function first() { return {refetchInterval: 1000}; }"
    )
    second = javascript.scan_javascript(
        path, "function second() { return {refetchInterval: 1000}; }"
    )
    assert len(policy.violations(second, dict(first))) == 2


@pytest.mark.parametrize(
    "source,count",
    [
        ("function poll() { const poll = other; setTimeout(poll, 1); }", 0),
        ("function poll(poll) {} function next() { setTimeout(next, 1); }", 1),
        ("class C { poll(poll) { setTimeout(() => this.poll(), 1); } }", 1),
        ("const x = <div><p>setInterval(read, 1)</p>{setInterval(read, 1)}</div>;", 1),
        ("const poll = <T>(x: T) => (\n setTimeout(poll, 1)\n);", 1),
        ("while (pending()) { later(() => setTimeout(read, 1)); }", 0),
        ("const refetchInterval = 0; useQuery({refetchInterval});", 0),
        ("useQuery({refetchInterval});", 1),
        ("const refetchInterval = 1000; consume(refetchInterval);", 0),
    ],
)
def test_review_adjacent_javascript_cases(source, count):
    """Keep bounded recognition separate from adjacent deferred and disabled forms."""
    assert (
        sum(javascript.scan_javascript("web/src/example.tsx", source).values()) == count
    )


def test_javascript_cli_check_exit_status(tmp_path):
    """The JavaScript check accepts its ledger and rejects a new runtime timer."""
    import shutil

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for name in (
        "polling_policy.py",
        "polling_guard/__init__.py",
        "polling_guard/common.py",
        "polling_guard/python.py",
        "polling_guard/javascript.py",
        "polling_guard/shell.py",
    ):
        target = tmp_path / "scripts" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(policy.ROOT / "scripts" / name, target)
    (tmp_path / "scripts/polling_policy.json").write_text('{"version": 1, "sites": []}')
    source = tmp_path / "services/demo/src/app.ts"
    source.parent.mkdir(parents=True)
    source.write_text("const value = 1;\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    command = [
        sys.executable,
        str(tmp_path / "scripts/polling_policy.py"),
        "--language",
        "javascript",
    ]
    good = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert good.returncode == 0
    source.write_text("setInterval(read, 1);\n")
    bad = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert bad.returncode == 1
    assert "services/demo/src/app.ts" in bad.stdout


def test_shorthand_disabled_binding_does_not_hide_shadowed_parameter():
    """A disabled outer variable cannot disable a function's dynamic parameter."""
    source = (
        "const refetchInterval = false; function query(refetchInterval) "
        "{ return useQuery({refetchInterval}); }"
    )
    assert javascript.scan_javascript("web/src/example.ts", source) == Counter(
        {Site("web/src/example.ts", "query", "refetch-interval"): 1}
    )


@pytest.mark.parametrize(
    "source,count",
    [
        ("consume(first, refetchInterval, last);", 0),
        ("const { refetchInterval } = options;", 0),
        ("const { refetchInterval: delay } = options;", 0),
        ("function query({refetchInterval}) { return options; }", 0),
        ("const query = ({refetchInterval}) => options;", 0),
        ("const query = { refetchInterval };", 1),
        ("consume(first, { refetchInterval }, last);", 1),
        ("const {nested: { refetchInterval }} = options;", 0),
        ("function query({nested: {refetchInterval}}) { return options; }", 0),
        ("const query = { nested: {refetchInterval} };", 1),
    ],
)
def test_refetch_shorthand_requires_an_object_value(source, count):
    """Reading a name or destructuring a property does not configure a query."""
    assert (
        sum(javascript.scan_javascript("web/src/example.ts", source).values()) == count
    )


def test_jsx_like_strings_do_not_hide_executable_timers():
    """Tag-shaped string literals cannot mask code between them."""
    source = 'const a = "<p>"; setInterval(read, 1); const b = "</p>";'
    assert sum(javascript.scan_javascript("web/src/example.tsx", source).values()) == 1


def test_for_of_iterable_with_semicolons_executes_once():
    """Semicolons inside the iterable do not turn it into a repeated for header."""
    source = (
        "for (const item of (() => { const x = 1; sleep(1); return []; })()) "
        "{ read(item); }"
    )
    assert not javascript.scan_javascript("web/src/example.ts", source)


def test_tag_shaped_string_does_not_consume_a_later_jsx_element():
    """A tag-shaped string cannot prevent masking the later displayed example."""
    source = 'const prefix = "<p>"; const help = <p>setInterval(read, 1)</p>;'
    assert not javascript.scan_javascript("web/src/example.tsx", source)


@pytest.mark.parametrize(
    "source,expected",
    [
        (
            "while (pending()) { [1].forEach(function () { setTimeout(read, 1); }); }",
            {("<module>", "loop-timeout"): 1},
        ),
        (
            "while (pending()) { items.forEach(function () "
            "{ setTimeout(read, 1); }); }",
            {},
        ),
        ("const poll = (poll) => { setTimeout(poll, 1); };", {}),
        (
            "const poll = (other) => { setTimeout(poll, 1); };",
            {("poll", "recursive-timeout"): 1},
        ),
        (
            "function poll() { { const poll = other; } setTimeout(poll, 1); }",
            {("poll", "recursive-timeout"): 1},
        ),
        ("function poll() { { const poll = other; setTimeout(poll, 1); } }", {}),
        ("function poll() { { var poll = other; } setTimeout(poll, 1); }", {}),
        (
            "while (pending()) (() => setTimeout(read, 1))();",
            {("<module>", "loop-timeout"): 1},
        ),
        ("while (pending()) defer(() => setTimeout(read, 1));", {}),
        (
            "const poll = () => enabled\n ? setTimeout(poll, 1) : undefined;",
            {("poll", "recursive-timeout"): 1},
        ),
        (
            "const poll = () => enabled &&\n setTimeout(poll, 1);",
            {("poll", "recursive-timeout"): 1},
        ),
        (
            "const other = () => 1\nconst poll = () => setTimeout(poll, 1);",
            {("poll", "recursive-timeout"): 1},
        ),
        (
            'function start() { button.addEventListener("click", '
            "() => setTimeout(start, 1)); }",
            {},
        ),
        (
            "function poll() { setTimeout(() => poll(), 1); }",
            {("poll", "recursive-timeout"): 1},
        ),
        (
            'const x = <div>{flag ? "}" : setInterval(read, 1)}</div>;',
            {("<module>", "interval"): 1},
        ),
        ('const x = <div>{flag ? "setInterval(read, 1)" : value}</div>;', {}),
    ],
)
def test_second_review_javascript_scopes(source, expected):
    """Distinguish immediate and deferred execution, lexical binding and JSX code."""
    path = "web/src/example.tsx"
    assert javascript.scan_javascript(path, source) == Counter(
        {Site(path, symbol, kind): count for (symbol, kind), count in expected.items()}
    )


@pytest.mark.parametrize("callback", ["(poll) => poll()", "function(poll) { poll(); }"])
def test_timer_callback_parameters_shadow_outer_owner(callback):
    """A callback parameter does not invoke the similarly named outer owner."""
    source = f"function poll() {{ setTimeout({callback}, 1); }}"
    assert not javascript.scan_javascript("web/src/example.ts", source)


def test_jsx_template_brace_does_not_hide_following_timer():
    """Template literal text inside JSX does not close the expression early."""
    source = "const x = <p>{flag ? `}` : setInterval(read, 1)}</p>;"
    assert javascript.scan_javascript("web/src/example.tsx", source) == Counter(
        {Site("web/src/example.tsx", "<module>", "interval"): 1}
    )


def test_returned_callee_callback_is_not_direct_arrow_iife():
    """An invoked return value does not imply its callback argument ran inline."""
    source = "while (pending()) factory()(() => setTimeout(read, 1))();"
    assert not javascript.scan_javascript("web/src/example.ts", source)


@pytest.mark.parametrize(
    "path,source,count",
    [
        (
            "web/a.ts",
            "class Client { static poll() { setTimeout(() => Client.poll(), 1); } }",
            1,
        ),
        (
            "web/a.ts",
            "class Client { static poll() { setTimeout(() => Other.poll(), 1); } }",
            0,
        ),
        (
            "web/a.ts",
            "const client = { poll() { setTimeout(() => client.poll(), 1); } };",
            1,
        ),
        ("web/a.ts", "useQuery({ refetchInterval() { return 1000; } });", 1),
        ("web/a.ts", "function refetchInterval() { return 1000; }", 0),
        ("web/a.ts", "function configure(options: { refetchInterval: number }) {}", 0),
        ("web/a.ts", "type Options<T> = { refetchInterval: number };", 0),
        ("web/a.ts", "interface Options<T> { refetchInterval: number }", 0),
        ("web/a.ts", "const opts = {} as { refetchInterval: number };", 0),
        ("web/a.ts", "builder.while(setTimeout(read, 1));", 0),
        ("web/a.ts", "while (pending()) setTimeout(read, 1);", 1),
        ("web/a.ts", "window.setInterval?.(read, 1);", 1),
        ("web/a.ts", "const value = window.setInterval;", 0),
        (
            "landing/a.astro",
            '<script type="application/json">{"refetchInterval": 1000}</script>',
            0,
        ),
        (
            "landing/a.astro",
            '<script type="text/plain">setInterval(read, 1)</script>',
            0,
        ),
        ("landing/a.astro", '<script type="module">setInterval(read, 1)</script>', 1),
        (
            "landing/a.astro",
            "---\nconst marker = `\n---not a fence\n`;\nsetInterval(read, 1)\n---\n",
            1,
        ),
        (
            "web/a.ts",
            "function poll({ options: { delay } }) "
            "{ setTimeout(() => poll({ options: { delay } }), delay); }",
            1,
        ),
        (
            "web/a.ts",
            "const poll = () => Promise.resolve()\n .then(() => setTimeout(poll, 1));",
            1,
        ),
        (
            "web/a.ts",
            "while (pending()) { function later() { setTimeout(read, 1); } "
            "(other)(); }",
            0,
        ),
        (
            "web/a.ts",
            "while (pending()) { (function later() { setTimeout(read, 1); })(); }",
            1,
        ),
        ("web/a.ts", "class C { poll(poll) { setTimeout(poll, 1); } }", 0),
        (
            "web/a.ts",
            "class C { poll(other) { setTimeout(() => this.poll(), 1); } }",
            1,
        ),
    ],
)
def test_third_review_supported_javascript_forms(path, source, count):
    """Separate executable recurrence from adjacent values and declarations."""
    assert sum(javascript.scan_javascript(path, source).values()) == count


def test_class_owner_movement_changes_site_identity():
    """Identical method names on distinct classes have separate ledger owners."""
    path = "web/a.ts"
    first = javascript.scan_javascript(
        path, "class A { poll() { setInterval(read, 1); } }"
    )
    second = javascript.scan_javascript(
        path, "class B { poll() { setInterval(read, 1); } }"
    )
    assert len(policy.violations(second, dict(first))) == 2


def test_class_qualified_recursion_respects_shadowed_class_binding():
    """A method parameter can replace the class name within that method."""
    source = (
        "class Client { static poll(Client) { setTimeout(() => Client.poll(), 1); } }"
    )
    assert not javascript.scan_javascript("web/a.ts", source)


@pytest.mark.parametrize(
    "source,count",
    [
        ('<script type="text/javascript">setInterval(read, 1)</script>', 1),
        ('<script type="application/x-javascript">setInterval(read, 1)</script>', 1),
        (
            '<script type="text/javascript; charset=utf-8">'
            "setInterval(read, 1)</script>",
            0,
        ),
        ('<script type="importmap">setInterval(read, 1)</script>', 0),
        ("<script type={dynamic}>setInterval(read, 1)</script>", 1),
        ("<script>setInterval(read, 1)</script>", 1),
    ],
)
def test_astro_literal_script_types_and_dynamic_controls(source, count):
    """Keep browser-executable and dynamic script types, and skip data blocks."""
    assert sum(javascript.scan_javascript("landing/a.astro", source).values()) == count


def test_simple_typescript_declaration_bodies_are_not_query_options():
    """Mask interface and alias fields while preserving a runtime query option."""
    source = (
        "interface Options { refetchInterval: number }\n"
        "type Settings = { refetchInterval: number };\n"
        "const value = { refetchInterval: 1000 };"
    )
    assert sum(javascript.scan_javascript("web/a.ts", source).values()) == 1


def test_spaced_property_loop_name_is_not_a_loop():
    """Whitespace around property access does not turn a method into a loop."""
    assert not javascript.scan_javascript(
        "web/a.ts", "builder . while(setTimeout(read, 1));"
    )


def test_astro_data_type_attribute_does_not_disable_script():
    """Only the type attribute determines whether a script is executable."""
    source = '<script data-type="application/json">setInterval(read, 1)</script>'
    assert sum(javascript.scan_javascript("landing/a.astro", source).values()) == 1


def test_javascript_public_string_mask_mode_is_preserved():
    """The public optional mode retains strings while still masking comments."""
    source = "const x = 'setInterval(read, 1)'; // setTimeout(read, 1)"
    masked = javascript.mask_javascript(source, strings=False)
    assert "'setInterval(read, 1)'" in masked
    assert "setTimeout" not in masked
    assert len(masked) == len(source)


@pytest.mark.parametrize(
    "source,count",
    [
        ("const result = useQuery<{refetchInterval: number}>();", 0),
        ("const result: {refetchInterval: number} = {refetchInterval: 1000};", 1),
        ("const opts = {refetchInterval: false};", 0),
        ("interface Options<T> { refetchInterval: number }", 0),
    ],
)
def test_simple_type_positions_remain_distinct_from_runtime_options(source, count):
    """Type fields stay out while adjacent enabled values remain candidates."""
    assert sum(javascript.scan_javascript("web/a.ts", source).values()) == count


def test_class_qualified_call_in_instance_method_is_not_self_recursion():
    """A class-qualified call targets a static member, not an instance method."""
    source = "class Client { poll() { setTimeout(() => Client.poll(), 1); } }"
    assert not javascript.scan_javascript("web/a.ts", source)
