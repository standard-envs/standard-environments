// The footer style scanner: reads built styles as rules and finds any that give a footer link a button's look or show Harbor in the footer.
import assert from "node:assert/strict";
import { parseHTML } from "linkedom";

/** Splits a stylesheet into rules, each with its selector list and only its own declarations, and reads a nested rule's selector inside
 * its parent's. A brace or `;` counts only outside strings, comments and escapes, so `content: "Harbor {}"` stays one rule. */
export function styleRules(css) {
  const rules = [];
  // Each open block keeps `from` (where its head starts), `at` (its `{`), `cuts` (the nested blocks to drop from its body),
  // `rule` (the rule it fills, if any) and `scope` (the rule its children nest in).
  const open = [];
  let list = "";
  let from = 0;
  for (let i = 0; i < css.length; i++) {
    const quoted = quotedEnd(css, i);
    if (css.startsWith("/*", i)) {
      const end = css.indexOf("*/", i + 2);
      i = end < 0 ? css.length : end + 1;
    } else if (quoted >= 0) {
      list += css.slice(i, quoted + 1);
      i = quoted;
    } else if (css[i] === "{") {
      const head = list.trim();
      // Inside a rule, `--name: {` starts a custom property whose value holds a {}-block, never a nested rule, as CSS reads it.
      const property = open.length ? new RegExp(String.raw`^(${IDENT})\s*:`).exec(head)?.[1] : undefined;
      if (property && identName(property).startsWith("--")) {
        const end = blockEnd(css, i);
        [list, i] = [list + css.slice(i, end + 1), end];
        continue;
      }
      const scope = open.at(-1)?.scope;
      // A `@counter-style` keeps its name, escapes decoded, and reaches no element; a value that names the style shows its symbols.
      const counter = new RegExp(String.raw`^@counter-style\s+(${IDENT})$`, "i").exec(head)?.[1];
      // An at-rule such as `@media` inside a rule applies its declarations to that rule's selectors; one outside any rule has none.
      const selectors = counter ? [] : head.startsWith("@") ? scope?.selectors : head && selectorList(head).map(/** Reads one selector inside its parent's. */ (selector) => (scope ? nestedIn(selector, scope.selectors) : selector));
      const rule = selectors ? { selectors, body: "", ...(counter && { counter: identName(counter) }) } : null;
      if (rule) rules.push(rule);
      open.push({ from, at: i, cuts: [], rule, scope: head.startsWith("@") ? scope : (rule ?? scope) });
      [list, from] = ["", i + 1];
    } else if (css[i] === "}") {
      const block = open.pop();
      if (block) {
        let [body, at] = ["", block.at + 1];
        for (const [start, end] of block.cuts) [body, at] = [body + css.slice(at, start), end];
        if (block.rule) block.rule.body = body + css.slice(at, i);
        open.at(-1)?.cuts.push([block.from, i + 1]);
      }
      [list, from] = ["", i + 1];
    } else if (css[i] === ";") [list, from] = ["", i + 1];
    else list += css[i];
  }
  return rules;
}

/** Finds the `}` that closes the `{` at `at`, skipping strings, comments, escapes and the blocks inside, or the last index if none does. */
function blockEnd(css, at) {
  let depth = 0;
  for (let i = at; i < css.length; i++) {
    const quoted = quotedEnd(css, i);
    if (css.startsWith("/*", i)) {
      const end = css.indexOf("*/", i + 2);
      i = end < 0 ? css.length : end + 1;
    } else if (quoted >= 0) i = quoted;
    else if (css[i] === "{") depth++;
    else if (css[i] === "}" && --depth === 0) return i;
  }
  return css.length - 1;
}

/** Reads a nested selector inside its parent's list: each `&` outside strings and escapes becomes the list in `:is()`, and a selector
 * with no `&` gets that `:is()` and a space in front, as CSS nesting reads it. */
function nestedIn(selector, parents) {
  const is = `:is(${parents.join(", ")})`;
  let out = "";
  for (let i = 0; i < selector.length; i++) {
    const quoted = quotedEnd(selector, i);
    if (quoted >= 0) [out, i] = [out + selector.slice(i, quoted + 1), quoted];
    else out += selector[i] === "&" ? is : selector[i];
  }
  return out === selector ? `${is} ${selector}` : out;
}

/** Cuts a selector list at commas outside parentheses, strings and escapes, and trims each selector. */
function selectorList(list) {
  const selectors = [""];
  let depth = 0;
  for (let i = 0; i < list.length; i++) {
    const end = Math.max(quotedEnd(list, i), i);
    const part = list.slice(i, end + 1);
    if (part === "," && depth === 0) selectors.push("");
    else selectors[selectors.length - 1] += part;
    depth += part === "(" ? 1 : part === ")" ? -1 : 0;
    i = end;
  }
  return selectors.map(/** Trims one selector. */ (selector) => selector.trim());
}

/** Rewrites a selector's link states as `:is(*)`, or as `:not(*)` under an odd number of `:not(`, so it matches a link whenever
 * some state would, as `.footer a:not(:hover)` does a resting link; ::before, ::after and ::marker, which add content, become `:is(*)`. */
