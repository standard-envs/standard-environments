// The footer style scanner's rules, checked on values and pages the built styles may not contain.
// Review finding shown invalid: each test's docstring sits on the line above its `test(` call, where most of this repo's
// JS tests keep theirs, and documents the callback that call runs.
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { test } from "node:test";
import { buttonAim, buttonClassed, buttonValue, declarations, dividerless, drawsBox, footerReach, harborAim, harborValue, headerNavLinks, headerNavMarkup, namesHarbor, styleBlocks, styleRules } from "./footer-style.mjs";

/** Checks drawsBox on declarations the built styles may not contain: each box it must flag and each reset it must pass. */
test("a footer-link declaration counts as a button's box only when it draws one", () => {
  // `--footer-hover` reaches `--button-fg` through `--footer-link`, set after it, so finding it takes a second pass; `--plain` and
  // `--quoted`, whose `var(` is text inside a string, reach nothing.
  const button = buttonValue(styleRules('.x { --footer-hover: var(--footer-link) } :root { --footer-link: var(--button-fg) } .y { --plain: red; --quoted: "var(--button)" }'));
  const cases = [
    ["background: var(--button)", true],
    ["color: var(--button-text)", true],
    ["color: var(--footer-hover)", true],
    ["color: var(--but\\74 on-text)", true],
    ["border: var(--button-border)", true],
    ["border-style: solid", true],
    ["padding-inline: 8px", true],
    ["background-image: linear-gradient(red, blue)", true],
    ["background: rgba(0, 0, 0, 0.5)", true],
    ["border: 1px solid black", true],
    ["border: 1px solid rgb(0, 0, 0)", true],
    ["border-top: 2px solid hsl(0 0% 0%)", true],
    ["border: inherit", true],
    ["background: #fff/**/0", true],
    ["border: initial", false],
    ["--footer-accent: var(--button-text)", false],
    ["color: var(--plain)", false],
    ["color: var(--quoted)", false],
    ['font-family: "var(--button)"', false],
    ['content: "var(--button)"', false],
    ["content: var(--button-label)", false],
    ["quotes: var(--button-quotes)", false],
    ["border-color: red", false],
    ["border-width: 2px", false],
    ["border: 1px black", false],
    ["background-position: center", false],
    ["background: rgba(0, 0, 0, 0)", false],
    ["background-color: rgb(0 0 0 / 0%)", false],
    ["background: transparent !important", false],
    ["background: transparent ! important", false],
    ["background: transparent !important /* reset */", false],
    ["background: transparent /* was var(--button) */", false],
    ["background: #0000", false],
    ["padding: 0 0", false],
    ["border: none", false],
    ["border-bottom: 2px hidden currentColor", false],
    ["border: 0 solid rgb(0, 0, 0)", false],
    ["border: 0 solid var(--button)", false],
    ["border-color: var(--button-border)", false],
    ["background-position: var(--button-offset)", false],
    ["border-collapse: collapse", false],
    ["text-decoration: underline", false],
  ];
  for (const [text, box] of cases) assert.equal(drawsBox(declarations(text)[0], button), box, text);
});

/** Checks a rule body splits only at a `;` outside quotes and calls, with an unquoted `url()` read as one token, and drops only comments
 * outside quotes, so no declaration loses text or swallows the next. */
test("a rule body splits into declarations at semicolons outside strings and calls", () => {
  assert.deepEqual(declarations('content: "x;Harbor"; background: url(data:image/png;base64,AA) !important; content: "a\\";b"; content: "/* Harbor */" /* note */'), [
    ["content", '"x;harbor"'],
    ["background", "url(data:image/png;base64,aa)"],
    ["content", '"a\\";b"'],
    ["content", '"/* harbor */"'],
  ]);
  // An escape outside quotes is part of a name, so `c\6f ntent` is `content` and `--br\61 nd` is `--brand`.
  assert.deepEqual(declarations('c\\6f ntent: var(--br\\61 nd); --x: "\\48 arbor"'), [
    ["content", "var(--brand)"],
    ["--x", '"\\48 arbor"'],
  ]);
  // A comment keeps the tokens on each side apart, as CSS reads them, so `1/**/px` is never the length `1px`.
  assert.deepEqual(declarations("padding: 1/**/px; background: #fff/**/0"), [
    ["padding", "1 px"],
    ["background", "#fff 0"],
  ]);
  // A bracket or brace inside an unquoted `url()` is text, so it opens no block that would hide the declaration after it.
  assert.deepEqual(declarations("--icon: url(icon[.svg); padding: 4px; background: URL(x{y); content: 'Harbor'"), [
    ["--icon", "url(icon[.svg)"],
    ["padding", "4px"],
    ["background", "url(x{y)"],
    ["content", "'harbor'"],
  ]);
  // CSS decodes a name before it looks for `url(`, so `ur\6c(` and `\75 rl(` open that token too.
  assert.deepEqual(declarations(String.raw`background: ur\6c(x{y); --icon: \75 rl(icon[.svg); content: 'Harbor'`), [
    ["background", String.raw`ur\6c(x{y)`],
    ["--icon", String.raw`\75 rl(icon[.svg)`],
    ["content", "'harbor'"],
  ]);
  // Only a whole `url(` name opens that token, so `image-url(` is a call that its own `)` closes.
  assert.deepEqual(declarations("--icon: image-url(var(--asset)); padding: 4px"), [
    ["--icon", "image-url(var(--asset))"],
    ["padding", "4px"],
  ]);
  // Inside a string `url(` is text, so the string still ends at its quote.
  assert.deepEqual(declarations('content: "url(x"; background: url(y)'), [
    ["content", '"url(x"'],
    ["background", "url(y)"],
  ]);
  // A stray `)` or `]` closes nothing, so the next `;` still ends its declaration.
  assert.deepEqual(declarations("color: red); padding: 4px]; background: blue"), [
    ["color", "red)"],
    ["padding", "4px]"],
    ["background", "blue"],
  ]);
  const page = ["x.html", '<html><body><footer><a href="/x">x</a></footer></body></html>'];
  assert.deepEqual(footerReach(harborAim, 'footer::after { background: url(x{y); content: "Harbor" }', [page]), ["x.html: footer::after"]);
  assert.deepEqual(footerReach(harborAim, String.raw`footer::after { background: u\72l(x{y); content: "Harbor" }`, [page]), ["x.html: footer::after"]);
  assert.deepEqual(footerReach(buttonAim, "footer a { --icon: url(icon[.svg); padding: 4px }", [page]), ["x.html: footer a"]);
  assert.deepEqual(footerReach(buttonAim, "footer a { --icon: image-url(var(--asset)); padding: 4px }", [page]), ["x.html: footer a"]);
  assert.deepEqual(footerReach(buttonAim, "footer a { color: red); background: var(--button) }", [page]), ["x.html: footer a"]);
});

