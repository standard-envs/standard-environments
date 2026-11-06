"""Direct tests for bounded JavaScript lexical helpers."""

import pytest

from scripts.polling_guard.javascript import (
    astro_code,
    javascript_owners,
    mask_javascript,
    mask_template_text,
    shadowed_name,
)


def test_regex_after_typeof_keeps_template_interpolation_open() -> None:
    """A regex brace cannot terminate an interpolation."""
    source = "`${typeof /[}]/ && setInterval(run, 1)}`"
    masked = mask_javascript(source)
    assert "setInterval(run, 1)" in masked
    assert len(masked) == len(source)


def test_jsx_fragment_text_is_masked_but_expression_kept() -> None:
    """Fragment display text is not executable JavaScript."""
    source = '<>setInterval(fake, 1) {check("}") && setInterval(real, 1)}</>'
    masked = mask_javascript(source)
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
        o.symbol == "poll" and o.start <= timer < o.end
        for o in javascript_owners(source)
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
        for owner in javascript_owners(source)
    )


def test_jsx_strings_and_comments_keep_expression_boundaries() -> None:
    """A brace in a string or comment cannot end a JSX expression."""
    source = '<div>{check("}") && /* } */ setInterval(real, 1)}</div>'
    masked = mask_javascript(source)
    assert "setInterval(real, 1)" in masked
    assert "check(" in masked
    assert len(masked) == len(source)


def test_jsx_closing_tag_does_not_mask_code_between_elements() -> None:
    """Closing tags do not create regular expressions over intervening code."""
    source = (
        "const a = <div>{value}</div>; setInterval(real, 1); const b = <div>text</div>;"
    )
    assert "setInterval(real, 1)" in mask_javascript(source)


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
    masked = mask_javascript(source)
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
    masked = mask_template_text(source)
    assert "hello" not in masked and "inner" not in masked
    assert "call(" in masked and "run()" in masked
    assert len(masked) == len(source)


def test_shadow_lookup_respects_block_scope() -> None:
    """Closed lexical blocks do not shadow the owner at the later call."""
    source = "function poll() { { const poll = other; } setTimeout(poll, 1); }"
    owner = next(o for o in javascript_owners(source) if o.symbol == "poll")
    assert not shadowed_name(source, owner, "poll", source.index("setTimeout"))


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
    code = mask_javascript(source)
    owner = next(owner for owner in javascript_owners(code) if owner.symbol == "poll")
    assert shadowed_name(code, owner, "poll", code.index("setTimeout")) is shadowed


def test_astro_selects_executable_blocks() -> None:
    """Frontmatter and executable scripts retain their source positions."""
    source = (
        '---\nconst a = 1;\n---\n<script type="application/json">hidden</script>\n'
        '<script>run()</script>\n<script type="module">moduleRun()</script>'
    )
    code = astro_code(source)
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
    masked = mask_javascript(source)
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
    assert ("setInterval(read, 1)" in mask_javascript(source)) is visible


@pytest.mark.parametrize("param", ["poll", "(poll)"])
def test_arrow_parameter_shadows_owner(param: str) -> None:
    """An arrow parameter hides the matching outer name."""
    source = f"const poll = {param} => {{ setTimeout(poll, 1); }}"
    owner = next(o for o in javascript_owners(source) if o.symbol == "poll")
    assert shadowed_name(source, owner, "poll", source.index("setTimeout"))


def test_type_declarations_are_masked_but_runtime_option_is_kept() -> None:
    """Mask simple interface and type bodies without masking object literals."""
    from scripts.polling_guard.javascript import mask_types

    source = (
        "interface Options { refetchInterval: number }\n"
        "type Settings = { refetchInterval: number };\n"
        "const value = { refetchInterval: 1000 };"
    )
    assert mask_types(source, mask_javascript(source)).count("refetchInterval") == 1


def test_expression_arrow_stops_before_next_owner() -> None:
    """A newline-separated arrow belongs to its own following declaration."""
    source = "const identity = (x) => x\nconst poll = () => { setTimeout(poll, 1) }"
    owners = javascript_owners(source)
    first = next(o for o in owners if o.symbol == "identity")
    second = next(o for o in owners if o.symbol == "poll")
    assert first.end < second.start < source.index("setTimeout") < second.end


def test_regex_after_arrow_keeps_template_interpolation_open() -> None:
    """A regex brace in an arrow expression does not close interpolation."""
    source = "`${fn => /}/.test(fn) && setInterval(real, 1)}`"
    assert "setInterval(real, 1)" in mask_javascript(source)


def test_nested_function_var_does_not_shadow_outer_owner() -> None:
    """A nested function's var binding ends at that function boundary."""
    source = "function poll() { function inner() { var poll; } setTimeout(poll, 1); }"
    code = mask_javascript(source)
    owner = next(o for o in javascript_owners(code) if o.symbol == "poll")
    assert not shadowed_name(code, owner, "poll", code.index("setTimeout"))


def test_function_scoped_var_still_shadows_owner() -> None:
    """A var in the owner's own block shadows through the function."""
    source = "function poll() { { var poll = other; } setTimeout(poll, 1); }"
    code = mask_javascript(source)
    owner = next(o for o in javascript_owners(code) if o.symbol == "poll")
    assert shadowed_name(code, owner, "poll", code.index("setTimeout"))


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
    masked = mask_javascript(source)
    assert masked.index("setInterval(real, 1)") == source.index("setInterval(real, 1)")
    assert "setInterval(fake, 1)" not in masked
    assert len(masked) == len(source)


def test_class_arrow_after_method_and_field_has_owner() -> None:
    """Adjacent class members keep separate direct owner spans."""
    source = (
        "class Client { ready() {}\npoll = () => setTimeout(poll, 1)\nother = () => 2 }"
    )
    owners = javascript_owners(source)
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
    code = mask_javascript(source)
    owner = next(owner for owner in javascript_owners(code) if owner.symbol == "poll")
    assert not shadowed_name(code, owner, "poll", code.index("setTimeout"))


@pytest.mark.parametrize("operator", ["+", "-", "*", "%", "^"])
@pytest.mark.parametrize("wrapper", ["`${EXPR}`", "<p>{EXPR}</p>"])
def test_regex_after_operator_keeps_expression_open(
    operator: str, wrapper: str
) -> None:
    """A regex brace after an operator cannot close the surrounding expression."""
    source = wrapper.replace(
        "EXPR", f"value {operator} /}}/.test(text) && setInterval(real, 1)"
    )
    masked = mask_javascript(source)
    assert masked.index("setInterval(real, 1)") == source.index("setInterval(real, 1)")
    assert len(masked) == len(source)


@pytest.mark.parametrize(
    "expression",
    ["count++ / divisor / other", "count-- / divisor / other", "a / b / c"],
)
def test_division_and_postfix_are_not_regex_literals(expression: str) -> None:
    """Division after values or postfix operators remains executable text."""
    source = f"`${{{expression} && setInterval(real, 1)}}`"
    masked = mask_javascript(source)
    assert expression in masked
    assert "setInterval(real, 1)" in masked
    assert len(masked) == len(source)
