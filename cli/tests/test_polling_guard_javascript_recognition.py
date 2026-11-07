"""Verify bounded JavaScript timer and query recognizers."""

import subprocess
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

from scripts.polling_guard.common import Site
from scripts.polling_guard.javascript import ParserError, SourceDocument, analyze_batch
from scripts.polling_guard.javascript_recognition import javascript_sites

PATH = "web/example.ts"
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module", autouse=True)
def parser_setup():
    """Install the pinned parser required by recognition fixtures."""
    subprocess.run(
        ["sh", str(ROOT / "scripts/polling_guard/parser/setup.sh")], check=True
    )


@pytest.fixture(scope="module")
def analysis_for(request):
    """Parse all source fixtures in one finite batch with explicit TSX syntax."""
    sources = {"function poll() { setTimeout(poll, 1); }"}
    for item in request.session.items:
        if item.module is not request.module or not hasattr(item, "callspec"):
            continue
        params = item.callspec.params
        if "source" in params:
            sources.add(params["source"])
        if "callback" in params:
            sources.add(f"function poll() {{ setTimeout({params['callback']}, 1); }}")
    paths = (PATH, "web/src/example.tsx", "web/src/example.ts")
    documents = [
        SourceDocument(path, source, "tsx")
        for path in paths
        for source in sorted(sources)
    ]
    analyses = analyze_batch(documents)
    indexed = {(a.document.path, a.document.source): a for a in analyses}
    return lambda path, source: indexed[path, source]


@pytest.mark.parametrize(
    "source,kind,count",
    [
        ('useQuery({ ["refetchInterval"]: 1000 });', "refetch-interval", 1),
        ("useQuery({ ['refetchInterval']: false });", "refetch-interval", 0),
        ("useQuery({ [key]: 1000 });", "refetch-interval", 0),
        ('const text = "refetchInterval";', "refetch-interval", 0),
        ('window["setInterval"](read, 1000);', "interval", 1),
        ("globalThis['setInterval'](read, 1000);", "interval", 1),
        ('other["setInterval"](read, 1000);', "interval", 0),
        ("window[key](read, 1000);", "interval", 0),
        ('const text = "window[\\"setInterval\\"](read, 1)";', "interval", 0),
        (
            "useQuery({refetchInterval: 0\n || DEFAULT_INTERVAL});",
            "refetch-interval",
            1,
        ),
        ("useQuery({refetchInterval: false\n });", "refetch-interval", 0),
        (
            "function poll() { setTimeout(() => { const later = () => poll(); }, 1); }",
            "recursive-timeout",
            0,
        ),
        (
            "function poll() { setTimeout(() => { function later() { poll(); } }"
            ", 1); }",
            "recursive-timeout",
            0,
        ),
        (
            "function poll() { setTimeout(() => { (() => poll())(); }, 1); }",
            "recursive-timeout",
            1,
        ),
        (
            "function poll() { setTimeout(() => { new Promise(r => poll()); }, 1); }",
            "recursive-timeout",
            1,
        ),
        (
            "function poll() { setTimeout(() => { [1].forEach(() => poll()); }, 1); }",
            "recursive-timeout",
            1,
        ),
        ("setInterval(read, 1000)\n{ log(); }", "interval", 1),
        ("function run() { setInterval(read, 1000)\n{ log(); } }", "interval", 1),
        ("class Clock { setInterval(callback, delay) { callback(); } }", "interval", 0),
        ("do { work(); } while (pending())\nsetTimeout(read, 1)", "loop-timeout", 0),
        ("do work(); while (pending())\nsetTimeout(read, 1)", "loop-timeout", 0),
        ("do { work(); } while (sleep(1))", "loop-sleep", 1),
        ("while (pending())\nsetTimeout(read, 1)", "loop-timeout", 1),
        (
            "class Client { poll() { setTimeout(function () { this.poll(); }, 1); } }",
            "recursive-timeout",
            0,
        ),
        (
            "class Client { poll() { setTimeout(() => { this.poll(); }, 1); } }",
            "recursive-timeout",
            1,
        ),
        (
            "class Client { poll() { setTimeout(function () { this.poll(); }"
            ".bind(this), 1); } }",
            "recursive-timeout",
            1,
        ),
    ],
)
def test_reported_recognition_cases(
    source: str, kind: str, count: int, analysis_for
) -> None:
    """Distinguish the reported executable cases from nearby controls."""
    sites = javascript_sites(analysis_for(PATH, source))
    assert sum(n for site, n in sites.items() if site.kind == kind) == count