/** Checks a brace inside a string, comment or unquoted `url()` neither opens nor closes a rule, so a rule showing "Harbor {}" is read whole and reported. */
test("a brace inside a string, comment or unquoted url() leaves its rule whole", () => {
  const css = 'footer::after { content: "Harbor {}" } /* { */ .x { /* } */ content: "{" }';
  assert.deepEqual(styleRules(css), [
    { selectors: ["footer::after"], body: ' content: "Harbor {}" ' },
    { selectors: [".x"], body: ' /* } */ content: "{" ' },
  ]);
  assert.deepEqual(styleRules('a { background: url(x}y) } b { background: URL( x\\){y ) } c { background: url("z)}") }'), [
    { selectors: ["a"], body: " background: url(x}y) " },
    { selectors: ["b"], body: " background: URL( x\\){y ) " },
    { selectors: ["c"], body: ' background: url("z)}") ' },
  ]);
  assert.deepEqual(styleRules(String.raw`d { background: ur\6c(x}y) } e { background: \75 rl(x}y) }`), [
    { selectors: ["d"], body: String.raw` background: ur\6c(x}y) ` },
    { selectors: ["e"], body: String.raw` background: \75 rl(x}y) ` },
  ]);
  // A `{}` inside a call or `[]` belongs to it, as CSS reads it, so it opens no rule in a value or a selector.
  assert.deepEqual(styleRules("f { background: var(--x, {}); padding: 4px } g:is(a, {b}) { color: red } h[x='{'] { color: blue }"), [
    { selectors: ["f"], body: " background: var(--x, {}); padding: 4px " },
    { selectors: ["g:is(a, {b})"], body: " color: red " },
    { selectors: ["h[x='{']"], body: " color: blue " },
  ]);
  const page = ["x.html", '<html><body><footer><a href="/x">x</a></footer></body></html>'];
  assert.deepEqual(footerReach(harborAim, css, [page]), ["x.html: footer::after"]);
  // CSS closes each block still open where the stylesheet ends, so a rule missing its `}` keeps its declarations.
  assert.deepEqual(styleRules("i { color: red } footer::after { content: 'Harbor}"), [
    { selectors: ["i"], body: " color: red " },
    { selectors: ["footer::after"], body: " content: 'Harbor}" },
  ]);
  assert.deepEqual(footerReach(harborAim, 'footer::after { content: "Harbor"', [page]), ["x.html: footer::after"]);
  // An escaped brace is text too, so `\}` in a custom property neither ends its rule nor hides the Harbor after it.
  const escaped = '.a\\{ { --x: \\}; } footer::after { --y: \\}; content: "Harbor" }';
  assert.deepEqual(styleRules(escaped), [
    { selectors: [".a\\{"], body: " --x: \\}; " },
    { selectors: ["footer::after"], body: ' --y: \\}; content: "Harbor" ' },
  ]);
  assert.deepEqual(footerReach(harborAim, escaped, [page]), ["x.html: footer::after"]);
});

/** Checks a rule's `--name: { ... }` is one custom property, never a nested rule, even with nested braces or braces inside strings and
 * comments. A `var()` reading it is checked, a `;` in its braces or brackets ends nothing, and `a:hover { }` still nests. */
test("a custom property holding a {} block stays one declaration of its rule", () => {
  const css =
    'footer::after { --label: { a; /* } */ "Harbor}" }; content: var(--label) } footer { \\2d\\2d x: { a { content: "Harbor" } } } ' +
    "footer { a:hover { color: red } }";
  assert.deepEqual(styleRules(css), [
    { selectors: ["footer::after"], body: ' --label: { a; /* } */ "Harbor}" }; content: var(--label) ' },
    { selectors: ["footer"], body: ' \\2d\\2d x: { a { content: "Harbor" } } ' },
    { selectors: ["footer"], body: " " },
    { selectors: [":is(footer) a:hover"], body: " color: red " },
  ]);
  assert.deepEqual(declarations(' --label: { a; "Harbor" }; --grid: [a; b]; content: var(--label) '), [
    ["--label", '{ a; "harbor" }'],
    ["--grid", "[a; b]"],
    ["content", "var(--label)"],
  ]);
  const page = ["x.html", '<html><body><footer><a href="/x">x</a></footer></body></html>'];
  assert.deepEqual(footerReach(harborAim, css, [page]), ["x.html: footer::after"]);
  // Outside any rule there is no declaration, so the rule after a stray `--top: { }` keeps its own selector.
  assert.deepEqual(footerReach(harborAim, '--top: { } footer::after { content: "Harbor" }', [page]), ["x.html: footer::after"]);
});

/** Checks a nested rule keeps its declarations out of its parent's and reads its selector inside the parent's, an at-rule nested in a
 * rule takes the parent's selector, a statement at-rule such as `@charset` ends at its `;`, and a stray `}` closes nothing. */
test("a nested rule and a statement at-rule leave each rule's selector and declarations whole", () => {
  const css = '} @charset "utf-8"; @import url(x.css); footer a { padding: 4px; &:hover { color: red } .x { margin: 0 } } @media (width > 1px) { nav a { @media (width > 2px) { padding: 1px } } }';
  assert.deepEqual(styleRules(css).map(/** Reads one rule's selectors and declarations. */ ({ selectors, body }) => [selectors, declarations(body)]), [
    [["footer a"], [["padding", "4px"]]],
    [[":is(footer a):hover"], [["color", "red"]]],
    [[":is(footer a) .x"], [["margin", "0"]]],
    [["nav a"], []],
    [["nav a"], [["padding", "1px"]]],
  ]);
  const page = ["x.html", '<html><body><footer><nav><a href="/x" title="&amp;">x</a></nav></footer></body></html>'];
  const nested = 'footer a { padding: 4px; &:hover { color: red } } footer nav { color: red; a:hover { background: var(--button) } a[title="&"] { padding: 2px } }';
  assert.deepEqual(footerReach(buttonAim, nested, [page]), ["x.html: footer a", "x.html: :is(footer nav) a:hover", 'x.html: :is(footer nav) a[title="&"]']);
});

/** Checks a keyframe stop is never reported: footerReach skips a percentage stop, which linkedom cannot match, and a `from` or `to`
 * stop matches no footer element, since linkedom reads it as an element name. */
test("a keyframe stop styles no footer element and is not reported", () => {
  const page = ["x.html", '<html><body><footer><nav><a href="/x">x</a></nav></footer></body></html>'];
  const css = "@keyframes pulse { 0% { padding: 4px } 50%, to { background: var(--button) } from { padding: 2px } }";
  assert.deepEqual(footerReach(buttonAim, css, [page]), []);
});

