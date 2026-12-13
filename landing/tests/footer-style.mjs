// The footer style scanner: reads built styles as rules and finds any that give a footer link a button's look or show Harbor in the footer.
import assert from "node:assert/strict";
import { TokenType, mutateIdent, tokenize } from "@csstools/css-tokenizer";
import { parseHTML } from "linkedom";

/** Reads CSS as the tokens CSS Syntax defines, `[type, text, start, end, data]`: a string, comment or unquoted `url()` is one token,
 * a name's escapes are decoded in its data, and `ur\6c(x{y)` is a url token like `url(x{y)`. */
function tokens(css) {
  return tokenize({ css }).filter(/** Drops the end-of-file token. */ ([type]) => type !== TokenType.EOF);
}

/** Tells whether a token means anything to CSS: any token but whitespace and comments. */
function meaningful([type]) {
  return type !== TokenType.Whitespace && type !== TokenType.Comment;
}

/** Each token type that opens a call or block, and the type that closes it. */
const CLOSER = new Map([
  [TokenType.Function, TokenType.CloseParen],
  [TokenType.OpenParen, TokenType.CloseParen],
  [TokenType.OpenSquare, TokenType.CloseSquare],
  [TokenType.OpenCurly, TokenType.CloseCurly],
]);

/** Updates `open`, the closers still awaited, for `token` and returns it: an opener adds its closer, the awaited closer ends it, and
 * any other closer is text, as CSS reads a stray `)`. */
function nest(open, [type]) {
  if (CLOSER.has(type)) open.push(CLOSER.get(type));
  else if (type === open.at(-1)) open.pop();
  return open;
}

/** Splits tokens at each token the check `at` accepts outside nested calls and blocks, dropping the tokens it splits at. */
function split(list, at) {
  const open = [];
  return list.reduce(/** Adds one token to the last part, or starts a part. */ (parts, token) => {
    if (!open.length && at(token)) parts.push([]);
    else parts.at(-1).push(token);
    nest(open, token);
    return parts;
  }, [[]]);
}

/** Tells whether a token is a comma. */
function comma([type]) {
  return type === TokenType.Comma;
}

/** Reads a name token as the lowercase name it writes, escapes decoded, or "" for any other token. */
function nameOf(token) {
  return token?.[0] === TokenType.Ident ? token[4].value.toLowerCase() : "";
}

/** Writes a decoded name with only the escapes CSS needs to read it back as that name, as `1mark` writes `\31 mark`. */
function nameText(value) {
  const ident = [TokenType.Ident, "", -1, -1, { value }];
  mutateIdent(ident, value);
  return ident[1];
}

/** Writes tokens back as CSS text with each name decoded, as `c\6f ntent` writes `content`; a string or unquoted `url()` keeps its
 * text as written, and a comment becomes a space, which keeps the tokens on each side apart as CSS reads them. */
function written(list) {
  return list.map(/** Writes one token. */ ([type, text, , , data]) => {
    if (type === TokenType.Ident) return nameText(data.value);
    if (type === TokenType.Function) return `${data.value}(`;
    if (type === TokenType.AtKeyword) return `@${data.value}`;
    if (type === TokenType.Hash) return `#${data.value}`;
    if (type === TokenType.Dimension && text.includes("\\")) return `${data.value}${data.unit}`;
    return type === TokenType.Comment ? " " : text;
  }).join("");
}

/** Writes tokens as the lowercase, trimmed text `declarations()` returns, with names decoded and each comment written as a space. */
function valueOf(list) {
  return written(list).trim().toLowerCase();
}

/** Splits a stylesheet into rules, each with its selector list and only its own declarations, and reads a nested rule's selector inside
 * its parent's. A brace or `;` counts only as a token outside any call or `[]`, so `"Harbor {}"`, `url(x{y)` and `:is({b})` stay whole. */