@pytest.mark.parametrize(
    "source,expected",
    [
        (
            "function poll() { setTimeout(poll, 1); }",
            {("poll", "recursive-timeout"): 1},
        ),
        ("function poll(poll) { setTimeout(poll, 1); }", {}),
        (
            "function poll() { { const poll = other; } setTimeout(poll, 1); }",
            {("poll", "recursive-timeout"): 1},
        ),
        ("while (pending()) { later(() => setTimeout(read, 1)); }", {}),
        (
            "while (pending()) { new Promise(r => setTimeout(r, 1)); }",
            {("<module>", "loop-timeout"): 1},
        ),
        (
            "while (pending()) [1].forEach(() => setTimeout(read, 1));",
            {("<module>", "loop-timeout"): 1},
        ),
        ("for (await sleep(1); pending(); update()) { read(); }", {}),
        (
            "for (init(); pending(); await sleep(1)) { read(); }",
            {("<module>", "loop-sleep"): 1},
        ),
        ("const refetchInterval = false; useQuery({refetchInterval});", {}),
        (
            "const refetchInterval = false; function query(refetchInterval) "
            "{ return useQuery({refetchInterval}); }",
            {("query", "refetch-interval"): 1},
        ),
        ("const { refetchInterval } = options;", {}),
        ("function configure(options: { refetchInterval: number }) {}", {}),
        ("function f() { return /setInterval(read, 1)/.test(x); }", {}),
        ("const help = <p>setInterval(read, 1)</p>;", {}),
        (
            "const poll = () => enabled &&\n setTimeout(poll, 1);",
            {("poll", "recursive-timeout"): 1},
        ),
    ],
)
def test_recognition_execution_and_ownership(
    source: str, expected: dict, analysis_for
) -> None:
    """Retain the existing ownership, execution and query boundaries."""
    assert javascript_sites(analysis_for(PATH, source)) == Counter(
        {Site(PATH, symbol, kind): n for (symbol, kind), n in expected.items()}
    )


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
def test_reviewed_javascript_syntax_cases(source, expected, analysis_for):
    """Track bounded syntax cases while retaining adjacent non-recurring behavior."""
    path = "web/src/example.tsx"
    assert javascript_sites(analysis_for(path, source)) == Counter(
        {Site(path, symbol, kind): count for (symbol, kind), count in expected.items()}
    )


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
def test_second_review_javascript_scopes(source, expected, analysis_for):
    """Distinguish immediate and deferred execution, lexical binding and JSX code."""
    path = "web/src/example.tsx"
    assert javascript_sites(analysis_for(path, source)) == Counter(
        {Site(path, symbol, kind): count for (symbol, kind), count in expected.items()}
    )


@pytest.mark.parametrize("callback", ["(poll) => poll()", "function(poll) { poll(); }"])
def test_timer_callback_parameters_shadow_outer_owner(callback, analysis_for):
    """A callback parameter does not invoke the similarly named outer owner."""
    source = f"function poll() {{ setTimeout({callback}, 1); }}"
    assert not javascript_sites(analysis_for("web/src/example.ts", source))


def test_fragment_contexts_and_manual_spans():
    """Keep Astro execution contexts separate and refuse unresolved script types."""
    docs = [
        SourceDocument(
            "example.astro",
            "---\nfunction poll() {}\n---\n<script>setTimeout(poll, 1);</script>",
            "astro",
        ),
        SourceDocument(
            "example.astro",
            "<script type={kind}>setInterval(read, 1)</script>",
            "astro",
        ),
        SourceDocument(
            "example.ts",
            "class Client { static poll() { setTimeout(() => Client.poll(), 1); } }",
            "ts",
        ),
    ]
    separate, manual, static = analyze_batch(docs)
    assert javascript_sites(separate) == Counter()
    with pytest.raises(ParserError, match="manual review spans"):
        javascript_sites(manual)
    assert javascript_sites(static) == Counter(
        {Site("example.ts", "Client.poll", "recursive-timeout"): 1}
    )
    with pytest.raises(ParserError, match="incomplete lexical fragments"):
        javascript_sites(replace(static, fragments=()))


def test_recognition_never_spawns_parser(analysis_for, monkeypatch):
    """Recognize already parsed input without starting another subprocess."""
    analysis = analysis_for(PATH, "function poll() { setTimeout(poll, 1); }")
    monkeypatch.setattr(
        "subprocess.run", lambda *args, **kwargs: pytest.fail("unexpected parser")
    )
    assert javascript_sites(analysis) == Counter(
        {Site(PATH, "poll", "recursive-timeout"): 1}
    )


def test_reviews_index_json_attribute_is_executable():
    """Retain the real JSON script attribute as a server expression."""
    path = "landing/src/components/ReviewsIndex.astro"
    source = (ROOT / path).read_text()
    (analysis,) = analyze_batch([SourceDocument(path, source, "astro")])
    offset = source.index("JSON.stringify(built)")
    assert (
        analysis.executable[offset : offset + len("JSON.stringify(built)")]
        == "JSON.stringify(built)"
    )
    assert any(
        f.start <= offset < f.end and f.context == "server-expression"
        for f in analysis.fragments
    )
    assert not analysis.manual


def test_parse_failure_cannot_be_a_clean_scan():
    """Reject invalid source instead of returning an empty candidate set."""
    with pytest.raises(ParserError):
        analyze_batch([SourceDocument("broken.ts", "function {", "ts")])