/** Checks harborValue on values the built styles may not contain: each way a value can show Harbor and each it does not. */
test("a style value names Harbor only when the text it shows does", () => {
  // `--label` reaches `--brand` through a `var()`; `--front` and `--end` each hold half the name; `--plain` shows other text; `--loop` reads itself.
  // `--brånd` has a non-ASCII letter, which a CSS name may hold; `--h` holds an escape its closing quote ends.
  const harbor = harborValue(styleRules('.x { --label: var(--brand) } :root { --brand: "Harbor" } .z { --front: "Har"; --end: "bor" } .y { --plain: "Built on" } .c { --loop: var(--loop) } .n { --brånd: "Harbor" } .h { --h: "\\48" }'));
  const cases = [
    ['"Harbor"', true],
    ['"Har" "bor"', true],
    ["'Har' 'bor'", true],
    ['"\\48 arbor"', true],
    ['"\\000048arbor"', true],
    ['"\\48arbor"', false],
    ['"\\48" "arbor"', true],
    // A `\` before a newline inside a string continues the line and shows nothing; an escaped `\` before a raw newline ends the string.
    ['"Har\\\nbor"', true],
    ['"Har\\\r\nbor"', true],
    ['"Har\\\\\nbor"', false],
    ['var(--h) "arbor"', true],
    ['"var(--harbor)"', true],
    ['"var(--brand)"', false],
    ["var(--label)", true],
    ["var(--brånd)", true],
    ['var(--front) "bor"', true],
    ['"Har" var(--end)', true],
    ["var(--front) var(--end)", true],
    ['"Har" var(--missing,) "bor"', true],
    ['"Har" var(--missing, "bor")', true],
    ['"Har" var(--missing,"bor")', true],
    ['"Built on" var(--plain)', false],
    ['var(--loop) "Har"', false],
    ['"Har" counter(n) "bor"', false],
    ["none", false],
  ];
  for (const [value, named] of cases) assert.equal(harbor(value), named, value);
});

/** Checks namesHarbor on declarations: only a property that renders text, here or through a custom property, shows Harbor. */
test("a declaration shows Harbor only through a property that renders text", () => {
  const harbor = harborValue(styleRules(':root { --brand: "Harbor" }'));
  const cases = [
    ['content: "Harbor"', true],
    ["content: var(--brand)", true],
    ['quotes: "Harbor" "x"', true],
    ['list-style-type: "Harbor"', true],
    ['list-style: "Harbor" inside', true],
    ['font-family: "Harbor Sans", serif', false],
    ['--brand: "Harbor"', false],
  ];
  for (const [text, shown] of cases) assert.equal(namesHarbor(declarations(text)[0], harbor), shown, text);
});

/** Checks footerReach reads a style attribute as a rule aimed at its own element, whose custom properties join the page's. */
test("a footer style attribute is checked like a rule aimed at its element", () => {
  const css = '.button { background: var(--button) } :root { --brand: "Harbor" } footer::after { content: var(--footer-label) }';
  const page = ["x.html", '<html><body><footer style="--footer-label: var(--brand)"><a href="/x" style="background: var(--button)">x</a></footer></body></html>'];
  assert.deepEqual(footerReach(buttonAim, css, [page]), ['x.html: a style="background: var(--button)"']);
  assert.deepEqual(footerReach(harborAim, css, [page]), ["x.html: footer::after"]);
});

/** Checks footerReach reports a stylesheet rule that styles a footer link as a button in one of its states, or gives an ancestor
 * a button color the link inherits, and does not report a button rule that reaches no footer element. */
test("a footer rule styled as a button is reported in any link state and through an ancestor's color", () => {
  const css = "footer a:hover { background: var(--button) } footer nav { color: var(--button-text) } .button { background: var(--button) }";
  const page = ["x.html", '<html><body><footer><nav><a href="/x">x</a></nav></footer></body></html>'];
  assert.deepEqual(footerReach(buttonAim, css, [page]), ["x.html: footer a:hover", "x.html: footer nav"]);
});

/** Checks footerReach reports a button rule that reaches footer links only at rest, through `:not(:hover)`, or only under a
 * `data-theme` the styles name, which no page sets before its theme script runs. */
test("a footer button rule limited to resting links or to one theme is reported", () => {
  const css = 'footer a:not(:hover) { background: var(--button) } :root[data-theme="dark"] footer nav a { padding: 4px } :root[data-theme="dark"] .x { padding: 4px }';
  const page = ["x.html", '<html><body><footer><nav><a href="/x">x</a></nav></footer></body></html>'];
  assert.deepEqual(footerReach(buttonAim, css, [page]), ["x.html: footer a:not(:hover)", 'x.html: :root[data-theme="dark"] footer nav a']);
});

/** Checks footerReach reads a link state, `:not(`, pseudo-element or skipped `:first-line` written in any case, and leaves a `::`, comma
 * or state name inside a selector's string, or an escaped `:` in a class name, as written. */
test("a footer rule's state names are read in any case, and its strings and escapes as written", () => {
  const css = 'footer a:HOVER { padding: 4px } footer a:NOT(:Hover) { padding: 4px } footer a[title*="::"] { padding: 4px } footer a[title^=":hover"] { padding: 4px } .x\\:hover { padding: 4px } footer a:FIRST-LINE { padding: 4px } footer a[title*=","] { padding: 4px } footer { a[title$="b,c"] { padding: 4px } } footer :is(nav, a[title*=","]) { padding: 4px }';
  const page = ["x.html", '<html><body><footer><a href="/x" title=":hover::b,c" class="x:hover">x</a></footer></body></html>'];
  assert.deepEqual(footerReach(buttonAim, css, [page]), ["x.html: footer a:HOVER", "x.html: footer a:NOT(:Hover)", 'x.html: footer a[title*="::"]', 'x.html: footer a[title^=":hover"]', "x.html: .x\\:hover", 'x.html: footer a[title*=","]', 'x.html: :is(footer) a[title$="b,c"]', 'x.html: footer :is(nav, a[title*=","])']);
  assert.deepEqual(footerReach(harborAim, 'footer a::BEFORE { content: "Harbor" }', [page]), ["x.html: footer a::BEFORE"]);
  // A `)` ends its `:not(`, so a state written after `:not(.external)` belongs to the link itself and is read as reachable.
  assert.deepEqual(footerReach(buttonAim, "footer a:not(.external):hover { padding: 4px }", [page]), ["x.html: footer a:not(.external):hover"]);
});

/** Checks a list marker or `counter()` that uses a `@counter-style` whose symbols or suffix show Harbor is reported, including one reached
 * through `extends` or defined inside `@media`, while a style whose symbols show other text passes. */
