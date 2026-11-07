"""Direct tests for bounded JavaScript lexical helpers."""

import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.polling_guard.javascript import (
    LexicalAnalysis,
    Mode,
    ParserError,
    SourceDocument,
    analyze_batch,
)


@pytest.fixture(scope="session", autouse=True)
def parser_setup() -> None:
    """Provision the parser package from its frozen lock for these tests."""
    root = Path(__file__).resolve().parents[2]
    subprocess.run(
        ["sh", str(root / "scripts/polling_guard/parser/setup.sh")], check=True
    )


def analyze(source: str, mode: Mode = "tsx") -> LexicalAnalysis:
    """Use an explicit syntax mode while retaining the original source."""
    return analyze_batch([SourceDocument("fixture." + mode, source, mode)])[0]


def test_regex_after_typeof_keeps_template_interpolation_open() -> None:
    """A regex brace cannot terminate an interpolation."""
    source = "`${typeof /[}]/ && setInterval(run, 1)}`"
    masked = analyze(source).full_code
    assert "setInterval(run, 1)" in masked
    assert len(masked) == len(source)


def test_jsx_fragment_text_is_masked_but_expression_kept() -> None:
    """Fragment display text is not executable JavaScript."""
    source = '<>setInterval(fake, 1) {check("}") && setInterval(real, 1)}</>'
    masked = analyze(source).full_code
    assert "setInterval(fake, 1)" not in masked
    assert "setInterval(real, 1)" in masked
    assert len(masked) == len(source)


@pytest.mark.parametrize(
    "source",
    [
        "class Client { poll = () => { setTimeout(run, 1); } }",
        "const client = { poll: () => { setTimeout(run, 1); } };",
        "class Client { poll = () => setTimeout(run, 1); }",
        "const client = { poll: () => setTimeout(run, 1) };",
    ],
)
def test_property_arrow_has_owner(source: str) -> None:
    """Class and object property arrows own their executable bodies."""
    timer = source.index("setTimeout")
    assert any(
        o.symbol == "poll" and o.start <= timer < o.end for o in analyze(source).owners
    )


@pytest.mark.parametrize(
    "source",
    ["class Client { poll() { run() } }", "const client = { poll() { run() } };"],
)
def test_method_has_owner(source: str) -> None:
    """Class and object methods own their executable bodies."""
    offset = source.index("run()")
    assert any(
        owner.symbol == "poll" and owner.start <= offset < owner.end
        for owner in analyze(source).owners
    )


def test_jsx_strings_and_comments_keep_expression_boundaries() -> None:
    """A brace in a string or comment cannot end a JSX expression."""
    source = '<div>{check("}") && /* } */ setInterval(real, 1)}</div>'
    masked = analyze(source).full_code
    assert "setInterval(real, 1)" in masked
    assert "check(" in masked
    assert len(masked) == len(source)


def test_jsx_closing_tag_does_not_mask_code_between_elements() -> None:
    """Closing tags do not create regular expressions over intervening code."""
    source = (
        "const a = <div>{value}</div>; setInterval(real, 1); const b = <div>text</div>;"
    )
    assert "setInterval(real, 1)" in analyze(source).full_code


@pytest.mark.parametrize(
    "attributes",
    ["", ' title="/"', " value={size / divisor}", " run={setTimeout(attr, 1)}"],
)
def test_self_closing_jsx_does_not_pair_with_later_element(attributes: str) -> None:
    """Self-closing tags leave intervening code and later paired text in place."""
    source = (
        f"const a = <Widget{attributes} />; setInterval(real, 1); "
        "const b = <Widget>setInterval(fake, 1)</Widget>;"
    )
    masked = analyze(source).full_code
    assert masked.index("setInterval(real, 1)") == source.index("setInterval(real, 1)")
    assert "setInterval(fake, 1)" not in masked
    if "setTimeout(attr, 1)" in source:
        assert masked.index("setTimeout(attr, 1)") == source.index(
            "setTimeout(attr, 1)"
        )
    assert len(masked) == len(source)


