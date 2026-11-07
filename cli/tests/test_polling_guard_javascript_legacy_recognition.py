"""Retain direct recognition controls from the staged JavaScript guard."""

import subprocess
from collections import Counter
from pathlib import Path

import pytest

from scripts.polling_guard.common import Site
from scripts.polling_guard.javascript import ParserError, SourceDocument, analyze_batch
from scripts.polling_guard.javascript_recognition import javascript_sites

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module", autouse=True)
def parser_setup():
    """Install the pinned parser required by these direct controls."""
    subprocess.run(
        ["sh", str(ROOT / "scripts/polling_guard/parser/setup.sh")], check=True
    )


def scan(path, source):
    """Parse an explicitly typed source before recognizing candidates."""
    suffix = Path(path).suffix
    mode = {
        ".astro": "astro",
        ".tsx": "tsx",
        ".jsx": "jsx",
        ".ts": "ts",
        ".mts": "ts",
        ".cts": "ts",
    }.get(suffix, "js")
    (analysis,) = analyze_batch([SourceDocument(path, source, mode)])
    return javascript_sites(analysis)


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
    sites = scan("services/zero/src/example.ts", source)
    assert sum(value for site, value in sites.items() if site.kind == kind) == 1


def test_javascript_deadlines_and_comment_examples_are_not_recurrence() -> None:
    """Leave one-shot aborts, disabled query intervals and comment examples alone."""
    source = """
    // setInterval(read, 5);
    const example = 'setInterval(read, 5)';
    function request() { setTimeout(() => abort(), 5000); }
    const query = { refetchInterval: false as const };
    """
    assert not scan("web/src/example.ts", source)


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
    assert sum(scan("web/src/example.ts", source).values()) == count


def test_nested_javascript_declarations_are_not_loop_timeouts():
    """Defining a callback in a loop does not execute its one-shot timer."""
    source = (
        "for (const item of items) { "
        "function later() { setTimeout(done, 1000); } callbacks.push(later); }"
    )
    assert not scan("services/zero/src/example.ts", source)