test("a footer list marker or counter() that uses a counter style showing Harbor is reported", () => {
  const page = ["x.html", '<html><body><footer><ul><li><a href="/x">x</a></li></ul><nav><a href="/y">y</a></nav></footer></body></html>'];
  const css =
    '@counter-style mark { system: cyclic; symbols: "Harbor"; } @media (width > 1px) { @counter-style lead { system: extends mark; suffix: " " } } ' +
    '@counter-style tail { system: cyclic; symbols: "*"; suffix: Harbor } @counter-style plain { system: cyclic; symbols: "*" } ' +
    "footer li { list-style-type: mark } footer ul { list-style: lead inside } footer ul a::before { content: counter(item, tail) } footer nav { list-style: plain }";
  assert.deepEqual(footerReach(harborAim, css, [page]), ["x.html: footer li", "x.html: footer ul", "x.html: footer ul a::before"]);
});

/** Checks harborValue reads each counter-style descriptor that draws text, follows `extends` and `fallback` but not a `system` keyword such
 * as `cyclic` that a style is also named, and ends a style that extends itself. */
test("a counter style shows Harbor through each descriptor that draws text", () => {
  const styles = Object.entries({ symbols: 'symbols: "Harbor"', additive: 'additive-symbols: 1 "Harbor"', prefix: 'prefix: "Harbor"', suffix: 'suffix: "Harbor"', negative: 'negative: "Harbor"', pad: 'pad: 2 "Harbor"', base: "system: extends symbols", backup: "fallback: symbols", loop: "system: extends loop; fallback: loop", plain: 'symbols: "*"; prefix: "Port"', cyclic: 'symbols: "Harbor"', fixed: 'symbols: "Harbor"', keyword: 'system: cyclic; symbols: "*"', first: 'system: fixed 2; symbols: "*"' });
  const harbor = harborValue(styleRules(styles.map(/** Writes one counter style. */ ([name, body]) => `@counter-style ${name} { ${body} }`).join(" ")));
  for (const [name] of styles) assert.equal(harbor(`counter(n, ${name})`), !["loop", "plain", "keyword", "first"].includes(name), name);
});

/** Checks a counter style whose pieces spell Harbor only when joined, or with a capital written as an escape, is reported: a prefix and a symbol,
 * a style and the one it extends, a numeric style's digits and an additive style's symbols, while pieces that spell "Harbour" pass. */
test("a counter style whose symbols and affixes spell Harbor only together is reported", () => {
  const harbor = harborValue(
    styleRules(
      '@counter-style a { system: cyclic; prefix: "Har"; symbols: "bor" } @counter-style b { system: cyclic; symbols: "bor" } @counter-style c { system: extends b; prefix: "Har" } ' +
        '@counter-style d { system: numeric; symbols: "bor" "Har" } @counter-style e { system: additive; additive-symbols: 4 "Ha", 2 rb, 1 "or" } @counter-style f { symbols: "Har" "bour" } ' +
        '@counter-style g { system: cyclic; symbols: "\\48 arbor" } @counter-style h { system: cyclic; prefix: "\\48 \\41 R"; symbols: bor }',
    ),
  );
  assert.deepEqual(["a", "b", "c", "d", "e", "f", "g", "h"].filter(/** Keeps a style that shows Harbor. */ (name) => harbor(name)), ["a", "c", "d", "e", "g", "h"]);
  // An anonymous `symbols()` style joins its own symbols the same way, so `symbols(alphabetic "bor" "Har")` draws Harbor at 5.
  const anonymous = ['counter(n, symbols(alphabetic "bor" "Har"))', 'counter(m, symbols(cyclic "*")) counters(n, ".", symbols(numeric "bor" "\\48 ar"))', 'counter(n, symbols(cyclic "*"))'];
  assert.deepEqual(anonymous.map(/** Checks one value. */ (value) => harbor(value)), [true, true, false]);
  const page = ["x.html", '<html><body><footer><a href="/x">x</a></footer></body></html>'];
  assert.deepEqual(footerReach(harborAim, 'footer a::after { content: counter(n, symbols(alphabetic "bor" "Har")) }', [page]), ["x.html: footer a::after"]);
  // A list marker uses an anonymous style directly, so `list-style-type: symbols(cyclic "Harbor")` draws Harbor on its own.
  const list = ["x.html", '<html><body><footer><ul><li><a href="/x">x</a></li></ul></footer></body></html>'];
  const markers = 'footer li { list-style-type: symbols(cyclic "Harbor") } footer ul { list-style: symbols(cyclic "Har" "bor") inside } footer ol { list-style: symbols(cyclic "*") }';
  assert.deepEqual(footerReach(harborAim, markers, [list]), ["x.html: footer li", "x.html: footer ul"]);
});

/** Checks a `@counter-style` name written with escapes, with or without the space that ends one, and in any case, is read as the name
 * a value or another style's `extends` uses. */
test("a counter style named with escapes is matched to its use", () => {
  const css =
    '@counter-style m\\61 rk { symbols: "Harbor" } @counter-style T\\61G { symbols: "Harbor" } @counter-style b\\000061 r { symbols: "Harbor" } ' +
    '@counter-style lead { system: extends m\\61 rk } @counter-style plain { symbols: "*" } ' +
    // An at-rule's name is decoded and read in any case too, so `@\63 ounter-style` and `@COUNTER-STYLE` each define a style.
    '@\\63 ounter-style cue { symbols: "Harbor" } @COUNTER-STYLE loud { symbols: "Harbor" }';
  const harbor = harborValue(styleRules(css));
  const names = ["mark", "tag", "bar", "lead", "plain", "cue", "loud"];
  assert.deepEqual(names.map(/** Checks one use. */ (name) => harbor(name)), [true, true, true, true, false, true, true]);
  // A name that starts with a digit, or with `-` and a digit, reads as a number unless escaped, so `declarations()` must keep its escape.
  const digit = harborValue(styleRules('@counter-style \\31 mark { symbols: "Harbor" } @counter-style -\\31 x { symbols: "Harbor" }'));
  assert.deepEqual(declarations("list-style-type: \\31 mark; content: counter(n, -\\31 x)").map(/** Checks one use. */ ([, value]) => digit(value)), [true, true]);
});

/** Checks `counter()`, `counters()` and `attr()` read their first argument as a counter or attribute name, and a string as text, so
 * one named like a style that shows Harbor passes, while a style named in the style argument is reported. */