export function styleRules(css) {
  const rules = [];
  // Each open block keeps `from` (where its head starts), `at` (its `{`), `cuts` (the nested blocks to drop from its body),
  // `rule` (the rule it fills, if any) and `scope` (the rule its children nest in).
  const open = [];
  const close = /** Ends the innermost open block at `end` and sets its rule's body to the text up to there, less its nested blocks. */ (end) => {
    const block = open.pop();
    let [body, at] = ["", block.at + 1];
    for (const [cut, stop] of block.cuts) [body, at] = [body + css.slice(at, cut), stop];
    if (block.rule) block.rule.body = body + css.slice(at, end);
    open.at(-1)?.cuts.push([block.from, end + 1]);
  };
  const list = tokens(css);
  // `inner` holds the closers still awaited by the calls and `[]` blocks opened in the current head.
  const inner = [];
  let head = [];
  let from = 0;
  for (let i = 0; i < list.length; i++) {
    const [type, , start] = list[i];
    if (inner.length || ![TokenType.OpenCurly, TokenType.CloseCurly, TokenType.Semicolon].includes(type)) {
      if (type !== TokenType.Comment) head.push(list[i]);
      nest(inner, list[i]);
    } else if (type === TokenType.OpenCurly) {
      const words = head.filter(meaningful);
      // Inside a rule, `--name: {` starts a custom property whose value holds a {}-block, never a nested rule, as CSS reads it.
      if (open.length && nameOf(words[0]).startsWith("--") && words[1]?.[0] === TokenType.Colon) {
        const end = blockEnd(list, i);
        head.push(...list.slice(i, end + 1));
        i = end;
        continue;
      }
      const text = head.map(/** Reads one token as written. */ ([, raw]) => raw).join("").trim();
      const scope = open.at(-1)?.scope;
      // A `@counter-style` keeps its name, escapes decoded, and reaches no element; a value that names the style shows its symbols.
      const counter = words.length === 2 && words[0][0] === TokenType.AtKeyword && words[0][4].value.toLowerCase() === "counter-style" ? nameOf(words[1]) : "";
      // An at-rule such as `@media` inside a rule applies its declarations to that rule's selectors; one outside any rule has none.
      const selectors = counter ? [] : text.startsWith("@") ? scope?.selectors : text && selectorList(head).map(/** Reads one selector inside its parent's. */ (selector) => (scope ? nestedIn(selector, scope.selectors) : selector));
      const rule = selectors ? { selectors, body: "", ...(counter && { counter }) } : null;
      if (rule) rules.push(rule);
      open.push({ from, at: start, cuts: [], rule, scope: text.startsWith("@") ? scope : (rule ?? scope) });
      [head, from] = [[], start + 1];
    } else {
      if (type === TokenType.CloseCurly && open.length) close(start);
      [head, from] = [[], start + 1];
    }
  }
  // CSS closes each block still open where the stylesheet ends.
  while (open.length) close(css.length);
  return rules;
}

/** Finds the index of the `}` token that closes the `{` at `at`, reading the calls and blocks inside, or the last index if none does. */
function blockEnd(list, at) {
  const open = [];
  for (let i = at; i < list.length; i++) if (!nest(open, list[i]).length) return i;
  return list.length - 1;
}

/** Reads a nested selector inside its parent's list: each `&` token becomes the list in `:is()`, and a selector with no `&` gets
 * that `:is()` and a space in front, as CSS nesting reads it. */
function nestedIn(selector, parents) {
  const is = `:is(${parents.join(", ")})`;
  const list = tokens(selector);
  const amp = /** Tells whether a token is the nesting `&`. */ ([type, text]) => type === TokenType.Delim && text === "&";
  return list.some(amp) ? list.map(/** Writes one token, `&` as the parents. */ (token) => (amp(token) ? is : token[1])).join("") : `${is} ${selector}`;
}

/** Cuts a selector list's tokens at commas outside calls and blocks, and writes each selector as written, trimmed. */
function selectorList(head) {
  return split(head, comma).map(/** Writes one selector. */ (part) => part.map(/** Reads one token as written. */ ([, raw]) => raw).join("").trim());
}

/** Rewrites a selector's link states as `:is(*)`, or as `:not(*)` under an odd number of `:not(`, so it matches a link whenever
 * some state would, as `.footer a:not(:hover)` does a resting link; ::before, ::after and ::marker, which add content, become `:is(*)`. */