def test_function_ownership_preserves_callback_parameter_types():
    """The studio retry helper retains its owner with function-typed arguments."""
    source = (
        "function readWithRetries(read: () => Promise<void>, stopped: () => boolean) "
        "{ setTimeout(() => readWithRetries(read, stopped), 1000); }"
    )
    assert scan("web/src/example.ts", source) == Counter(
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
    assert scan("scripts/example.mjs", source) == Counter(
        {Site("scripts/example.mjs", "<module>", kind): 1}
    )


@pytest.mark.parametrize("header", ["while (pending())", "for (const item of items)"])
@pytest.mark.parametrize(
    "call,kind", [("sleep(1)", "loop-sleep"), ("setTimeout(read, 1)", "loop-timeout")]
)
def test_javascript_unbraced_loop_body(header, call, kind):
    """A simple unbraced loop repeats its direct wait but not the next statement."""
    source = f"{header} {call}; setTimeout(done, 1);"
    assert scan("scripts/example.mjs", source) == Counter(
        {Site("scripts/example.mjs", "<module>", kind): 1}
    )


def test_expression_callback_does_not_inherit_registration_loop():
    """Only a deferred callback's own loop can repeat its one-shot timer."""
    source = (
        'for (const b of buttons) { b.addEventListener("click", '
        "() => setTimeout(reset, delay(1, 2))); setTimeout(next, 1); }"
    )
    assert scan("web/src/example.ts", source) == Counter(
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
    assert scan("web/src/example.ts", source) == Counter(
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
    assert scan("web/src/example.ts", source) == Counter(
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
    assert sum(scan("scripts/example.mjs", source).values()) == count


def test_javascript_jsx_apostrophe_does_not_hide_later_timer():
    """A JSX apostrophe cannot open a string extending into the next line."""
    source = (
        "const text = <p>You can't do this</p>\n"
        "setInterval(read, 1000)\nconst text2 = 'example'"
    )
    assert scan("web/src/example.tsx", source) == Counter(
        {Site("web/src/example.tsx", "<module>", "interval"): 1}
    )


@pytest.mark.parametrize("params", ["()", "(\n value: () => number,\n)"])
def test_adjacent_arrow_functions_keep_their_own_bodies(params):
    """An earlier expression arrow does not own a later recursive block arrow."""
    source = (
        f"const identity = (x) => x\nconst poll = {params} => {{ setTimeout(poll, 1) }}"
    )
    assert scan("web/src/example.ts", source) == Counter(
        {Site("web/src/example.ts", "poll", "recursive-timeout"): 1}
    )


@pytest.mark.parametrize("suffix", ["mts", "cts"])
def test_typescript_module_suffixes_scan_timers(suffix):
    """Both TypeScript module formats scan runtime recurrence."""
    assert sum(scan(f"web/src/example.{suffix}", "setInterval(read, 5)").values()) == 1


def test_astro_frontmatter_and_scripts_scan_runtime_code():
    """Inspect executable blocks without treating rendered prose as code."""
    source = (
        "---\nsetInterval(serverRead, 5)\n---\n"
        "<p>setInterval(example, 5)</p>\n"
        "<script>setInterval(browserRead, 5)</script>\n"
        '<script is:inline>const text = "setInterval(example, 5)"</script>'
    )
    assert sum(scan("landing/src/example.astro", source).values()) == 2


def test_javascript_click_handler_does_not_inherit_registration_loop():
    """A one-shot click timer does not run during the registration loop."""
    source = (
        'for (const button of buttons) { button.addEventListener("click", '
        "() => { setTimeout(reset, 1); }); }"
    )
    assert not scan("web/src/example.ts", source)


def test_astro_html_comments_do_not_create_script_candidates():
    """Ignore commented tags while scanning actual scripts and frontmatter."""
    source = (
        '---\nconst x = "<!--"; setInterval(read, 1)\n---\n'
        "<!-- <script>setInterval(read, 1)</script> -->\n"
        "<script>setInterval(read, 1)</script>"
    )
    assert sum(scan("landing/src/example.astro", source).values()) == 2


@pytest.mark.parametrize("function", ["function ()", "function()"])
def test_anonymous_function_callbacks_are_deferred(function):
    """Callbacks registered in a loop execute later; inner loops still repeat."""
    source = (
        'for (const b of buttons) { b.addEventListener("click", '
        f"{function} {{ setTimeout(reset, 1); }}); }}"
    )
    assert not scan("web/src/example.ts", source)
    nested = source.replace(
        "setTimeout(reset, 1);", "while (pending()) { setTimeout(reset, 1); }"
    )
    assert sum(scan("web/src/example.ts", nested).values()) == 1
    immediate = (
        f"for (const b of buttons) {{ ({function} {{ setTimeout(reset, 1); }})(); }}"
    )
    assert sum(scan("web/src/example.ts", immediate).values()) == 1


@pytest.mark.parametrize("executor", ["function(resolve)", "(resolve) =>"])
def test_promise_executor_inherits_loop_scope(executor):
    """A Promise executor runs immediately within its enclosing loop."""
    source = (
        f"while (pending()) {{ await new Promise({executor} "
        "{ setTimeout(resolve, 1); }); }"
    )
    assert sum(scan("web/src/example.ts", source).values()) == 1


def test_assigned_javascript_regex_is_not_a_timer():
    """Mask simple assigned regex literals without hiding division or real timers."""
    source = (
        "const pattern = /setInterval(read, 1000)/; "
        "const ratio = total / count; setInterval(read, 1);"
    )
    assert sum(scan("web/src/example.ts", source).values()) == 1


def test_embedded_shell_and_environment_settings_remain_deferred():
    """Later stages own shell literals and deployment settings inside JS source."""
    source = (
        "exec(`while :; do read; sleep 1; done`); "
        "const ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS = 300;"
    )
    assert not scan("scripts/example.ts", source)


@pytest.mark.parametrize(
    "source,count",
    [
        ("function poll() { const poll = other; setTimeout(poll, 1); }", 0),
        ("function poll(poll) {} function next() { setTimeout(next, 1); }", 1),
        ("class C { poll(poll) { setTimeout(() => this.poll(), 1); } }", 1),
        ("const x = <div><p>setInterval(read, 1)</p>{setInterval(read, 1)}</div>;", 1),
        ("const poll = <T,>(x: T) => (\n setTimeout(poll, 1)\n);", 1),
        ("while (pending()) { later(() => setTimeout(read, 1)); }", 0),
        ("const refetchInterval = 0; useQuery({refetchInterval});", 0),
        ("useQuery({refetchInterval});", 1),
        ("const refetchInterval = 1000; consume(refetchInterval);", 0),
    ],
)
def test_review_adjacent_javascript_cases(source, count):
    """Keep bounded recognition separate from adjacent deferred and disabled forms."""
    assert sum(scan("web/src/example.tsx", source).values()) == count


def test_shorthand_disabled_binding_does_not_hide_shadowed_parameter():
    """A disabled outer variable cannot disable a function's dynamic parameter."""
    source = (
        "const refetchInterval = false; function query(refetchInterval) "
        "{ return useQuery({refetchInterval}); }"
    )
    assert scan("web/src/example.ts", source) == Counter(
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
    assert sum(scan("web/src/example.ts", source).values()) == count


def test_jsx_like_strings_do_not_hide_executable_timers():
    """Tag-shaped string literals cannot mask code between them."""
    source = 'const a = "<p>"; setInterval(read, 1); const b = "</p>";'
    assert sum(scan("web/src/example.tsx", source).values()) == 1


def test_for_of_iterable_with_semicolons_executes_once():
    """Semicolons inside the iterable do not turn it into a repeated for header."""
    source = (
        "for (const item of (() => { const x = 1; sleep(1); return []; })()) "
        "{ read(item); }"
    )
    assert not scan("web/src/example.ts", source)


def test_tag_shaped_string_does_not_consume_a_later_jsx_element():
    """A tag-shaped string cannot prevent masking the later displayed example."""
    source = 'const prefix = "<p>"; const help = <p>setInterval(read, 1)</p>;'
    assert not scan("web/src/example.tsx", source)


def test_jsx_template_brace_does_not_hide_following_timer():
    """Template literal text inside JSX does not close the expression early."""
    source = "const x = <p>{flag ? `}` : setInterval(read, 1)}</p>;"
    assert scan("web/src/example.tsx", source) == Counter(
        {Site("web/src/example.tsx", "<module>", "interval"): 1}
    )


def test_returned_callee_callback_is_not_direct_arrow_iife():
    """An invoked return value does not imply its callback argument ran inline."""
    source = "while (pending()) factory()(() => setTimeout(read, 1))();"
    assert not scan("web/src/example.ts", source)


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
    assert sum(scan(path, source).values()) == count


def test_class_qualified_recursion_respects_shadowed_class_binding():
    """A method parameter can replace the class name within that method."""
    source = (
        "class Client { static poll(Client) { setTimeout(() => Client.poll(), 1); } }"
    )
    assert not scan("web/a.ts", source)


def test_simple_typescript_declaration_bodies_are_not_query_options():
    """Mask interface and alias fields while preserving a runtime query option."""
    source = (
        "interface Options { refetchInterval: number }\n"
        "type Settings = { refetchInterval: number };\n"
        "const value = { refetchInterval: 1000 };"
    )
    assert sum(scan("web/a.ts", source).values()) == 1


def test_spaced_property_loop_name_is_not_a_loop():
    """Whitespace around property access does not turn a method into a loop."""
    assert not scan("web/a.ts", "builder . while(setTimeout(read, 1));")


def test_astro_data_type_attribute_does_not_disable_script():
    """Only the type attribute determines whether a script is executable."""
    source = '<script data-type="application/json">setInterval(read, 1)</script>'
    assert sum(scan("landing/a.astro", source).values()) == 1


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
    assert sum(scan("web/a.ts", source).values()) == count


def test_class_qualified_call_in_instance_method_is_not_self_recursion():
    """A class-qualified call targets a static member, not an instance method."""
    source = "class Client { poll() { setTimeout(() => Client.poll(), 1); } }"
    assert not scan("web/a.ts", source)


def test_previous_heuristic_cases_fail_visibly():
    """Invalid TSX and unknown Astro scripts cannot certify an empty scan."""
    with pytest.raises(ParserError):
        scan(
            "web/src/example.tsx",
            "const poll = <T>(x: T) => (\n setTimeout(poll, 1)\n);",
        )
    with pytest.raises(ParserError, match="manual review spans"):
        scan(
            "landing/a.astro", '<script type="text/plain">setInterval(read, 1)</script>'
        )