function inSomeState(selector) {
  const state = /^(::?(before|after)\b|::marker\b|:(hover|focus-visible|focus-within|focus|active|visited)\b)/i;
  const negated = [];
  let out = "";
  for (let i = 0; i < selector.length; ) {
    const found = state.exec(selector.slice(i));
    const quoted = quotedEnd(selector, i);
    if (found) {
      out += found[3] && negated.filter(Boolean).length % 2 ? ":not(*)" : ":is(*)";
      i += found[0].length;
      continue;
    }
    if (quoted >= 0) {
      out += selector.slice(i, quoted + 1);
      i = quoted + 1;
      continue;
    }
    if (selector[i] === "(") negated.push(/:not$/i.test(out));
    if (selector[i] === ")") negated.pop();
    out += selector[i++];
  }
  return out;
}

/** A CSS escape: `\` and up to six hex digits, with one optional space after, or `\` and one other character. */
const ESCAPE = /\\([\da-f]{1,6})\s?|\\(.)/iy;

/** A line continuation, `\` before a newline, which CSS drops from a string's text; outside a string it is no escape. */
const CONTINUATION = String.raw`\\(?:\r\n|[\n\r\f])`;

/** Reads one escape's parts as the character it stands for, U+FFFD for a code point CSS refuses. */
function decoded(hex, char) {
  if (!hex) return char;
  const code = parseInt(hex, 16);
  return code && code <= 0x10ffff && (code < 0xd800 || code > 0xdfff) ? String.fromCodePoint(code) : "�";
}

/** A custom property's name: `--` and name characters, which CSS takes to be ASCII letters, digits, `_` and `-`, and any non-ASCII character. */
const NAME = String.raw`--(?:[\w-]|[^\x00-\x7f])+`;

/** A CSS name written with any mix of name characters and escapes, as `m\61 rk` writes `mark`. */
const IDENT = String.raw`(?:[\w-]|[^\x00-\x7f]|\\[\da-f]{1,6}\s?|\\[^\n\r\f])+`;

/** Reads a CSS name as the lowercase name it writes, each escape decoded. */
function identName(text) {
  return text.replace(new RegExp(ESCAPE.source, "gi"), /** Decodes one escape. */ (_, hex, char) => decoded(hex, char)).toLowerCase();
}

/** Lists the names a declaration's value can use as counter styles: each name outside its strings except a function's own name and the
 * first argument of `counter()`, `counters()` or `attr()`, which names a counter or attribute, so `attr(title)` uses no style. */
function styleNames(value) {
  const bare = unquoted(value).replace(new RegExp(String.raw`((?:counters?|attr)\(\s*)${IDENT}`, "g"), "$1");
  return [...bare.matchAll(new RegExp(String.raw`(${IDENT})(\()?`, "g"))].filter(/** Drops a function's name. */ ([, , call]) => !call).map(/** Reads the name in lowercase, as every style is named. */ ([, name]) => name.toLowerCase());
}

/** Lists the symbol texts of each anonymous `symbols()` style a value uses outside its strings, one list per style. */
function anonymousStyles(value) {
  const at = callAt(value, "symbols");
  if (at < 0) return [];
  const end = callEnd(value, at + 8);
  return [symbolTexts(value.slice(at + 8, end - 1)), ...anonymousStyles(value.slice(end))];
}

/** A symbol in a counter-style descriptor: a string, or a run of other text up to a space or comma. */
const SYMBOL = /"(?:[^"\\]|\\[\s\S])*"?|'(?:[^'\\]|\\[\s\S])*'?|[^\s,"']+/g;

/** Lists the lowercase text each symbol in a counter-style descriptor draws, each string decoded, so `"\48 arbor"` reads
 * `harbor`; `declarations()` has decoded and lowercased the rest. */