def test_nested_templates_keep_interpolations_and_offsets() -> None:
    """Nested template expressions retain code without their displayed text."""
    source = "`hello ${call(`inner ${run()}`)} world`"
    masked = analyze(source).template_masked
    assert "hello" not in masked and "inner" not in masked
    assert "call(" in masked and "run()" in masked
    assert len(masked) == len(source)


def test_shadow_lookup_respects_block_scope() -> None:
    """Closed lexical blocks do not shadow the owner at the later call."""
    source = "function poll() { { const poll = other; } setTimeout(poll, 1); }"
    analysis = analyze(source)
    owner = next(o for o in analysis.owners if o.symbol == "poll")
    assert not analysis.is_shadowed(owner, "poll", source.index("setTimeout"))


@pytest.mark.parametrize(
    "body, shadowed",
    [
        ("try {} catch (poll) { setTimeout(poll, 1); }", True),
        ("try {} catch (poll) { { setTimeout(poll, 1); } }", True),
        ("try {} catch (other) { setTimeout(poll, 1); }", False),
        ("try {} catch (poll) {} setTimeout(poll, 1);", False),
    ],
)
def test_catch_binding_shadows_only_its_block(body: str, shadowed: bool) -> None:
    """A simple catch binding shadows its name only inside the catch block."""
    source = f"function poll() {{ {body} }}"
    analysis = analyze(source)
    owner = next(owner for owner in analysis.owners if owner.symbol == "poll")
    assert analysis.is_shadowed(owner, "poll", source.index("setTimeout")) is shadowed


def test_astro_selects_executable_blocks() -> None:
    """Frontmatter and executable scripts retain their source positions."""
    source = (
        '---\nconst a = 1;\n---\n<script type="application/json">hidden</script>\n'
        '<script>run()</script>\n<script type="module">moduleRun()</script>'
    )
    code = analyze(source, "astro").executable
    assert "const a = 1" in code and "run()" in code and "hidden" not in code
    assert code.index("moduleRun()") == source.index("moduleRun()")
    assert len(code) == len(source)


@pytest.mark.parametrize(
    "source, visible",
    [
        ("const x = `${setInterval(read, 1)}`;", True),
        ("const x = `outer ${`inner ${setInterval(read, 1)}`}`;", True),
        ('const x = `outer ${{text: "}", id: setInterval(read, 1)}.id}`;', True),
        ("const x = `setInterval(read, 1)`;", False),
        (r"const x = `\${setInterval(read, 1)}`;", False),
        ('const x = `${"setInterval(read, 1)"}`;', False),
        ("const x = `${/* setInterval(read, 1) */ value}`;", False),
    ],
)
def test_template_literals_only_keep_executable_code(
    source: str, visible: bool
) -> None:
    """Template text, strings and comments do not become code."""
    masked = analyze(source).full_code
    assert ("setInterval(read, 1)" in masked) is visible
    assert len(masked) == len(source)


@pytest.mark.parametrize(
    "source, visible",
    [
        ('const x = <div>{flag ? "}" : setInterval(read, 1)}</div>;', True),
        ('const x = <div>{flag ? "setInterval(read, 1)" : value}</div>;', False),
        ("const x = <p>{flag ? `}` : setInterval(read, 1)}</p>;", True),
        ('const a = "<p>"; setInterval(read, 1); const b = "</p>";', True),
        ('const prefix = "<p>"; const help = <p>setInterval(read, 1)</p>;', False),
        ("const x = <p>You can't do this</p>\nsetInterval(read, 1)", True),
    ],
)
def test_jsx_literals_and_expressions(source: str, visible: bool) -> None:
    """Mask displayed examples while preserving executable expressions."""
    assert ("setInterval(read, 1)" in analyze(source).full_code) is visible


@pytest.mark.parametrize("param", ["poll", "(poll)"])
def test_arrow_parameter_shadows_owner(param: str) -> None:
    """An arrow parameter hides the matching outer name."""
    source = f"const poll = {param} => {{ setTimeout(poll, 1); }}"
    analysis = analyze(source)
    owner = next(o for o in analysis.owners if o.symbol == "poll")
    assert analysis.is_shadowed(owner, "poll", source.index("setTimeout"))