test("a counter(), counters() or attr() call uses only its style argument as a counter style", () => {
  const harbor = harborValue(styleRules('@counter-style item { system: cyclic; symbols: "Harbor" }'));
  const values = ["counter(item)", 'counters(item, ".")', "counter( item )", 'counter(n) "." counter(item)', '"item"', "counter(n, item)", 'counters(n, ".", item)'];
  assert.deepEqual(values.map(/** Checks one value. */ (value) => harbor(value)), [false, false, false, false, false, true, true]);
  // A function's own name is never a style, so styles named `counter`, `counters` and `attr` leave those calls alone.
  const named = harborValue(styleRules('@counter-style counter { symbols: "Harbor" } @counter-style counters { symbols: "Harbor" } @counter-style attr { symbols: "Harbor" }'));
  const calls = ["counter(item)", 'counters(item, ".")', "attr(title)", "counter(n, counter)"];
  assert.deepEqual(calls.map(/** Checks one value. */ (value) => named(value)), [false, false, false, true]);
  // `attr()` names an attribute, so a style named `title` leaves `attr(title)` alone, read alone or from a footer element.
  const titled = '@counter-style title { system: cyclic; symbols: "Harbor" }';
  assert.equal(harborValue(styleRules(titled))("attr( title )"), false);
  const page = ["x.html", '<html><body><footer><a href="/x" title="About">x</a></footer></body></html>'];
  assert.deepEqual(footerReach(harborAim, `${titled} footer a::after { content: attr(title) }`, [page]), []);
});

/** Checks footerReach reads each `attr()`, in any case, from the footer element a rule reaches, or its fallback where that element has
 * no such attribute, does not decode an escape in the attribute's text, and leaves `attr(` inside a string as text. */
test("a footer rule's attr() is read from each element the rule reaches", () => {
  const css = [
    'footer a::after { content: attr(title) "bor" }',
    'footer nav a::after { content: ATTR( Title ) "bor" }',
    'nav::before { content: attr(data-label, "Har") "bor" }',
    'footer [href="/y"]::before { content: attr(title) "bor" }',
    'footer [href="/z"]::before { content: attr(title) }',
    'footer a::marker { content: "attr(title)" "bor" }',
  ].join(" ");
  const page = ["x.html", '<html><body><footer><nav><a href="/x" title="Har">x</a><a href="/y" title="Port">y</a><a href="/z" title="\\48 arbor">z</a></nav></footer></body></html>'];
  assert.deepEqual(footerReach(harborAim, css, [page]), ["x.html: footer a::after", "x.html: footer nav a::after", "x.html: nav::before"]);
});

/** Checks a typed `attr()` is read as its attribute's CSS and as its fallback, which it shows when the attribute fails the type, while
 * an untyped or `raw-string` call shows the attribute it finds as a string. */
test("a typed attr() is read as its attribute's CSS and as its fallback", () => {
  const css = [
    'footer a::after { content: attr(data-n type(<number>), "Harbor") }',
    'footer a::before { content: attr(data-n px, "Harbor") }',
    'footer nav::after { content: attr(data-n, "Harbor") }',
    'footer nav::before { content: attr(data-n raw-string, "Harbor") }',
    'footer::after { content: attr(data-s type(*), "Port") }',
    "footer::before { content: attr(data-x, attr(data-a)) attr(data-b) }",
  ].join(" ");
  const footer = '<footer data-s="&quot;Har&quot; &quot;bor&quot;" data-a="Har" data-b="bor">';
  const page = ["x.html", `<html><body>${footer}<nav data-n="abc"><a href="/x" data-n="abc">x</a></nav></footer></body></html>`];
  assert.deepEqual(footerReach(harborAim, css, [page]), ["x.html: footer a::after", "x.html: footer a::before", "x.html: footer::after", "x.html: footer::before"]);
  // A typed `attr()` shows its attribute as CSS, so a counter style that CSS names, written in any case, is read.
  const marked = '@counter-style mark { system: cyclic; symbols: "Harbor" } footer a::after { content: attr(data-token type(*)) }';
  const token = /** Builds a page whose footer link carries `value`. */ (name, value) => [name, `<html><body><footer><a href="/x" data-token="${value}">x</a></footer></body></html>`];
  const tokens = [token("style.html", "counter(n, Mark)"), token("name.html", "counter(mark)"), token("upper.html", "COUNTER(mark)"), token("escaped.html", "counter(n, m\\61 rk)")];
  assert.deepEqual(footerReach(harborAim, marked, tokens), ["style.html: footer a::after", "escaped.html: footer a::after"]);
});

/** Checks footerReach reads a `::marker`, which shows generated content on a list item, and a property name written with escapes. */
test("a footer marker and an escaped property name are checked like any other rule", () => {
  const css = ':root { --brand: "Harbor" } nav::marker { content: "Harbor" } footer::before { content: var(--br\\61 nd) }';
  const page = ["x.html", '<html><body><footer><nav><a href="/x">x</a></nav></footer></body></html>'];
  assert.deepEqual(footerReach(harborAim, css, [page]), ["x.html: nav::marker", "x.html: footer::before"]);
});

/** Checks each header nav link other than Create account carries no button class, so that call to action alone looks like a button. */
test("the header nav's links other than Create account carry no button class", () => {
  const links = headerNavLinks(readFileSync(new URL("../src/components/Header.astro", import.meta.url), "utf8"));
  assert.ok(links.length > 0, "Header.astro has no nav links to check");
  assert.deepEqual(links.filter(/** Keeps a link with the button class. */ ({ html }) => buttonClassed(html)).map(/** Reads a link's label. */ ({ label }) => label), [], "these header nav links carry the button class");
});

/** Checks the button class is found in each Astro form a nav link can take: a literal, an expression and a class list. */
test("a header nav link's button class is found in a literal, an expression or a class list", () => {
  const source = `<nav><a class="button" href="/a">A</a><a class={"button"} href="/b">B</a><a class:list={["x", "button"]} href="/c">C</a><a class='button' href="/e">E</a><a class="signIn" href="/d">D</a><a class="button" href="/auth/start?screen=sign-up">Create account</a></nav>`;
  assert.deepEqual(headerNavLinks(source).filter(/** Keeps a link with the button class. */ ({ html }) => buttonClassed(html)).map(/** Reads a link's label. */ ({ label }) => label), ["A", "B", "C", "E"]);
});

/** Checks a button class is read in single or double quotes as a whole class name, so `not-button` and `button-outline` do not give a link the class. */
test("a button class is a whole class name in single or double quotes", () => {
  assert.equal(buttonClassed(`<a class='button' href="/a">A</a>`), true);
  assert.equal(buttonClassed('<a class="btn button" href="/a">A</a>'), true);
  assert.equal(buttonClassed('<a class="not-button" href="/a">A</a>'), false);
  assert.equal(buttonClassed('<a class="button-outline" href="/a">A</a>'), false);
});

/** Checks a class expression that is not only string literals counts as the button class, since the scanner cannot read what it computes. */
test("a class expression that is not only string literals counts as the button class", () => {
  assert.equal(buttonClassed(`<a class:list={['x', {button: true}]} href="/a">A</a>`), true);
  assert.equal(buttonClassed('<a class={classesFor(link)} href="/b">B</a>'), true);
  assert.equal(buttonClassed('<a class:list={classMap} href="/c">C</a>'), true);
  assert.equal(buttonClassed('<a class:list={["x", "y"]} href="/d">D</a>'), false);
});

