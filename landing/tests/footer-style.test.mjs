// The footer style scanner's rules, checked on values and pages the built styles may not contain.
// Review finding shown invalid: each test's docstring sits on the line above its `test(` call, where most of this repo's
// JS tests keep theirs, and documents the callback that call runs.
import assert from "node:assert/strict";
import { test } from "node:test";
import { buttonAim, buttonValue, declarations, drawsBox, footerReach, harborAim, harborValue, namesHarbor, styleRules } from "./footer-style.mjs";

/** Checks drawsBox on declarations the built styles may not contain: each box it must flag and each reset it must pass. */
test("a footer-link declaration counts as a button's box only when it draws one", () => {
  // `--footer-hover` reaches `--button-fg` through `--footer-link`, set after it, so finding it takes a second pass; `--plain` reaches nothing.
  const button = buttonValue(styleRules(".x { --footer-hover: var(--footer-link) } :root { --footer-link: var(--button-fg) } .y { --plain: red }"));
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
    ["border: initial", false],
    ["--footer-accent: var(--button-text)", false],
    ["color: var(--plain)", false],
    ["border-color: red", false],
    ["border-width: 2px", false],
    ["border: 1px black", false],
    ["background-position: center", false],
    ["background: rgba(0, 0, 0, 0)", false],
    ["background-color: rgb(0 0 0 / 0%)", false],
    ["background: transparent !important", false],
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

/** Checks a rule body splits only at a `;` outside quotes and calls, and drops only comments outside quotes, so no declaration loses text. */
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

/** Checks footerReach reads a `::marker`, which shows generated content on a list item, and a property name written with escapes. */
test("a footer marker and an escaped property name are checked like any other rule", () => {
  const css = ':root { --brand: "Harbor" } nav::marker { content: "Harbor" } footer::before { content: var(--br\\61 nd) }';
  const page = ["x.html", '<html><body><footer><nav><a href="/x">x</a></nav></footer></body></html>'];
  assert.deepEqual(footerReach(harborAim, css, [page]), ["x.html: nav::marker", "x.html: footer::before"]);
});