def test_type_declarations_are_masked_but_runtime_option_is_kept() -> None:
    """Mask simple interface and type bodies without masking object literals."""
    source = (
        "interface Options { refetchInterval: number }\n"
        "type Settings = { refetchInterval: number };\n"
        "const value = { refetchInterval: 1000 };"
    )
    assert analyze(source).types_masked.count("refetchInterval") == 1


def test_expression_arrow_stops_before_next_owner() -> None:
    """A newline-separated arrow belongs to its own following declaration."""
    source = "const identity = (x) => x\nconst poll = () => { setTimeout(poll, 1) }"
    owners = analyze(source).owners
    first = next(o for o in owners if o.symbol == "identity")
    second = next(o for o in owners if o.symbol == "poll")
    assert first.end < second.start < source.index("setTimeout") < second.end


def test_regex_after_arrow_keeps_template_interpolation_open() -> None:
    """A regex brace in an arrow expression does not close interpolation."""
    source = "`${fn => /}/.test(fn) && setInterval(real, 1)}`"
    assert "setInterval(real, 1)" in analyze(source).full_code


def test_nested_function_var_does_not_shadow_outer_owner() -> None:
    """A nested function's var binding ends at that function boundary."""
    source = "function poll() { function inner() { var poll; } setTimeout(poll, 1); }"
    analysis = analyze(source)
    owner = next(o for o in analysis.owners if o.symbol == "poll")
    assert not analysis.is_shadowed(owner, "poll", source.index("setTimeout"))


def test_function_scoped_var_still_shadows_owner() -> None:
    """A var in the owner's own block shadows through the function."""
    source = "function poll() { { var poll = other; } setTimeout(poll, 1); }"
    analysis = analyze(source)
    owner = next(o for o in analysis.owners if o.symbol == "poll")
    assert analysis.is_shadowed(owner, "poll", source.index("setTimeout"))


@pytest.mark.parametrize(
    "source",
    [
        "<button onClick={() => setInterval(real, 1)}>setInterval(fake, 1)</button>",
        "<button value={a > b && setInterval(real, 1)}>setInterval(fake, 1)</button>",
        '<button title=">" onClick={() => { setInterval(real, 1); }}>'
        "setInterval(fake, 1)</button>",
        "`<div>${setInterval(real, 1)} setInterval(fake, 1)</div>`",
    ],
)
def test_jsx_attributes_and_html_templates_preserve_expressions(source: str) -> None:
    """Keep executable attributes and interpolations while hiding display text."""
    masked = analyze(source).full_code
    assert masked.index("setInterval(real, 1)") == source.index("setInterval(real, 1)")
    assert "setInterval(fake, 1)" not in masked
    assert len(masked) == len(source)


def test_class_arrow_after_method_and_field_has_owner() -> None:
    """Adjacent class members keep separate direct owner spans."""
    source = (
        "class Client { ready() {}\npoll = () => setTimeout(poll, 1)\nother = () => 2 }"
    )
    owners = analyze(source).owners
    poll = next(owner for owner in owners if owner.symbol == "poll")
    other = next(owner for owner in owners if owner.symbol == "other")
    assert poll.start <= source.index("setTimeout") < poll.end <= other.start


@pytest.mark.parametrize("callback", ["() =>", "function()", "function inner()"])
def test_callback_var_does_not_shadow_outer_owner(callback: str) -> None:
    """A closed nested callback's var cannot shadow the outer function."""
    source = (
        f"function poll() {{ items.forEach({callback} {{ var poll; }}); "
        "setTimeout(poll, 1); }"
    )
    analysis = analyze(source)
    owner = next(owner for owner in analysis.owners if owner.symbol == "poll")
    assert not analysis.is_shadowed(owner, "poll", source.index("setTimeout"))


@pytest.mark.parametrize("operator", ["+", "-", "*", "%", "^"])
@pytest.mark.parametrize("wrapper", ["`${EXPR}`", "<p>{EXPR}</p>"])
def test_regex_after_operator_keeps_expression_open(
    operator: str, wrapper: str
) -> None:
    """A regex brace after an operator cannot close the surrounding expression."""
    source = wrapper.replace(
        "EXPR", f"value {operator} /}}/.test(text) && setInterval(real, 1)"
    )
    masked = analyze(source).full_code
    assert masked.index("setInterval(real, 1)") == source.index("setInterval(real, 1)")
    assert len(masked) == len(source)