/** Checks an unquoted class value is read as the class it names, so `class=button` gives the button class. */
test("an unquoted class value is read as the class it names", () => {
  assert.equal(buttonClassed('<a class=button href="/a">A</a>'), true);
  assert.equal(buttonClassed('<a class=btn-outline href="/b">B</a>'), false);
});

/** Checks a backslash line continuation inside a class expression's string joins its two lines, so the string reads as `button`. */
test("a line continuation in a class expression's string joins its lines", () => {
  assert.equal(buttonClassed('<a class={"but\\\nton"} href="/a">A</a>'), true);
});

/** Checks a backslash before any JavaScript line terminator continues the line, while a raw U+2028 is kept as written. */
test("a line continuation joins on every JavaScript line terminator", () => {
  assert.equal(buttonClassed('<a class={"but\\\r\nton"} href="/a">A</a>'), true);
  assert.equal(buttonClassed('<a class={"but\\\rton"} href="/b">B</a>'), true);
  assert.equal(buttonClassed('<a class={"but\\' + String.fromCharCode(0x2028) + 'ton"} href="/c">C</a>'), true);
  assert.equal(buttonClassed('<a class={"but\\' + String.fromCharCode(0x2029) + 'ton"} href="/d">D</a>'), true);
  assert.equal(buttonClassed('<a class={"but' + String.fromCharCode(0x2028) + 'ton"} href="/e">E</a>'), false);
});

/** Checks a spread attribute counts as the button class, since the scanner cannot read what a spread carries. */
test("a spread attribute counts as the button class", () => {
  assert.equal(buttonClassed('<a {...linkProps} href="/a">A</a>'), true);
  assert.equal(buttonClassed('<a {...{class: "button"}} href="/b">B</a>'), true);
  assert.equal(buttonClassed('<a href="/c">C</a>'), false);
});

/** Checks a numeric character reference without a closing semicolon is decoded, as browsers decode it. */
test("a numeric character reference without a closing semicolon is decoded", () => {
  assert.equal(buttonClassed('<a class="b&#117tton" href="/x">X</a>'), true);
});

/** Checks a class value holding a named reference the scanner cannot decode counts as the button class. */
test("a class value with a reference the scanner cannot decode counts as the button class", () => {
  assert.equal(buttonClassed('<a class="x&amp;y" href="/x">X</a>'), true);
});

/** Checks the class attribute name matches in any case, as HTML attribute names do. */
test("a class attribute name matches in any case", () => {
  assert.equal(buttonClassed('<a CLASS="button" href="/a">A</a>'), true);
});

/** Checks the call to action is found by its destination in single quotes or braces, as it is in double quotes. */
test("the call to action's destination is read in single quotes or braces", () => {
  assert.deepEqual(headerNavLinks(`<nav><a href='/auth/start?screen=sign-up'>Create account</a><a class="button" href='/join/'>Join</a></nav>`).map(/** Reads a link's label. */ ({ label }) => label), ["Join"]);
  assert.deepEqual(headerNavLinks(`<nav><a href={"/auth/start?screen=sign-up"}>Create account</a><a class="button" href="/join/">Join</a></nav>`).map(/** Reads a link's label. */ ({ label }) => label), ["Join"]);
  // The header builds the address from the app origin, so the braced template that names it is the call to action too.
  assert.deepEqual(headerNavLinks('<nav><a href={`${APP_ORIGIN}/auth/start?screen=sign-up`}>Create account</a><a class="button" href="/join/">Join</a></nav>').map(/** Reads a link's label. */ ({ label }) => label), ["Join"]);
  // Header.astro names the shared constant, so the braced identifier is the call to action as well.
  assert.deepEqual(headerNavLinks('<nav><a href={SIGN_UP_URL}>Create account</a><a class="button" href="/join/">Join</a></nav>').map(/** Reads a link's label. */ ({ label }) => label), ["Join"]);
  assert.throws(/** Reads a nav whose braced template adds a second expression. */ () => headerNavMarkup('<nav><a href={`${APP_ORIGIN}${PATH}`}>Create account</a><a class="button" href="/join/">Join</a></nav>'), /exactly one link to/);
});

/** Checks a `data-href` pointing at /auth/start?screen=sign-up is not the call to action, so the link it sits on is still checked. */
test("a data-href to /auth/start?screen=sign-up is not the call to action", () => {
  assert.throws(/** Reads a nav whose only /auth/start?screen=sign-up is a data attribute. */ () => headerNavMarkup('<nav><a href="/join/" data-href="/auth/start?screen=sign-up" class="button">Join</a></nav>'), /exactly one link to/);
});

/** Checks an `href` inside another attribute's value is not the call to action, so the link that carries it is still checked. */
test("text inside another attribute's value is not the call to action", () => {
  assert.throws(/** Reads a nav whose only /auth/start?screen=sign-up is inside a title. */ () => headerNavMarkup(`<nav><a title="href='/auth/start?screen=sign-up'" href="/join/" class="button">Join</a></nav>`), /exactly one link to/);
  assert.deepEqual(headerNavLinks(`<nav><a title="href='/auth/start?screen=sign-up'" href="/join/" class="button">Join</a><a href="/auth/start?screen=sign-up">Create account</a></nav>`).filter(/** Keeps a link with the button class. */ ({ html }) => buttonClassed(html)).map(/** Reads a link's label. */ ({ label }) => label), ["Join"]);
});

/** Checks a namespaced `xlink:href` is not the call to action, so its anchor keeps its own button check. */
test("a namespaced href is not the call to action", () => {
  assert.deepEqual(headerNavLinks(`<nav><a xlink:href="/auth/start?screen=sign-up" class="button">Ns</a><a href="/auth/start?screen=sign-up">Create account</a></nav>`).filter(/** Keeps a link with the button class. */ ({ html }) => buttonClassed(html)).map(/** Reads a link's label. */ ({ label }) => label), ["Ns"]);
});

/** Checks a call to action whose other attribute nests braces three deep is still found, so a valid nav does not fail. */
test("a call to action with a deeply nested braced attribute is still found", () => {
  assert.deepEqual(headerNavLinks(`<nav><a href="/auth/start?screen=sign-up" data-meta={foo({a: {b: 1}})} class="button">Join</a><a href="/join/" class="button">Other</a></nav>`).map(/** Reads a link's label. */ ({ label }) => label), ["Other"]);
});

/** Checks a custom element whose name starts with `a-` does not hide the call to action inside it. */
test("a custom element named a-something does not hide the call to action", () => {
  assert.deepEqual(headerNavLinks(`<nav><a-icon><a href="/auth/start?screen=sign-up" class="button">Join</a></a-icon><a href="/join/" class="button">Other</a></nav>`).map(/** Reads a link's label. */ ({ label }) => label), ["Other"]);
});