// Review finding shown invalid: a `:` quoted as in `[title^=":hover"]` or escaped as in `.x\:hover` is part of a string or name token,
// never a colon token, so neither is rewritten; the state-name test checks both cases.
function inSomeState(selector) {
  const list = tokens(selector);
  const negated = [];
  let out = "";
  for (let i = 0; i < list.length; i++) {
    const [type, text, , , data] = list[i];
    if (type === TokenType.Colon) {
      const element = list[i + 1]?.[0] === TokenType.Colon ? nameOf(list[i + 2]) : "";
      const state = nameOf(list[i + 1]);
      if (/^(before|after|marker)$/.test(element) || /^(before|after)$/.test(state)) {
        out += ":is(*)";
        i += element ? 2 : 1;
        continue;
      }
      if (/^(hover|focus-visible|focus-within|focus|active|visited)$/.test(state)) {
        out += negated.filter(Boolean).length % 2 ? ":not(*)" : ":is(*)";
        i += 1;
        continue;
      }
    }
    if (type === TokenType.Function || type === TokenType.OpenParen) negated.push(type === TokenType.Function && data.value.toLowerCase() === "not" && list[i - 1]?.[0] === TokenType.Colon);
    if (type === TokenType.CloseParen) negated.pop();
    out += text;
  }
  return out;
}

/** Tells whether a selector, its link states already rewritten, adds no text and draws no box: a percentage keyframe stop, or a
 * selector naming a pseudo-element left after `inSomeState` (::selection, ::backdrop) or `:first-line`; a `::` inside its strings is text. */
function skipped(selector) {
  const words = tokens(selector).filter(meaningful);
  if (words.length === 1 && words[0][0] === TokenType.Percentage) return true;
  return words.some(/** Finds a pseudo-element or `:first-line`. */ ([type], i) => type === TokenType.Colon && (words[i + 1]?.[0] === TokenType.Colon || /^first-(line|letter)$/.test(nameOf(words[i + 1]))));
}

/** Lists the names a declaration's value can use as counter styles: each name outside its strings except the first argument of
 * `counter()`, `counters()` or `attr()`, which names a counter or attribute, so `attr(title)` uses no style. */
// Review finding shown invalid: an anonymous `symbols()` style has no name to list here, but `anonymousStyles()` reads its symbols
// and `harborValue` joins them like a named style's, so `list-style-type: symbols(cyclic "Harbor")` is reported.
function styleNames(value) {
  const words = tokens(value).filter(meaningful);
  const named = /** Tells whether the word at `i` is a counter's or attribute's name. */ (i) => words[i - 1]?.[0] === TokenType.Function && /^(counters?|attr)$/i.test(words[i - 1][4].value);
  return words.flatMap(/** Keeps one style name. */ (word, i) => (word[0] === TokenType.Ident && !named(i) ? [nameOf(word)] : []));
}

/** Finds the first call to `name` outside strings in `value`: where it starts, where it ends after its `)`, the argument tokens before
 * its first top-level comma, and the text after that comma, its fallback, or "" when there is none. */
function call(value, name) {
  const list = tokens(value);
  const at = list.findIndex(/** Finds the call's name. */ ([type, , , , data]) => type === TokenType.Function && data.value.toLowerCase() === name);
  if (at < 0) return null;
  const open = [];
  const shut = list.findIndex(/** Finds the token that closes the call. */ (token, i) => i >= at && !nest(open, token).length);
  const args = list.slice(at + 1, shut < 0 ? list.length : shut);
  const close = shut < 0 ? value.length : list[shut][2];
  const [head, ...rest] = split(args, comma);
  return { start: list[at][2], end: shut < 0 ? value.length : close + 1, head, fallback: rest.length ? value.slice(args[head.length][3] + 1, close) : "" };
}

/** Lists the symbol texts of each anonymous `symbols()` style a value uses outside its strings, one list per style. */
function anonymousStyles(value) {
  const found = call(value, "symbols");
  return found ? [symbolTexts(found.head), ...anonymousStyles(value.slice(found.end))] : [];
}

/** Lists the lowercase text each symbol token in a counter-style descriptor draws, each string decoded, so `"\48 arbor"` reads
 * `harbor`; `declarations()` has decoded and lowercased the rest. */