@pytest.mark.parametrize(
    "expression",
    ["count++ / divisor / other", "count-- / divisor / other", "a / b / c"],
)
def test_division_and_postfix_are_not_regex_literals(expression: str) -> None:
    """Division after values or postfix operators remains executable text."""
    source = f"`${{{expression} && setInterval(real, 1)}}`"
    masked = analyze(source).full_code
    assert expression in masked
    assert "setInterval(real, 1)" in masked
    assert len(masked) == len(source)


def test_one_process_parses_explicit_modes_in_a_batch() -> None:
    """A multi-file inventory uses one finite worker, with explicit syntax modes."""
    documents = [
        SourceDocument("file.js", "const a = 1;", "js"),
        SourceDocument("file.jsx", "const b = <p>{value}</p>;", "jsx"),
        SourceDocument("file.ts", "const c: number = 2;", "ts"),
        SourceDocument("file.tsx", "const d = <p>{value}</p>;", "tsx"),
    ]
    original = subprocess.run
    with patch(
        "scripts.polling_guard.javascript.subprocess.run", wraps=original
    ) as run:
        result = analyze_batch(documents)
    assert len(result) == 4
    assert run.call_count == 1


def test_configuration_views_preserve_values_and_mask_type_only_code() -> None:
    """Comments-only and full-code views serve distinct configuration readers."""
    source = (
        "interface Config { pollInterval: number }\n"
        'const config = { "pollInterval": "500", "other": "secret" }; // note\n'
    )
    result = analyze(source)
    assert '"pollInterval": "500"' in result.comments_masked
    assert '"other": "secret"' in result.comments_masked
    assert "note" not in result.comments_masked
    assert result.full_code.count("pollInterval") == 1
    assert "500" not in result.full_code and "secret" not in result.full_code
    assert len(result.full_code) == len(source)


def test_query_literal_key_is_shared_with_worker() -> None:
    """The query key survives masking while an unrelated literal stays hidden."""
    source = 'const options = { "refetchInterval": 500, "unrelated": 1 };'
    result = analyze(source, "js")
    assert result.full_code.index("refetchInterval") == source.index("refetchInterval")
    assert "unrelated" not in result.full_code


@pytest.mark.parametrize(
    "declaration,shadowed",
    [
        ("type poll = number;", False),
        ("interface poll { value: number };", False),
        ("const poll = other;", True),
    ],
)
def test_type_only_bindings_do_not_shadow_runtime_owner(declaration, shadowed):
    """Only a value-space binding can hide a runtime callback."""
    source = f"function poll() {{ {{ {declaration} setTimeout(poll, 1); }} }}"
    result = analyze(source, "ts")
    owner = next(owner for owner in result.owners if owner.symbol == "poll")
    assert result.is_shadowed(owner, "poll", source.index("setTimeout")) is shadowed


@pytest.mark.parametrize(
    "source",
    [
        "const x = value as { refetchInterval: number }; run(x);",
        "const x = value satisfies { refetchInterval: number }; run(x);",
        "const x = call<{ refetchInterval: number }>(value); run(x);",
        "const x = <{ refetchInterval: number }>value; run(x);",
    ],
)
def test_type_only_operands_are_not_runtime_configuration(source):
    """Type operands and generic arguments are masked, not runtime expressions."""
    result = analyze(source, "ts")
    assert "refetchInterval" not in result.full_code
    assert result.full_code.index("value") == source.index("value")
    assert result.full_code.index("run(x)") == source.index("run(x)")


def test_type_operand_mask_does_not_hide_runtime_option():
    """A real property remains visible when a matching type is masked."""
    source = "const x = { refetchInterval: 1 } satisfies { refetchInterval: number };"
    result = analyze(source, "ts")
    assert result.full_code.count("refetchInterval") == 1
    assert result.full_code.index("refetchInterval") == source.index("refetchInterval")