/** Checks an uppercase `HREF` to `/auth/start?screen=sign-up` is the call to action, since HTML attribute names are case-insensitive. */
test("an uppercase HREF to /auth/start?screen=sign-up is the call to action", () => {
  assert.deepEqual(headerNavLinks(`<nav><a HREF="/auth/start?screen=sign-up" class="button">Join</a><a href="/join/" class="button">Other</a></nav>`).map(/** Reads a link's label. */ ({ label }) => label), ["Other"]);
});

/** Checks `{...` inside a quoted attribute value is text, so a plain link carrying it is not flagged as a spread. */
test("a spread-looking text inside a quoted attribute is not a spread", () => {
  assert.equal(buttonClassed('<a href="/x" title="{...example}">Link</a>'), false);
});

/** Checks a braced destination that concatenates more than `/auth/start?screen=sign-up` is not the call to action, since it names another link. */
test("a braced destination that concatenates more than /auth/start?screen=sign-up is not the call to action", () => {
  assert.throws(/** Reads a nav whose only /auth/start?screen=sign-up is a concatenation. */ () => headerNavMarkup(`<nav><a href={"/auth/start?screen=sign-up" + "-other"} class="button">Other</a></nav>`), /exactly one link to/);
  assert.deepEqual(headerNavLinks(`<nav><a href={"/auth/start?screen=sign-up" + "-other"} class="button">Other</a><a href="/auth/start?screen=sign-up">Create account</a></nav>`).filter(/** Keeps a link with the button class. */ ({ html }) => buttonClassed(html)).map(/** Reads a link's label. */ ({ label }) => label), ["Other"]);
});

/** Checks an HTML character reference in a quoted class value is read as the character it names, so `but&#116;on` is the button class. */
test("an HTML character reference in a quoted class value is read as its character", () => {
  assert.equal(buttonClassed('<a class="but&#116;on" href="/a">A</a>'), true);
  assert.equal(buttonClassed('<a class="but&#x74;on" href="/b">B</a>'), true);
  assert.equal(buttonClassed('<a class="not&#45;button" href="/c">C</a>'), false);
});

/** Checks a JavaScript escape in a class expression's string is read as the character it names, so a string with an escape for one letter of `button` is the button class. */
test("a JavaScript escape in a class expression's string is read as its character", () => {
  assert.equal(buttonClassed('<a class={"but\\u0074on"} href="/a">A</a>'), true);
  assert.equal(buttonClassed('<a class:list={["but\\x74on"]} href="/b">B</a>'), true);
  assert.equal(buttonClassed('<a class:list={["but\\u{74}on"]} href="/c">C</a>'), true);
  assert.equal(buttonClassed('<a class:list={["not\\u002dbutton"]} href="/d">D</a>'), false);
});

/** Checks an escaped backslash is one backslash, so `\\u0062` stays text and is not read as the letter `b`. */
test("an escaped backslash before u is not read as a unicode escape", () => {
  assert.equal(buttonClassed('<a class={"foo\\\\u0062utton"} href="/x">X</a>'), false);
});

/** Checks the call to action is found by its destination, so a link labelled Create account but pointing elsewhere is still checked. */
test("the call to action is exempt by its /auth/start?screen=sign-up destination, not its label", () => {
  const source = '<nav><a class="button" href="/auth/start?screen=sign-up">Create account</a><a class="button" href="/join/">Create account</a></nav>';
  assert.deepEqual(headerNavLinks(source).filter(/** Keeps a link with the button class. */ ({ html }) => buttonClassed(html)).map(/** Reads a link's label. */ ({ label }) => label), ["Create account"]);
});

/** Checks the header nav is read from exactly one nav element, and the call to action from exactly one link to `/auth/start?screen=sign-up`. */
test("the header nav is read from exactly one nav element with exactly one call to action", () => {
  assert.throws(/** Reads a page with no nav. */ () => headerNavLinks("<header></header>"), /exactly one nav element/);
  assert.throws(/** Reads a page with two navs. */ () => headerNavLinks("<nav></nav><nav></nav>"), /exactly one nav element/);
  assert.throws(/** Reads a nav with two calls to action. */ () => headerNavLinks('<nav><a href="/auth/start?screen=sign-up">One</a><a href="/auth/start?screen=sign-up">Two</a></nav>'), /exactly one link to/);
  assert.throws(/** Reads a nav with no call to action. */ () => headerNavLinks('<nav><a href="/join/">Join</a></nav>'), /exactly one link to/);
});

/** Checks no style gives a header nav link other than the call to action the button's look, after the Sign in divider is taken out. */
test("no style gives a header nav link other than the call to action the button's look", () => {
  const source = readFileSync(new URL("../src/components/Header.astro", import.meta.url), "utf8");
  // The header goes where Base.astro's `<slot />` puts the page, inside its `div.page`, and in a footer so footerReach's `footer a` reaches its links.
  const frame = readFileSync(new URL("../src/layouts/Base.astro", import.meta.url), "utf8");
  const body = /<body>([\s\S]*?)<\/body>/.exec(frame)?.[1] ?? "";
  assert.equal(body.split("<slot />").length, 2, "Base.astro needs exactly one <slot /> in its body");
  // Each aria-current expression renders as the current page, the worst case, so a rule for the current link reaches every link.
  const nav = headerNavMarkup(source).replace(/aria-current=\{[^}]*\}/g, 'aria-current="page"');
  // Kept as an over-flag: the synthetic footer lets a footer-only selector such as `footer .header nav a` reach the header, though on the live page the header is not in a footer.
  // Such a rule could fail this check while harmless on the page; the footer is needed so `footer a` rules reach the header's links.
  const page = `<html><body>${body.replace("<slot />", /** Puts the footer and header where the slot is. */ () => `<footer><header class="header">${nav}</header></footer>`)}</body></html>`;
  // The stylesheets and the component's own `<style>` block are read as the built page would style them.
  const css = readdirSync(new URL("../src/styles/", import.meta.url)).filter(/** Keeps each stylesheet. */ (file) => file.endsWith(".css")).map(/** Reads one stylesheet. */ (file) => readFileSync(new URL(`../src/styles/${file}`, import.meta.url), "utf8"));
  // Kept as an over-flag, not a miss: Astro adds the same `data-astro-cid-*` attribute to a scoped selector and to the template elements it styles.
  // A scoped rule therefore reaches no more elements than its plain selector, which this check matches, so it may over-flag a scoped rule but cannot miss one.
  const styles = dividerless([...css, styleBlocks(source)].join("\n"));
  assert.deepEqual(footerReach(buttonAim, styles, [["Header.astro", page]]), [], "these styles give header nav links the button styling");
});