function symbolTexts(list) {
  return list.filter(/** Keeps a symbol. */ (token) => meaningful(token) && !comma(token)).map(/** Reads one symbol's text. */ ([type, text, , , data]) => (type === TokenType.String ? data.value.toLowerCase() : text));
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

/** Splits a rule body into `[property, value]` pairs, lowercased, with each comment written as a space, names decoded and `!important` cut. */
export function declarations(body) {
  // A `;` ends a declaration only outside calls and blocks, and a string or `url()` is one token, so `content: "a;b"`,
  // `url(data:...;base64,...)`, `url(x{y)` and a custom property's `{ a; b }` stay whole.
  return split(tokens(body), /** Tells whether a token is a `;`. */ ([type]) => type === TokenType.Semicolon).flatMap(/** Cuts one declaration at its first colon. */ (part) => {
    const colon = part.findIndex(/** Finds a colon. */ ([type]) => type === TokenType.Colon);
    if (colon < 0) return [];
    const value = part.slice(colon + 1);
    const words = value.filter(meaningful);
    const bang = words.at(-2);
    const cut = nameOf(words.at(-1)) === "important" && bang?.[0] === TokenType.Delim && bang[1] === "!" ? value.indexOf(bang) : value.length;
    return [[valueOf(part.slice(0, colon)), valueOf(value.slice(0, cut))]];
  });
}

/** Lists the custom properties a value reads through `var()` outside its strings, at any depth. */
function reads(value) {
  const words = tokens(value).filter(meaningful);
  return words.flatMap(/** Reads the property one `var()` names. */ ([type, , , , data], i) => (type === TokenType.Function && data.value.toLowerCase() === "var" && nameOf(words[i + 1]).startsWith("--") ? [nameOf(words[i + 1])] : []));
}

/** Builds a check for a value whose `var()` reads meet `seed`, or that read, at any depth, a custom property the rules set to such a
 * value. A value's strings are text, so `"var(--button)"` reads nothing. */
function reaching(rules, seed) {
  const assigned = rules.flatMap(/** Lists one rule's declarations. */ ({ body }) => declarations(body)).filter(/** Keeps custom property assignments. */ ([property]) => property.startsWith("--"));
  // Review finding shown invalid: a name counts wherever it is set, so `.button { --bg: var(--button) }` flags a footer `var(--bg)`
  // even where the footer's own scope sets `--bg` plainly. Following the cascade per element would cost far more, and this
  // over-match fails the test, where a miss would let a button style pass.
  const names = new Set();
  const meets = /** Tells whether a value meets `seed` or reads a property found so far. */ (value) => {
    const read = reads(value);
    return seed(read) || read.some(/** Tells whether one read property was found. */ (name) => names.has(name));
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
  return reaching(rules, /** Finds a `--button` variable. */ (read) => read.some(/** Tells whether one name is a button's. */ (name) => name.startsWith("--button")));
}

/** Reads a value as the text it shows: each string decoded alone, escapes read and line continuations dropped, as `"\48" "arbor"`
 * shows `H` then `arbor`, and strings with only space between them joined, as `"Har" "bor"` shows one word. */
function shownText(value) {
  let text = "";
  let gap = "";
  for (const [type, raw, , , data] of tokens(value)) {
    if (type !== TokenType.String) {
      // Review finding shown invalid: no comment reaches this gap. Every value read here comes from `declarations()`, which writes
      // each comment as a space, so `content: "Har"/**/"bor"` arrives as `"har" "bor"` and shows Harbor; a typed `attr()` is read
      // through the same `valueOf()`, and an untyped one becomes a string.
      gap += raw;
      continue;
    }
    text += (gap.trim() ? gap : "") + data.value;
    gap = "";
  }
  return text + gap;
}

/** Lists each text a value can show with every `attr()` outside strings read from `element`: an untyped or `raw-string` call shows the
 * attribute as a string, escaped so it shows as written, a typed one reads it as a value, and any shows its fallback when it is missing. */
// `declarations()` lowercases each value before this reads it, so a call written `ATTR(title)` arrives here as `attr(title)`.
function withAttributes(value, element) {
  const found = call(value, "attr");
  if (!found) return [value];
  const [first, ...type] = found.head.filter(meaningful);
  const name = nameOf(first);
  const attribute = name && element.hasAttribute(name) ? element.getAttribute(name) : null;
  // Review finding shown invalid: a typed call such as `attr(n type(<number>), "x")` shows its fallback only when its attribute fails
  // the type, but this function checks no types, so it reads both. A fallback that never shows can then fail the build, which a
  // person fixes; reading only the attribute would pass a footer whose attribute fails the type and shows Harbor.
  let shown;
  if (attribute === null) shown = withAttributes(found.fallback, element);
  else if (type.length === 0 || (type.length === 1 && /^(raw-string|string)$/.test(nameOf(type[0])))) {
    shown = [`"${attribute.replace(/["\\\n\r\f]/g, /** Escapes one character a string cannot hold as is. */ (char) => `\\${char.charCodeAt(0).toString(16)} `)}"`];
  } else shown = [valueOf(tokens(attribute)), ...withAttributes(found.fallback, element)];
  return withAttributes(value.slice(found.end), element).flatMap(/** Joins each reading of the call to one reading of the rest. */ (rest) =>
    shown.map(/** Joins one reading of the call. */ (part) => `${value.slice(0, found.start)}${part}${rest}`));
}

/** Builds a check for a value that names a counter style showing Harbor, or shows Harbor once each `var()` outside its strings is replaced
 * by a value the rules set for that property or by its fallback, so `var(--front) "bor"` with `--front: "Har"` shows Harbor. */
export function harborValue(rules) {
  const set = new Map();
  const counters = new Map();
  for (const { body } of rules) for (const [property, value] of declarations(body)) if (property.startsWith("--")) set.set(property, [...(set.get(property) ?? []), value]);
  for (const { counter, body } of rules) if (counter) counters.set(counter, [...(counters.get(counter) ?? []), ...declarations(body)]);
  // A counter style draws its symbols and affixes, and those of the style its `system: extends` or `fallback` names, joined in any
  // order as a numeric, alphabetic or additive style joins its symbols, so pieces that spell Harbor together are reported.
  const drawn = /** Lists the texts the counter style `name` draws, `seen` naming the styles already followed. */ (name, seen) =>
    seen.has(name)
      ? []
      : (counters.get(name) ?? []).flatMap(/** Lists one descriptor's texts, or those of the style it names. */ ([descriptor, value]) => {
          const words = tokens(value).filter(meaningful);
          if (/^(symbols|additive-symbols|prefix|suffix|negative|pad)$/.test(descriptor)) return symbolTexts(words);
          // `system` names a style only after `extends`; its other values, such as `cyclic`, are algorithms, even where a style shares the name.
          const next = nameOf(descriptor === "fallback" ? words[0] : descriptor === "system" && nameOf(words[0]) === "extends" ? words[1] : undefined);
          return next ? drawn(next, new Set([...seen, name])) : [];
        });
  // A property read again while its own value is replaced is a cycle; CSS then uses only its fallback.
  const texts = /** Lists each text a value can show, every `var()` replaced in turn, with `open` naming properties being replaced. */ (value, open) => {
    const found = call(value, "var");
    if (!found) return [value];
    const [first, extra] = found.head.filter(meaningful);
    const name = nameOf(first).startsWith("--") && !extra ? nameOf(first) : "";
    const assigned = name && !open.has(name) ? (set.get(name) ?? []).flatMap(/** Lists one set value's texts. */ (choice) => texts(choice, new Set([...open, name]))) : [];
    const parts = name ? new Set([...assigned, ...texts(found.fallback, open)]) : new Set([value.slice(found.start, found.end)]);
    return [...new Set(texts(value.slice(found.end), open).flatMap(/** Joins the text before the `var()`, each of its texts, and one text of the rest. */ (rest) => [...parts].map(/** Joins one part. */ (part) => `${value.slice(0, found.start)}${part}${rest}`)))];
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

/** Tells whether a color call's tokens draw nothing: its alpha, after `/` or as a fourth argument, is zero. */
// Review finding shown invalid: an alpha written as math, such as `rgb(0 0 0 / calc(0))`, is not read as zero and counts as a box.
// Evaluating CSS math is beyond this guard, and the miss only fails the build on a clear color, which a person rewrites, where
// reading an unknown alpha as clear would pass a painted one.
function clearColor([name, ...rest]) {
  if (name[0] !== TokenType.Function || !/^(rgba?|hsla?|hwb|lab|lch|oklab|oklch|color)$/i.test(name[4].value)) return false;
  const args = rest.at(-1)?.[0] === TokenType.CloseParen ? rest.slice(0, -1) : rest;
  const slashed = split(args, /** Tells whether a token is a `/`. */ ([type, text]) => type === TokenType.Delim && text === "/");
  const alpha = (slashed.length > 1 ? slashed[1] : split(args, comma)[3])?.filter(meaningful);
  return alpha?.length === 1 && ZERO.test(alpha[0][1]);
}

/** Splits a value into its top-level parts, each call one part, `transparent` for a fully transparent color and `fn` for any other,
 * so no zero inside a call reads as a width. */
function valueParts(value) {
  const list = tokens(value);
  const parts = [];
  for (let i = 0; i < list.length; i++) {
    if (CLOSER.has(list[i][0])) {
      let end = i;
      for (const open = nest([], list[i]); open.length && end < list.length - 1; ) nest(open, list[++end]);
      parts.push(clearColor(list.slice(i, end + 1)) ? "transparent" : "fn");
      i = end;
    } else if (list[i][0] === TokenType.URL || list[i][0] === TokenType.BadURL) parts.push("fn");
    else if (meaningful(list[i]) && !comma(list[i])) parts.push(list[i][1]);
  }
  return parts;
}

/** Tells whether a declaration draws a button's box: a custom property assignment, a property that renders text or a border shorthand drawing no line never does.
 * Otherwise a value `button` accepts does, as does a background, padding, border or border-style value unless each part is a zero length, none or clear. */
// Review finding shown invalid: `drawsBox` reads no CSS grammar, so a value the browser drops, such as `padding: 1 px` or
// `padding: banana`, still counts as a box. That over-match fails the test, where a grammar miss would let a button style pass.
export function drawsBox([property, value], button) {
  // An assignment renders nothing and a text property draws no box; `button` follows an assignment to each property that reads it.
  if (property.startsWith("--") || TEXT.test(property)) return false;
  // A border's width or color, or a background's position or size, paints nothing by itself, even when it reads a `--button` variable.
  if (/^(border(-(top|right|bottom|left|block|inline)(-(start|end))?)?-(width|color)|background-(position(-[xy])?|size))$/.test(property)) return false;
  const parts = valueParts(value);
  const shorthand = /^border(-(top|right|bottom|left|block|inline)(-(start|end))?)?$/.test(property);
  // A shorthand draws no line without a line style, which only a `var()` or an inherited or reverted value could still supply.
  const line = call(value, "var") !== null || /^(inherit|revert|revert-layer)$/.test(value) || parts.some(/** Finds a style that draws a line. */ (part) => /^(solid|dashed|dotted|double|groove|ridge|inset|outset)$/.test(part));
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
          if (skipped(rest)) continue;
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

/** Matches a value that is exactly the Create account link's destination: bare, quoted, a braced string, the `SIGN_UP_URL` constant, or a braced template whose only other part is the app origin. */
const CREATE_ACCOUNT = /^(?:\/auth\/start\?screen=sign-up|"\/auth\/start\?screen=sign-up"|'\/auth\/start\?screen=sign-up'|\{\s*SIGN_UP_URL\s*\}|\{\s*`(?:\$\{[^}`]*\})?\/auth\/start\?screen=sign-up`\s*\}|\{\s*(?:"\/auth\/start\?screen=sign-up"|'\/auth\/start\?screen=sign-up')\s*\})$/;

/** Tells whether an anchor's attributes give `href` as exactly the Create account destination, so a `data-href` or text inside another value does not count. */
function isCallToAction(attributes) {
  // Kept as written: `href` must be the whole attribute name, so `xlink:href` and `data-href` never count.
  return attributeList(attributes).some(/** Tells whether one attribute is `href` set to the call to action's destination. */ ([name, value]) => name.toLowerCase() === "href" && CREATE_ACCOUNT.test(value ?? ""));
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

/** Reads a Header.astro nav's markup, attributes included, from `<nav` to `</nav>`, without comments and without its one call to action: the link to the app's Create account screen (`SIGN_UP_URL`), the only nav link that may look like a button. */
export function headerNavMarkup(source) {
  const start = source.indexOf("<nav");
  const end = source.indexOf("</nav>");
  assert.ok(start >= 0 && end > start && !source.includes("<nav", start + 1), "Header.astro needs exactly one nav element");
  // Comments are not rendered, so they are taken out before any link is read.
  const markup = withoutComments(source.slice(start, end + "</nav>".length));
  const calls = anchorElements(markup).filter(/** Tells whether an anchor is the call to action, by its href. */ ({ attributes }) => isCallToAction(attributes));
  assert.equal(calls.length, 1, "Header.astro needs exactly one link to the Create account screen");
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

/** Finds the closing quote of the string that opens at `at`, stepping over each escaped character, or the value's end if none. */
function stringEnd(value, at) {
  let i = at + 1;
  while (i < value.length && value[i] !== value[at]) i += value[i] === "\\" ? 2 : 1;
  return Math.min(i, value.length);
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

/** Takes out the `padding-left` and `border-left` declarations of each `.signIn` rule, the divider the Sign in link draws, which the scanner reads as a box. */
export function dividerless(styles) {
  return styles.replace(/\.signIn\s*\{[^}]*\}/g, /** Takes the divider out of one `.signIn` rule. */ (rule) => rule.replace(/\b(padding-left|border-left)\s*:[^;}]*;?/g, ""));
}