@pytest.mark.parametrize(
    "path,mode", [("src/input.cjs", "js"), ("src/input.cts", "ts")]
)
def test_commonjs_extension_uses_script_scope(path, mode):
    """Explicit CommonJS files admit bindings disallowed in ES modules."""
    source = "const await = 1; function poll() { setTimeout(poll, await); }"
    result = analyze_batch([SourceDocument(path, source, mode)])[0]
    assert result.full_code.index("setTimeout") == source.index("setTimeout")
    scope = next(
        scope
        for scope in result.scopes
        if any(b.name == "await" for b in scope.bindings)
    )
    assert scope.depth == 0


@pytest.mark.parametrize("path,mode", [("src/input.js", "js"), ("src/input.ts", "ts")])
def test_ambiguous_extensions_keep_module_scope(path, mode):
    """Ordinary inputs retain the existing module default."""
    source = "const item = 1;"
    result = analyze_batch([SourceDocument(path, source, mode)])[0]
    scope = next(
        scope
        for scope in result.scopes
        if any(b.name == "item" for b in scope.bindings)
    )
    assert scope.depth == 1


def test_astro_script_nested_in_expression_is_manual():
    """A rendered nested script cannot disappear without a manual span."""
    source = "<main>{flag && <script>setInterval(read, 1)</script>}</main>"
    result = analyze(source, "astro")
    assert any(
        "<script>setInterval(read, 1)</script>" in source[x.start : x.end]
        for x in result.manual
    )


@pytest.mark.parametrize(
    "source",
    [
        "const less = (a <b) > c; setInterval(real, 1); "
        "const x = <b>setInterval(fake, 1)</b>;",
        'const x = <p>{label === "</p>" ? yes : no}setInterval(fake, 1)</p>; '
        "setInterval(real, 1);",
        "const s = 'display\\\nsetInterval(fake, 1)'; setInterval(real, 1);",
        "const x = `${ok &&\n /}/.test(t) && setInterval(real, 1)}`;",
    ],
)
def test_parser_preserves_executable_calls_without_display_text(source: str) -> None:
    """Parser spans distinguish operators, regex and display literals from code."""
    result = analyze(source)
    assert result.full_code.index("setInterval(real, 1)") == source.index(
        "setInterval(real, 1)"
    )
    assert "setInterval(fake, 1)" not in result.full_code
    assert len(result.full_code) == len(source)


@pytest.mark.parametrize(
    "body",
    [
        "items.forEach((poll) => { setTimeout(poll, 1); });",
        "setTimeout(poll, 1); var poll = other;",
    ],
)
def test_anonymous_parameter_and_hoisted_var_shadow(body: str) -> None:
    """Inner parameters and function-scoped var bind before the reference."""
    source = f"function poll() {{ {body} }}"
    result = analyze(source, "js")
    owner = next(owner for owner in result.owners if owner.symbol == "poll")
    assert result.is_shadowed(owner, "poll", source.index("setTimeout"))


def test_standalone_block_does_not_invent_a_method_owner() -> None:
    """A call followed by a block is not a class or object method."""
    source = "function poll() { prepare()\n{ setTimeout(poll, 1); } }"
    result = analyze(source, "js")
    assert not any(owner.symbol == "prepare" for owner in result.owners)
    assert any(
        owner.symbol == "poll" and owner.start < source.index("setTimeout") < owner.end
        for owner in result.owners
    )


def test_astro_real_component_and_source_offsets() -> None:
    """Keep the executable script after ReviewsIndex's self-closing JSON tag."""
    root = Path(__file__).resolve().parents[2]
    source = (root / "landing/src/components/ReviewsIndex.astro").read_bytes().decode()
    result = analyze(source, "astro")
    assert result.executable.index("startIndex(root)") == source.index(
        "startIndex(root)"
    )
    assert not result.manual


def test_astro_static_and_dynamic_script_types_are_distinct() -> None:
    """Known data scripts are excluded and dynamic script types are reported."""
    source = (
        '<script data-label="1 > 0" type="application/json">'
        "setInterval(fake, 1)</script>"
        '<script type="module">setInterval(real, 1)</script>'
        "<script type={dynamic}>setInterval(unknown, 1)</script>"
    )
    result = analyze(source, "astro")
    assert "setInterval(fake, 1)" not in result.executable
    assert result.executable.index("setInterval(real, 1)") == source.index(
        "setInterval(real, 1)"
    )
    assert "setInterval(unknown, 1)" not in result.executable
    assert any("dynamic script type" in span.reason for span in result.manual)