function symbolTexts(value) {
  return (value.match(SYMBOL) ?? []).map(/** Reads one symbol's text. */ (symbol) => (/^["']/.test(symbol) ? shownText(symbol).toLowerCase() : symbol));
}

/** Tells whether `word` shows inside some run of `texts` joined in any order, each used any number of times; `word` and `texts` are
 * lowercase, as `symbolTexts()` gives them. */
function joins(texts, word) {
  if (texts.some(/** Tells whether one text holds the word. */ (part) => part.includes(word))) return true;
  // `ends` holds each length `i` such that some run of texts can end with the word's first `i` characters.
  const ends = new Set();
  for (let i = 1; i < word.length; i++) if (texts.some(/** Tells whether one text ends with the word's start. */ (part) => part.endsWith(word.slice(0, i)))) ends.add(i);
  for (let i = 1; i < word.length; i++) {
    for (const part of ends.has(i) ? texts : []) {
      if (part.startsWith(word.slice(i))) return true;
      if (word.startsWith(part, i)) ends.add(i + part.length);
    }
  }
  return false;
}

/** Splits a rule body into `[property, value]` pairs, lowercased, with comments dropped, escapes outside quotes decoded and `!important` cut. */
export function declarations(body) {
  // A `;` ends a declaration only outside quotes, blocks and unquoted `url()` tokens, so `content: "a;b"`, `url(data:...;base64,...)`,
  // `url(x{y)` and a custom property's `{ a; b }` stay whole. `/*` opens a comment only outside quotes, so `"/* x */"` stays whole too.
  const texts = [""];
  let depth = 0;
  let quote = "";
  let escaped = false;
  for (let i = 0; i < body.length; i++) {
    const char = body[i];
    if (!quote && !escaped && body.startsWith("/*", i)) {
      const end = body.indexOf("*/", i + 2);
      i = end < 0 ? body.length : end + 1;
      continue;
    }
    // An escape outside quotes is part of a name, which CSS reads decoded, so `--br\61 nd` is the property `--brand`.
    ESCAPE.lastIndex = i;
    const escape = !quote && char === "\\" && ESCAPE.exec(body);
    if (escape) {
      texts[texts.length - 1] += decoded(escape[1], escape[2]);
      i += escape[0].length - 1;
      continue;
    }
    // An unquoted `url()` is one token, so a bracket or brace inside it is text and opens no block.
    BARE_URL.lastIndex = i;
    if (!quote && BARE_URL.test(body)) {
      const end = quotedEnd(body, i);
      texts[texts.length - 1] += body.slice(i, end + 1);
      i = end;
      continue;
    }
    if (char === ";" && !depth && !quote) texts.push("");
    else texts[texts.length - 1] += char;
    if (escaped) escaped = false;
    else if (char === "\\") escaped = true;
    else if (quote) quote = char === quote ? "" : quote;
    else if (char === '"' || char === "'") quote = char;
    else depth += "({[".includes(char) ? 1 : ")}]".includes(char) ? -1 : 0;
  }
  return texts.flatMap(/** Cuts one declaration at its first colon. */ (text) => {
    const colon = text.indexOf(":");
    return colon < 0 ? [] : [[text.slice(0, colon).trim().toLowerCase(), text.slice(colon + 1).replace(/!\s*important\s*$/i, "").trim().toLowerCase()]];
  });
}

/** Builds a check for a value that meets `seed` or reads, through `var()` at any depth, a custom property the rules set to such a value.
 * A value's strings are text, so `"var(--button)"` meets nothing. */
function reaching(rules, seed) {
  const assigned = rules.flatMap(/** Lists one rule's declarations. */ ({ body }) => declarations(body)).filter(/** Keeps custom property assignments. */ ([property]) => property.startsWith("--"));
  // Review finding shown invalid: a name counts wherever it is set, so `.button { --bg: var(--button) }` flags a footer `var(--bg)`
  // even where the footer's own scope sets `--bg` plainly. Following the cascade per element would cost far more, and this
  // over-match fails the test, where a miss would let a button style pass.
  const names = new Set();
  const meets = /** Tells whether a value meets `seed` or reads a property found so far. */ (value) => {
    const bare = unquoted(value);
    return seed(bare) || [...bare.matchAll(new RegExp(String.raw`var\(\s*(${NAME})`, "g"))].some(/** Tells whether one `var()` reads a found property. */ ([, name]) => names.has(name));
  };
  // Each pass adds the properties that read one found before it, until a pass adds none.
  for (let size = -1; size !== names.size; ) {
    size = names.size;
    for (const [property, value] of assigned) if (meets(value)) names.add(property);
  }
  return meets;
}

/** Builds a check for a value that reads a `--button` variable, directly or through custom properties the rules set from one. */
export function buttonValue(rules) {
  return reaching(rules, /** Finds a `--button` variable. */ (value) => /var\(\s*--button/.test(value));
}

/** Finds the closing quote of the string that opens at `at`, stepping over each escaped character, or the value's end if none. */
function stringEnd(value, at) {
  let i = at + 1;
  while (i < value.length && value[i] !== value[at]) i += value[i] === "\\" ? 2 : 1;
  return Math.min(i, value.length);
}

/** An unquoted `url(` that is not the tail of a longer name such as `image-url(`; CSS reads it to its `)` as one token, so a brace,
 * comma or `;` inside it is text. */
const BARE_URL = /(?<![\w-]|[^\x00-\x7f])url\(\s*[^\s"')]/iy;

/** Finds the last character of the string, escaped character or unquoted `url()` that starts at `at`, or -1 when none starts there. */
function quotedEnd(text, at) {
  if (text[at] === "\\") return at + 1;
  if (text[at] === '"' || text[at] === "'") return stringEnd(text, at);
  BARE_URL.lastIndex = at;
  if (!BARE_URL.test(text)) return -1;
  let i = at + 4;
  while (i < text.length && text[i] !== ")") i += text[i] === "\\" ? 2 : 1;
  return Math.min(i, text.length);
}

/** Drops each string and escaped character from a selector or value, leaving the names and calls CSS reads in it. */
function unquoted(text) {
  let out = "";
  for (let i = 0; i < text.length; i++) {
    const quoted = quotedEnd(text, i);
    if (quoted >= 0) i = quoted;
    else out += text[i];
  }
  return out;
}

/** Reads a value as the text it shows: each string decoded alone, escapes read and line continuations dropped, as `"\48" "arbor"`
 * shows `H` then `arbor`, and strings with only space between them joined, as `"Har" "bor"` shows one word. */
function shownText(value) {
  let text = "";
  let gap = "";
  for (let i = 0; i < value.length; i++) {
    if (value[i] !== '"' && value[i] !== "'") {
      gap += value[i];
      continue;
    }
    const end = stringEnd(value, i);
    text += (gap.trim() ? gap : "") + value.slice(i + 1, end).replace(new RegExp(`${CONTINUATION}|${ESCAPE.source}`, "gi"), /** Drops a continuation or decodes an escape. */ (_, hex, char) => (hex || char ? decoded(hex, char) : ""));
    gap = "";
    i = end;
  }
  return text + gap;
}

/** Finds where a call whose arguments start at `from` ends: the index after its closing parenthesis, skipping quoted text. */
function callEnd(value, from) {
  let depth = 1;
  let i = from;
  for (; i < value.length && depth; i++) {
    if (value[i] === '"' || value[i] === "'") i = stringEnd(value, i);
    else depth += value[i] === "(" ? 1 : value[i] === ")" ? -1 : 0;
  }
  return i;
}

/** Finds the first call to `name` outside strings, or -1; inside a string, CSS shows `var(` or `attr(` as written. */
function callAt(value, name) {
  for (let i = 0; i < value.length; i++) {
    if (value[i] === '"' || value[i] === "'") i = stringEnd(value, i);
    else if (value.startsWith(`${name}(`, i) && !/[\w-]/.test(value[i - 1] ?? "")) return i;
  }
  return -1;
}

/** Lists each text a value can show with every `attr()` outside strings read from `element`: an untyped or `raw-string` call shows
 * the attribute as a string, escaped so it shows as written, and any call shows its fallback when the element has no such attribute. */
// `declarations()` lowercases each value before this reads it, so a call written `ATTR(title)` arrives here as `attr(title)`.
function withAttributes(value, element) {
  const at = callAt(value, "attr");
  if (at < 0) return [value];
  const end = callEnd(value, at + 5);
  const [, name = "", type = "", fallback = ""] = /^attr\(\s*([^\s,()"']+)([^,"']*)(?:,([\s\S]*))?\)$/.exec(value.slice(at, end)) ?? [];
  const found = name && element.hasAttribute(name) ? element.getAttribute(name) : null;
  // Review finding shown invalid: a typed call such as `attr(n type(<number>), "x")` shows its fallback only when its attribute fails
  // the type, but this function checks no types, so it reads both. A fallback that never shows can then fail the build, which a
  // person fixes; reading only the attribute would pass a footer whose attribute fails the type and shows Harbor.
  const shown =
    found === null
      ? withAttributes(fallback, element)
      : /^\s*(raw-string|string)?\s*$/.test(type)
        ? [`"${found.replace(/["\\\n\r\f]/g, /** Escapes one character a string cannot hold as is. */ (char) => `\\${char.charCodeAt(0).toString(16)} `)}"`]
        : [found, ...withAttributes(fallback, element)];
  return withAttributes(value.slice(end), element).flatMap(/** Joins each reading of the call to one reading of the rest. */ (rest) =>
    shown.map(/** Joins one reading of the call. */ (part) => `${value.slice(0, at)}${part}${rest}`));
}

/** Builds a check for a value that names a counter style showing Harbor, or shows Harbor once each `var()` outside its strings is replaced
 * by a value the rules set for that property or by its fallback, so `var(--front) "bor"` with `--front: "Har"` shows Harbor. */
export function harborValue(rules) {
  const set = new Map();
  const counters = new Map();
  for (const { body } of rules) for (const [property, value] of declarations(body)) if (property.startsWith("--")) set.set(property, [...(set.get(property) ?? []), value]);
  for (const { counter, body } of rules) if (counter) counters.set(counter, [...(counters.get(counter) ?? []), ...declarations(body)]);
  // A counter style draws its symbols and affixes, and those of each style its `system: extends` or `fallback` names, joined in any
  // order as a numeric, alphabetic or additive style joins its symbols, so pieces that spell Harbor together are reported.
  const drawn = /** Lists the texts the counter style `name` draws, `seen` naming the styles already followed. */ (name, seen) =>
    seen.has(name)
      ? []
      : (counters.get(name) ?? []).flatMap(/** Lists one descriptor's texts, or those of the styles it names. */ ([descriptor, value]) =>
          /^(symbols|additive-symbols|prefix|suffix|negative|pad)$/.test(descriptor) ? symbolTexts(value) : /^(system|fallback)$/.test(descriptor) ? value.split(/\s+/).flatMap(/** Follows one named style. */ (next) => drawn(next, new Set([...seen, name]))) : []);
  // A property read again while its own value is replaced is a cycle; CSS then uses only its fallback.
  const texts = /** Lists each text a value can show, every `var()` replaced in turn, with `open` naming properties being replaced. */ (value, open) => {
    const at = callAt(value, "var");
    if (at < 0) return [value];
    const end = callEnd(value, at + 4);
    const [, name, fallback = ""] = new RegExp(String.raw`^var\(\s*(${NAME})\s*(?:,([\s\S]*))?\)$`).exec(value.slice(at, end)) ?? [];
    const assigned = name && !open.has(name) ? (set.get(name) ?? []).flatMap(/** Lists one set value's texts. */ (choice) => texts(choice, new Set([...open, name]))) : [];
    const parts = name ? new Set([...assigned, ...texts(fallback, open)]) : new Set([value.slice(at, end)]);
    return [...new Set(texts(value.slice(end), open).flatMap(/** Joins the text before the `var()`, each of its texts, and one text of the rest. */ (rest) => [...parts].map(/** Joins one part. */ (part) => `${value.slice(0, at)}${part}${rest}`)))];
  };
  return /** Tells whether some text the value can show names Harbor, each `attr()` read from `element` when one is given. */ (value, element) =>
    texts(value, new Set()).some(/** Searches one text and each counter style it names. */ (text) =>
      (element ? withAttributes(text, element) : [text]).some(/** Searches one reading of the text and each counter style it uses. */ (shown) =>
        /harbor/i.test(shownText(shown)) || [...styleNames(shown).map(/** Lists what one named style draws. */ (name) => drawn(name, new Set())), ...anonymousStyles(shown)].some(/** Joins one style's texts. */ (style) => joins(style, "harbor"))));
}

/** A property that renders its value as text: `content`, `quotes` or a list marker. */
const TEXT = /^(content|quotes|list-style(-type)?)$/;

/** A zero length, percentage or number, such as `0`, `.0px` or `0%`. */
const ZERO = /^[+-]?(0+\.?0*|\.0+)([a-z]+|%)?$/;

/** Tells whether a color call is fully transparent: its alpha, after `/` or as a fourth argument, is zero. */
function clearColor(call) {
  const args = /^(rgba?|hsla?|hwb|lab|lch|oklab|oklch|color)\((.*)\)$/.exec(call)?.[2] ?? "";
  const alpha = args.includes("/") ? args.split("/")[1] : args.split(",")[3];
  return alpha !== undefined && ZERO.test(alpha.trim());
}

/** Tells whether a declaration draws a button's box: a custom property assignment, a property that renders text or a border shorthand drawing no line never does.
 * Otherwise a value `button` accepts does, as does a background, padding, border or border-style value unless each part is a zero length, none or clear. */
export function drawsBox([property, value], button) {
  // An assignment renders nothing and a text property draws no box; `button` follows an assignment to each property that reads it.
  if (property.startsWith("--") || TEXT.test(property)) return false;
  // A border's width or color, or a background's position or size, paints nothing by itself, even when it reads a `--button` variable.
  if (/^(border(-(top|right|bottom|left|block|inline)(-(start|end))?)?-(width|color)|background-(position(-[xy])?|size))$/.test(property)) return false;
  // Each call, innermost first, becomes one part: `transparent` for a zero-alpha color, else `fn`, so no zero inside it reads as a width.
  let flat = value;
  while (/[\w-]*\([^()]*\)/.test(flat)) flat = flat.replace(/[\w-]*\([^()]*\)/g, /** Reads one call as clear or as drawn. */ (call) => (clearColor(call) ? "transparent" : "fn"));
  const parts = flat.split(/[\s,]+/);
  const shorthand = /^border(-(top|right|bottom|left|block|inline)(-(start|end))?)?$/.test(property);
  // A shorthand draws no line without a line style, which only a `var()` or an inherited or reverted value could still supply.
  const line = /var\(|^(inherit|revert|revert-layer)$/.test(value) || parts.some(/** Finds a style that draws a line. */ (part) => /^(solid|dashed|dotted|double|groove|ridge|inset|outset)$/.test(part));
  if (shorthand && (!line || parts.some(/** Finds a zero width or a none or hidden style. */ (part) => ZERO.test(part) || /^(none|hidden)$/.test(part)))) return false;
  if (button(value)) return true;
  if (!/^(background(-(color|image))?|padding(-[\w-]+)?|border(-(top|right|bottom|left|block|inline)(-(start|end))?)?(-style)?)$/.test(property)) return false;
  return !parts.every(/** Tells whether one part draws nothing. */ (part) => ZERO.test(part) || /^(none|hidden|transparent|#[\da-f]{3}0|#[\da-f]{6}00)$/.test(part));
}

/** Lists `page: selector` for each rule, from `css` or a `[file, html]` page, that reaches, in some state and theme, a footer element it is aimed at, failing on a selector linkedom cannot match.
 * `aimFor(rules)` reads a page's rules and returns `aimed(declarations, footer)`, which picks `footer.links`, `.lineage` (each link and all above it), some of `.parts` or none. */
export function footerReach(aimFor, css, pages) {
  const sheets = styleRules(css);
  // A theme is a root `data-theme` value the built styles name, which the theme script sets after load.
  const themes = [null, ...new Set([...css.matchAll(/\[data-theme="?([\w-]+)"?\]/g)].map(/** Reads one theme's name. */ ([, theme]) => theme))];
  // Keyframe stops and the pseudo-elements left after `inSomeState` (::selection, ::backdrop) draw no box, add no text and are skipped;
  // a `::` inside a selector's string is text, not a pseudo-element.
  const skipped = /^(from|to|[\d.]+%)$|::|:(first-line|first-letter)\b/i;
  const found = new Set();
  const unread = new Set();
  for (const [file, html] of pages) {
    const { document } = parseHTML(html);
    const inline = styleRules([...document.querySelectorAll("style")].map(/** Reads one inline style block. */ (style) => style.textContent).join("\n"));
    const links = [...document.querySelectorAll("footer a")];
    assert.ok(links.length > 0, `${file} has no footer links to check`);
    const lineage = [...new Set(links.flatMap(/** Lists a footer link and each element above it. */ (link) => {
      const up = [];
      for (let element = link; element; element = element.parentElement) up.push(element);
      return up;
    }))];
    const footer = { links, lineage, parts: [...document.querySelectorAll("footer, footer *")] };
    // A style attribute is a rule aimed only at its own element, and the custom properties it sets join the page's.
    const attributes = [...document.querySelectorAll("[style]")].map(/** Reads one style attribute. */ (element) => ({ selectors: [], body: element.getAttribute("style"), element }));
    const rules = [...sheets, ...inline, ...attributes];
    const aimed = aimFor(rules);
    for (const { body, element } of attributes) if (aimed(declarations(body), footer).includes(element)) found.add(`${file}: ${element.localName} style="${body}"`);
    const aims = rules.map(/** Picks the footer elements one rule may not reach. */ ({ selectors, body }) => ({ selectors, at: aimed(declarations(body), footer) })).filter(/** Keeps the rules aimed at some. */ ({ at }) => at.length);
    for (const theme of themes) {
      if (theme) document.documentElement.setAttribute("data-theme", theme);
      else document.documentElement.removeAttribute("data-theme");
      for (const { selectors, at } of aims) {
        for (const selector of selectors) {
          const rest = inSomeState(selector);
          if (skipped.test(unquoted(rest))) continue;
          try {
            if (at.some(/** Tells whether the selector reaches this footer element. */ (element) => element.matches(rest))) found.add(`${file}: ${selector}`);
          } catch {
            unread.add(selector);
          }
        }
      }
    }
  }
  assert.deepEqual([...unread], [], "these selectors could not be matched against the footer");
  return [...found];
}

/** Aims a page's rules that draw a button's box at the footer links, and at all above them when they set a button color. */
export function buttonAim(rules) {
  const button = buttonValue(rules);
  // `a { color: inherit }` hands a link its ancestors' color, so a rule giving any of them a button color counts too.
  return /** Picks the footer elements one rule's declarations style as a button. */ (declared, footer) => {
    if (!declared.some(/** Tells whether one declaration draws a button's box. */ (declaration) => drawsBox(declaration, button))) return [];
    return declared.some(/** Finds a button text color. */ ([property, value]) => property === "color" && button(value)) ? footer.lineage : footer.links;
  };
}

/** Tells whether a declaration shows Harbor, on `element` when one is given: a property that renders its value as text (`content`,
 * `quotes` or a list marker), read through `harbor`; a font family or other name in a value is never shown. */
export function namesHarbor([property, value], harbor, element) {
  return TEXT.test(property) && harbor(value, element);
}

/** Aims a page's rules that show Harbor at each footer element they show it on, reading any `attr()` from that element. */
export function harborAim(rules) {
  const harbor = harborValue(rules);
  return /** Picks the footer elements one rule's declarations show Harbor on. */ (declared, footer) =>
    footer.parts.filter(/** Tells whether the declarations show Harbor on one element. */ (element) => declared.some(/** Tells whether one declaration shows Harbor there. */ (declaration) => namesHarbor(declaration, harbor, element)));
}

/** Finds the `>` that ends the opening tag whose attributes start at `at`, reading each quoted or braced value whole, or -1 when none does. */
function tagEnd(html, at) {
  for (let i = at; i < html.length; i++) {
    if (html[i] === '"' || html[i] === "'") {
      const close = html.indexOf(html[i], i + 1);
      if (close < 0) return -1;
      i = close;
    } else if (html[i] === "{") {
      i = expressionEnd(html, i);
      if (i >= html.length) return -1;
    } else if (html[i] === ">") return i;
  }
  return -1;
}

/** Finds the `</a>` that closes the link whose opening tag ends at `from`, counting links nested in it and reading each tag whole, or null when none does. */
function closingTag(markup, from) {
  let depth = 1;
  for (let i = from + 1; i < markup.length; i++) {
    // Braced text such as `{'</a>'}` is an expression, so it is skipped whole.
    if (markup[i] === "{") {
      i = expressionEnd(markup, i);
      if (i >= markup.length) return null;
      continue;
    }
    if (markup[i] !== "<" || !/[A-Za-z/]/.test(markup[i + 1] ?? "")) continue;
    // A `</a>` inside a quoted attribute of a descendant is text: tagEnd reads each tag whole, so the link does not end there.
    const end = tagEnd(markup, i + 1);
    if (end < 0) return null;
    const tag = markup.slice(i, end + 1);
    if (/^<a(?=[\s/>])/.test(tag)) depth++;
    else if (/^<\/a\s*>$/.test(tag) && --depth === 0) return { index: i, length: tag.length };
    i = end;
  }
  return null;
}

/** Lists each `<a>` element in a markup with its attribute text and label, failing when a link's tag or closing tag cannot be read, so no link is skipped unchecked. */
function anchorElements(markup) {
  return [...markup.matchAll(/<a(?=[\s/>])/g)].map(/** Reads one `<a>` element, a `<a-something>` tag or a `>` inside a value never ending it early. */ ({ index }) => {
    const open = tagEnd(markup, index + 2);
    const close = open < 0 ? null : closingTag(markup, open);
    assert.ok(close, "Header.astro has a link whose tag or closing tag cannot be read");
    return { index, open, close, length: close.index + close.length - index, attributes: markup.slice(index + 2, open), label: markup.slice(open + 1, close.index).trim() };
  });
}

/** Lists each attribute in an opening tag's text as its name and raw value, reading a quoted or braced value whole so text inside it is never a name. */
function attributeList(text) {
  const list = [];
  let i = 0;
  while (i < text.length) {
    const name = /^[^\s"'=<>\/{}]+/.exec(text.slice(i));
    if (!name) {
      i++;
      continue;
    }
    i += name[0].length;
    const equals = /^\s*=\s*/.exec(text.slice(i));
    if (!equals) {
      list.push([name[0], undefined]);
      continue;
    }
    i += equals[0].length;
    const end = valueEnd(text, i);
    list.push([name[0], text.slice(i, end)]);
    i = end;
  }
  return list;
}

/** Finds where the attribute value starting at `at` ends: after its closing quote, after its braced expression, or before the next space or `>`. */
function valueEnd(text, at) {
  if (text[at] === '"' || text[at] === "'") {
    const close = text.indexOf(text[at], at + 1);
    return close < 0 ? text.length : close + 1;
  }
  if (text[at] === "{") return Math.min(expressionEnd(text, at) + 1, text.length);
  return at + /^[^\s"'=<>`]*/.exec(text.slice(at))[0].length;
}

/** Matches a value that is exactly the call to action's destination: bare, quoted, or a braced string with nothing else inside it. */
const ACCESS = /^(?:\/#access|"\/#access"|'\/#access'|\{\s*(?:"\/#access"|'\/#access'|`\/#access`)\s*\})$/;

/** Tells whether an anchor's attributes give `href` as exactly `/#access`, so a `data-href` or text inside another value does not count. */
function isCallToAction(attributes) {
  // Kept as written: `href` must be the whole attribute name, so `xlink:href` and `data-href` never count.
  // The scan has no lookbehind, so `:` cannot come before `href`; an earlier review read one that let it.
  return attributeList(attributes).some(/** Tells whether one attribute is `href` set to the call to action's destination. */ ([name, value]) => name.toLowerCase() === "href" && ACCESS.test(value ?? ""));
}

/** Takes each HTML comment and each Astro JSX comment out of a nav's markup, reading each tag whole so a comment opener inside a quoted or braced value stays text. */
function withoutComments(markup) {
  let text = "";
  let i = 0;
  while (i < markup.length) {
    if (markup.startsWith("<!--", i) || markup.startsWith("{/*", i)) {
      const html = markup.startsWith("<!--", i);
      const end = markup.indexOf(html ? "-->" : "*/}", i + (html ? 4 : 3));
      if (end < 0) return text + markup.slice(i);
      i = end + 3;
    } else if (markup[i] === "{") {
      const end = expressionEnd(markup, i);
      if (end >= markup.length) return text + markup.slice(i);
      text += markup.slice(i, end + 1);
      i = end + 1;
    } else if (markup[i] === "<" && /[A-Za-z/]/.test(markup[i + 1] ?? "")) {
      const end = tagEnd(markup, i + 1);
      if (end < 0) return text + markup.slice(i);
      text += markup.slice(i, end + 1);
      i = end + 1;
    } else text += markup[i++];
  }
  return text;
}

/** Reads a Header.astro nav's markup, attributes included, from `<nav` to `</nav>`, without comments and without its one call to action: the link to `/#access`, the only nav link that may look like a button. */
export function headerNavMarkup(source) {
  const start = source.indexOf("<nav");
  const end = source.indexOf("</nav>");
  assert.ok(start >= 0 && end > start && !source.includes("<nav", start + 1), "Header.astro needs exactly one nav element");
  // Comments are not rendered, so they are taken out before any link is read.
  const markup = withoutComments(source.slice(start, end + "</nav>".length));
  const calls = anchorElements(markup).filter(/** Tells whether an anchor is the call to action, by its href. */ ({ attributes }) => isCallToAction(attributes));
  assert.equal(calls.length, 1, "Header.astro needs exactly one link to /#access");
  // Only the call to action's own tags go; its label and any link nested in it stay, so each of those is still read.
  const [call] = calls;
  return markup.slice(0, call.index) + markup.slice(call.open + 1, call.close.index) + markup.slice(call.close.index + call.close.length);
}

/** Lists each `<a>` left in a Header.astro nav as its HTML and label, so every nav link but the call to action is checked. */
export function headerNavLinks(source) {
  const markup = headerNavMarkup(source);
  return anchorElements(markup).map(/** Reads one link's HTML and label. */ ({ index, length, label }) => ({ html: markup.slice(index, index + length), label }));
}

/** Joins the contents of each `<style>` block in a component, so a scoped style in Header.astro is read with the stylesheets. */
export function styleBlocks(source) {
  // Kept as an over-flag: Astro's `data-astro-cid-*` attributes are absent from this source, so a scoped selector matches every element it names and can flag a rule the built page would not reach.
  // A scoped rule is never missed this way, since the unscoped match finds every element the scoped one could.
  return [...source.matchAll(/<style\b[^>]*>([\s\S]*?)<\/style>/g)].map(/** Reads one style block's CSS. */ ([, css]) => css).join("\n");
}

// Kept as an over-flag: `button.foo` and `button!` are not the `button` token in HTML, but this name stops at punctuation, so they count as the button class.
// The cost is a false alarm on a nav link with such a class, and the live header has none; a real `button` token is always matched.
/** Matches the word `button` as a whole class name, with no letter, digit, `_` or `-` on either side. */
const BUTTON_NAME = /(?<![\w-])button(?![\w-])/;

/** Gives the character a code point names, or the text as written when the code point is past U+10FFFF. */
function codeText(text, code) {
  return code <= 0x10ffff ? String.fromCodePoint(code) : text;
}

/** Reads each HTML numeric character reference in a quoted or unquoted class value as the character it names, with or without its `;`, so `but&#116;on` reads as `button`. */
function htmlText(text) {
  return text.replace(/&#(?:x([0-9a-f]+)|(\d+));?/gi, /** Decodes one numeric character reference. */ (match, hex, dec) => codeText(match, parseInt(hex ?? dec, hex === undefined ? 10 : 16)));
}

/** Gives the character a JavaScript control-letter escape names, such as `\t` for a tab. */
const CONTROL_ESCAPES = { b: "\b", f: "\f", n: "\n", r: "\r", t: "\t", v: "\v", 0: "\0" };

/** Reads each JavaScript escape in a string literal in one pass, so `\\u0062` is a backslash then text, never an escape for `b`. */
function jsText(literal) {
  return literal.replace(/\\(\r\n|[\n\r\p{Zl}\p{Zp}])|\\u\{([0-9a-fA-F]+)\}|\\u([0-9a-fA-F]{4})|\\x([0-9a-fA-F]{2})|\\([\s\S])/gu, /** Decodes one escape: a line continuation joins, a code escape gives its character, and any other escape gives the character it names. */ (match, lineBreak, long, uni, hex, other) => {
    if (lineBreak !== undefined) return "";
    if (other !== undefined) return CONTROL_ESCAPES[other] ?? other;
    return codeText(match, parseInt(long ?? uni ?? hex, 16));
  });
}

/** Finds the `}` that closes the `{` at `at`, skipping quoted and backtick text, or the html's length if none does. */
function expressionEnd(html, at) {
  let depth = 0;
  for (let i = at; i < html.length; i++) {
    if (html[i] === '"' || html[i] === "'" || html[i] === "`") i = Math.max(stringEnd(html, i), i);
    else if (html[i] === "{") depth++;
    else if (html[i] === "}" && --depth === 0) return i;
  }
  return html.length;
}

/** Tells whether a spread `{...x}` appears in the markup, skipping quoted attribute values and reading braced expressions whole, so a quote inside one never opens a value. */
function hasSpread(markup) {
  let depth = 0;
  for (let i = 0; i < markup.length; i++) {
    const char = markup[i];
    if (char === "{") {
      if (/^\{\s*\.\.\./.test(markup.slice(i))) return true;
      depth++;
    } else if (char === "}" && depth > 0) depth--;
    else if (depth > 0 && /["'`]/.test(char)) i = Math.max(stringEnd(markup, i), i);
    else if (depth === 0 && char === "=") {
      const value = /^\s*(["'])/.exec(markup.slice(i + 1));
      if (value) i = Math.max(markup.indexOf(value[1], i + 1 + value[0].length), i);
    }
  }
  return false;
}

/** Tells whether a header nav link's HTML gives it the button class: a class holding `button` as a whole name, quoted or not, a class expression that is not only string literals, a spread attribute, or a class value still holding a `&` after decoding, since the scanner cannot read what those give. */
export function buttonClassed(html) {
  // Kept as an over-flag: the scan reads every element inside the link, as it does for `class`, so a spread on a child counts; a spread can carry a button class the scanner cannot read.
  // Limiting spreads to the opening tag would let a child's spread pass unread, so the link's markup is read whole, descendants included.
  // A quoted attribute value is literal text, so `title="{...x}"` is not a spread, while a quote inside braces is a JavaScript string.
  if (hasSpread(html)) return true;
  // Kept as an over-flag: `\b` also matches the `class` at the end of `data-class`, since `-` is not a word character, so `data-class="button"` counts as the button class.
  // No `data-class` attribute exists in `landing/src`, so the cost is a false alarm on a nav link that carries one; a real `class` attribute is always matched.
  return [...html.matchAll(/\bclass(?::list)?\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`{]+)|\{)/gi)].some(/** Tells whether one class attribute gives the button class. */ (match) => {
    const quoted = match[1] ?? match[2] ?? match[3];
    if (quoted !== undefined) {
      const text = htmlText(quoted);
      return text.includes("&") || BUTTON_NAME.test(text);
    }
    const at = match.index + match[0].length - 1;
    const expression = html.slice(at + 1, expressionEnd(html, at));
    const strings = expression.match(/"[^"]*"|'[^']*'/g) ?? [];
    return !/^[\s,[\]]*$/.test(expression.replace(/"[^"]*"|'[^']*'/g, "")) || strings.some(/** Tells whether one string literal holds the button class. */ (string) => BUTTON_NAME.test(jsText(string)));
  });
}

/** Takes out the `padding-left` and `border-left` declarations of each `.signIn` rule, the divider the Developer sign in link draws, which the scanner reads as a box. */
export function dividerless(styles) {
  return styles.replace(/\.signIn\s*\{[^}]*\}/g, /** Takes the divider out of one `.signIn` rule. */ (rule) => rule.replace(/\b(padding-left|border-left)\s*:[^;}]*;?/g, ""));
}