/** Checks a backtick string holding an apostrophe does not end the scan early, so the button link beside it is still listed. */
test("a backtick string with an apostrophe does not hide a link from the check", () => {
  assert.deepEqual(headerNavLinks(`<nav><a title={\`don't\`} class='button' href='/x'>X</a><a href='/auth/start?screen=sign-up'>G</a></nav>`).map(/** Reads a link's label. */ (link) => link.label), ["X"]);
});

/** Checks a backslash before an ordinary letter reads as that letter, and `\t` reads as a tab, the way JavaScript reads a class string. */
test("a backslash before an ordinary letter or a tab escape reads as JavaScript does", () => {
  assert.equal(buttonClassed('<a class={"butt\\on"} href="/a">A</a>'), true);
  assert.equal(buttonClassed('<a class={"\\tbutton"} href="/b">B</a>'), true);
});

/** Checks a spread after a quote inside a braced value still counts, since that quote is a JavaScript string, not an attribute value. */
test("a spread after a quote inside a braced value is still a spread", () => {
  assert.equal(buttonClassed(`<a data-x={'="'} {...p} data-y={'"'}>X</a>`), true);
});

/** Checks a call to action in a backtick string is the call to action rather than a link that fails the check. An unquoted value
 * stops at the destination's `=`, as HTML reads it, so that form cannot carry this destination and is not read as one. */
test("a backtick call to action is read as the call to action", () => {
  assert.deepEqual(headerNavLinks('<nav><a href={`/auth/start?screen=sign-up`}>Create account</a><a href="/x">X</a></nav>').map(/** Reads a link's label. */ (link) => link.label), ["X"]);
});

/** Checks a closing tag with a space before its `>` still closes its link, so the link is listed rather than dropped. */
test("a closing tag with a space before its > still closes its link", () => {
  assert.deepEqual(headerNavLinks('<nav><a class="button" href="/x">X</a ><a href="/auth/start?screen=sign-up">G</a></nav>').map(/** Reads a link's label. */ (link) => link.label), ["X"]);
});

/** Checks an anchor inside an Astro comment or an HTML comment is not read as a link, so a commented-out call to action does not fail the count. */
test("an anchor inside a comment is not a link", () => {
  assert.deepEqual(headerNavLinks('<nav>{/* <a href="/auth/start?screen=sign-up">old</a> */}<a href="/x">X</a><a class="button" href="/auth/start?screen=sign-up">G</a></nav>').map(/** Reads a link's label. */ (link) => link.label), ["X"]);
  assert.deepEqual(headerNavLinks('<nav><!-- <a href="/auth/start?screen=sign-up">old</a> --><a href="/x">X</a><a class="button" href="/auth/start?screen=sign-up">G</a></nav>').map(/** Reads a link's label. */ (link) => link.label), ["X"]);
});

/** Checks a link with no closing tag fails the check instead of being skipped unread, so no link slips past it. */
test("a link with no closing tag fails the check instead of being skipped", () => {
  assert.throws(/** Reads a nav whose last link has no closing tag. */ () => headerNavLinks('<nav><a href="/x">X</a><a href="/auth/start?screen=sign-up">G</a><a href="/y">Y</nav>'), /cannot be read/);
});

/** Checks a `<!--` inside a quoted attribute is text, not a comment, so the button link between it and a later `-->` is still listed. */
test("a comment opener inside a quoted attribute does not hide the links after it", () => {
  const source = '<nav><a href="/docs" title="<!--">Docs</a><a class="button" href="/pricing">Pricing</a><a href="/x" title="-->">X</a><a href="/auth/start?screen=sign-up">Get</a></nav>';
  assert.deepEqual(headerNavLinks(source).filter(/** Keeps a link with the button class. */ ({ html }) => buttonClassed(html)).map(/** Reads a link's label. */ ({ label }) => label), ["Pricing"]);
});

/** Checks a link nested in the call to action is still read, since removing the call to action must not drop the links inside it. */
test("a link nested in the call to action is still read", () => {
  const source = '<nav><a href="/auth/start?screen=sign-up">Get <a class="button" href="/join/">Join</a></a><a href="/x">X</a></nav>';
  assert.deepEqual(headerNavLinks(source).filter(/** Keeps a link with the button class. */ ({ html }) => buttonClassed(html)).map(/** Reads a link's label. */ ({ label }) => label), ["Join"]);
});

/** Checks a bare less-than sign in a link's label is text, so the scan does not run on past the label's closing tag. */
test("a bare less-than sign in a link label does not hide the links after it", () => {
  const source = '<nav><a href="/auth/start?screen=sign-up">Get a < b</a><a href="/x">X</a></nav>';
  assert.deepEqual(headerNavLinks(source).map(/** Reads a link's label. */ ({ label }) => label), ["X"]);
});

/** Checks a quote escaped with a backslash inside a braced string does not end the string early, so a `>` inside it does not end the tag. */
test("an escaped quote inside a braced string does not end the tag early", () => {
  const source = '<nav><a href="/auth/start?screen=sign-up">Get</a><a title={"say \\" > here"} href="/x">X</a><a class="button" href="/pricing">P</a></nav>';
  assert.deepEqual(headerNavLinks(source).map(/** Reads a link's label. */ ({ label }) => label), ["X", "P"]);
});

/** Checks an escaped apostrophe inside a braced string does not hide a spread after it, so the link still counts as a button. */
test("an escaped apostrophe in a braced string does not hide the spread after it", () => {
  const source = "<nav><a href=\"/auth/start?screen=sign-up\">Get</a><a title={'don\\'t'} {...props} href='/x'>X</a></nav>";
  assert.deepEqual(headerNavLinks(source).map(/** Tells whether a link has the button class. */ ({ html }) => buttonClassed(html)), [true]);
});

/** Checks a comment opener inside braced text is text, not a comment, so a spread on an element after it still counts. */
test("a comment opener inside braced text does not hide a spread after it", () => {
  const source = '<nav><a href="/auth/start?screen=sign-up">Get</a><a href="/x">{\'<!--\'}<span {...props}>X</span>{\'-->\'}</a></nav>';
  assert.deepEqual(headerNavLinks(source).map(/** Tells whether a link has the button class. */ ({ html }) => buttonClassed(html)), [true]);
});

/** Checks a closing tag inside braced text is text, so it does not end its link early and the link is read whole. */
test("a closing tag inside braced text does not end its link early", () => {
  const source = '<nav><a href="/auth/start?screen=sign-up">Get</a><a href="/x">{\'</a>\'}Y</a><a class="button" href="/p">P</a></nav>';
  assert.deepEqual(headerNavLinks(source).map(/** Reads a link's label. */ ({ label }) => label), ["{'</a>'}Y", "P"]);
});