@pytest.mark.parametrize(
    "opening",
    [
        "<script type={dynamic}>",
        '<script type="application/octet-stream">',
        "<script {...attrs}>",
    ],
)
def test_manual_astro_span_covers_omitted_script_body(opening: str) -> None:
    """Manual spans include every omitted character that needs review."""
    source = opening + "setInterval(unknown, 1)</script>"
    result = analyze(source, "astro")
    assert any(source[span.start : span.end] == source for span in result.manual)
    assert "setInterval(unknown, 1)" not in result.executable


def test_astro_template_expression_has_server_context() -> None:
    """Server template expressions are exposed independently of script bodies."""
    source = "<div title={compute(value)}>{render(value)}</div>"
    result = analyze(source, "astro")
    assert "compute(value)" in result.executable
    assert "render(value)" in result.executable
    assert (
        sum(fragment.context == "server-expression" for fragment in result.fragments)
        == 2
    )


@pytest.mark.parametrize(
    "path", ["landing/src/layouts/Post.astro", "landing/src/components/Chart.astro"]
)
def test_real_astro_markup_expressions_parse(path: str) -> None:
    """Real Astro comments and expressions with nested JSX parse as TSX."""
    root = Path(__file__).resolve().parents[2]
    source = (root / path).read_bytes().decode()
    result = analyze(source, "astro")
    assert result.fragments
    assert len(result.full_code) == len(source)


def test_astro_spread_expression_preserves_executable_offsets() -> None:
    """Spread arguments are executable expressions, including on script tags."""
    source = "<Widget {...makeProps(setInterval(run, 1))} /><script {...getAttrs()} />"
    result = analyze(source, "astro")
    for expression in ("makeProps(setInterval(run, 1))", "getAttrs()"):
        assert result.executable.index(expression) == source.index(expression)
    assert result.manual


def test_astro_comment_only_and_nested_markup_expressions() -> None:
    """Comment-only containers are skipped while markup-bearing expressions parse."""
    source = "<main>{/* comment */}{items.map(x => <span>{run(x)}</span>)}</main>"
    result = analyze(source, "astro")
    assert result.full_code.index("run(x)") == source.index("run(x)")
    assert "comment" not in result.executable


@pytest.mark.parametrize(
    "opening", ["<script />", "<script type={kind} set:html={code} />"]
)
def test_astro_self_closing_executable_or_dynamic_script_is_manual(
    opening: str,
) -> None:
    """Self-closing executable and dynamic script forms require review."""
    result = analyze(opening, "astro")
    assert any(opening[span.start : span.end] == opening for span in result.manual)


@pytest.mark.parametrize("outer", ["outer", "poll"])
def test_named_function_expression_self_binding_and_inner_shadow(outer: str) -> None:
    """A function resolves its own name unless an inner parameter shadows it."""
    source = (
        f"const {outer} = function poll() {{ setTimeout(poll, 1); "
        "((poll) => setTimeout(poll, 2))(other); };"
    )
    result = analyze(source, "js")
    owner = next(owner for owner in result.owners if owner.symbol == outer)
    reference = next(
        ref for ref in result.references if ref.start == source.index("poll, 1")
    )
    assert reference.definitions
    assert any((d.start, d.end) == owner.self_binding for d in reference.definitions)
    assert not result.is_shadowed(owner, "poll", source.index("setTimeout"))
    assert result.is_shadowed(
        owner, "poll", source.index("setTimeout", source.index("setTimeout") + 1)
    )


def test_named_expression_self_reference_runtime() -> None:
    """A local callback spy observes the named function without starting a timer."""
    source = (
        "const setTimeout = (fn) => console.log(fn.name); "
        "const poll = function tick() { setTimeout(tick, 1); }; poll();"
    )
    result = subprocess.run(
        ["node", "-e", source], check=True, capture_output=True, text=True
    )
    assert result.stdout == "tick\n"


def test_inline_type_annotations_do_not_look_like_runtime_code() -> None:
    """Inline type-only names are masked without hiding runtime initializers."""
    source = (
        "const poll: { refetchInterval: number } = value; "
        "function run(x: pollInterval): refetchInterval { return x; }"
    )
    result = analyze(source, "ts")
    assert "refetchInterval" not in result.full_code
    assert "pollInterval" not in result.full_code
    assert result.full_code.index("return x") == source.index("return x")
    assert len(result.full_code) == len(source)


@pytest.mark.parametrize("mode", ["jsx", "tsx"])
def test_explicit_jsx_modes_accept_markup(mode: Mode) -> None:
    """JSX-specific syntax is accepted in the two JSX modes."""
    source = "const view = <Widget value={run()} />;"
    assert "run()" in analyze(source, mode).full_code


@pytest.mark.parametrize("mode", ["js", "ts"])
def test_explicit_non_jsx_modes_reject_markup(mode: Mode) -> None:
    """Selecting plain JS or TS does not silently admit JSX."""
    with pytest.raises(ParserError):
        analyze("const view = <Widget value={run()} />;", mode)


def test_utf16_and_crlf_are_mapped_to_python_offsets() -> None:
    """Astral characters before and inside Astro code do not shift Python spans."""
    source = (
        '---\r\nconst a = "😀";\r\n---\r\n<p>😀</p>\r\n'
        '<script>const b = "😀";\r\nsetInterval(real, 1)</script>'
    )
    result = analyze(source, "astro")
    assert result.executable.index("setInterval(real, 1)") == source.index(
        "setInterval(real, 1)"
    )
    assert len(result.full_code) == len(source)
    assert [i for i, char in enumerate(result.full_code) if char in "\r\n"] == [
        i for i, char in enumerate(source) if char in "\r\n"
    ]


@pytest.mark.parametrize(
    "source,mode", [("const x = (", "js"), ("---\nconst x = ;\n---\n", "astro")]
)
def test_parse_errors_do_not_return_empty_facts(source: str, mode: Mode) -> None:
    """Malformed source fails visibly instead of looking free of candidates."""
    with pytest.raises(ParserError, match="fixture"):
        analyze(source, mode)


def test_strict_native_loader_configuration_fails_visibly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not suppress the compiler's incompatible optional strict version check."""
    monkeypatch.setenv("NAPI_RS_ENFORCE_VERSION_CHECK", "1")
    with pytest.raises(ParserError, match="incompatible strict native version check"):
        analyze("const x = 1;", "js")


def test_missing_node_never_returns_empty_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A missing runtime is an error and does not trigger an implicit install."""
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("MISE_DATA_DIR", str(tmp_path))
    with pytest.raises(ParserError, match="required on PATH"):
        analyze("const x = 1;", "js")


def test_parser_dependencies_never_load_from_parent_directory(tmp_path: Path) -> None:
    """Missing local parser dependencies fail instead of loading parent copies."""
    root = Path(__file__).resolve().parents[2]
    for name in ("@typescript-eslint/parser", "@astrojs/compiler-rs"):
        package = tmp_path / "node_modules" / name
        package.mkdir(parents=True)
        (package / "package.json").write_text(
            json.dumps({"name": name, "version": "0.0.0", "main": "index.js"})
        )
        (package / "index.js").write_text('throw new Error("DECOY LOADED");\n')
    worker_dir = tmp_path / "pkg" / "src"
    worker_dir.mkdir(parents=True)
    shutil.copy(
        root / "scripts/polling_guard/parser/src/worker.mjs", worker_dir / "worker.mjs"
    )
    shutil.copy(
        root / "scripts/polling_guard/parser/package.json",
        tmp_path / "pkg" / "package.json",
    )
    node_version = subprocess.run(
        ["node", "-p", "process.versions.node"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    request = {
        "version": 1,
        "documents": [],
        "nodeVersion": node_version,
        "configNames": [],
    }
    result = subprocess.run(
        ["node", str(worker_dir / "worker.mjs")],
        input=json.dumps(request),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "setup.sh" in result.stderr
    assert "DECOY LOADED" not in result.stderr
