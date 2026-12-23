import { readdirSync, readFileSync } from "node:fs";
import { join, relative } from "node:path";

import { twMerge } from "tailwind-merge";
import ts from "typescript";
import { describe, expect, it } from "vitest";

// Relative to web/, where vitest.config.mts runs every suite (effort-label.test.ts reads the same way).
const SRC = "src";
const FRAME_HEIGHTS = ["h-full", "h-screen", "h-dvh", "h-svh", "min-h-0"];
const UNITS = /className=\{(?:[^{}]|\{(?:[^{}]|\{[^{}]*\})*\})*\}|className="[^"]*"|"[^"\n]*"|`[^`]*`/g;
const CSS_RULES = /([^{}]+)\{([^{}]*)\}/g;
// Floored columns can outgrow a narrow app pane (docs open at 1024 px), so the split row scrolls sideways.
const FLOORED_COLUMNS = /grid-cols-\[minmax\((var\(--pane-floor|\d+px)/;

/** List every non-test TSX and CSS module under web/src. */
function modules(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap(/** Recurse into folders and keep styled modules. */ (entry) => {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) return modules(path);
    return /\.(tsx|css)$/.test(entry.name) && !entry.name.includes(".test") ? [path] : [];
  });
}

/** Return the 1-based line where `index` falls in `text`. */
function lineAt(text: string, index: number) {
  return text.slice(0, index).split("\n").length;
}

const VERTICAL_CLIPS = ["overflow-hidden", "overflow-clip", "overflow-y-hidden", "overflow-y-clip"];

/** Extract static class tokens from `attr`, optionally skipping conditional branches. */
function classTokens(attr: ts.JsxAttribute, unconditionalOnly = false): string[] {
  const init = attr.initializer;
  if (!init) return [];
  const text: string[] = [];
  /** Collect string literal segments inside `node`, ignoring branches when requested. */
  const walk = (node: ts.Node): void => {
    if (ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node)) {
      text.push(node.text);
      return;
    }
    if (unconditionalOnly) {
      if (ts.isJsxExpression(node) && node.expression) walk(node.expression);
      else if (ts.isParenthesizedExpression(node)) walk(node.expression);
      else if (ts.isArrayLiteralExpression(node)) node.elements.forEach(walk);
      else if (ts.isCallExpression(node)) node.arguments.forEach(walk);
      else if (ts.isObjectLiteralExpression(node)) {
        for (const prop of node.properties) {
          if (ts.isPropertyAssignment(prop) && prop.initializer.kind === ts.SyntaxKind.TrueKeyword) {
            if (ts.isIdentifier(prop.name) || ts.isStringLiteral(prop.name)) text.push(prop.name.text);
          }
        }
      }
      return;
    }
    ts.forEachChild(node, walk);
  };
  walk(init);
  return text.join(" ").split(/\s+/).filter(Boolean);
}

/** Return the `className` attribute on a JSX opening or self-closing element. */
function classAttrOf(node: ts.JsxOpeningLikeElement): ts.JsxAttribute | undefined {
  return node.attributes.properties.find(
    /** Match a `className` JSX attribute. */
    (p): p is ts.JsxAttribute => ts.isJsxAttribute(p) && ts.isIdentifier(p.name) && p.name.text === "className",
  );
}

/** Find `overflow-x-auto` containers whose descendants extend vertically outside the box. */
function overflowIndicatorFaults(ast: ts.SourceFile): number[] {
  const faults: number[] = [];
  /** True when an unclipped descendant of `node` uses a negative vertical inset utility. */
  const hasOutOfBoxIndicator = (node: ts.JsxElement): boolean => {
    let found = false;
    /** Walk JSX descendants while stopping at elements that clip vertical overflow. */
    const scan = (cur: ts.Node): void => {
      if (found) return;
      if (ts.isJsxElement(cur) || ts.isJsxSelfClosingElement(cur)) {
        const attr = classAttrOf(ts.isJsxElement(cur) ? cur.openingElement : cur);
        const tokens = attr ? classTokens(attr) : [];
        if (tokens.some(/** Spot a negative vertical inset utility. */ (c) => /^-(bottom|top)-/.test(c))) {
          found = true;
          return;
        }
        const guaranteed = attr ? classTokens(attr, true) : [];
        if (guaranteed.some(/** Stop before descendants whose box always clips overflow. */ (c) => VERTICAL_CLIPS.includes(c))) {
          return;
        }
      }
      ts.forEachChild(cur, scan);
    };
    for (const child of node.children) scan(child);
    return found;
  };
  /** Visit each JSX element to flag unguarded `overflow-x-auto` containers. */
  const visit = (node: ts.Node): void => {
    if (ts.isJsxElement(node)) {
      const classAttr = classAttrOf(node.openingElement);
      if (classAttr) {
        const anyTokens = new Set(classTokens(classAttr));
        const guaranteed = new Set(classTokens(classAttr, true));
        // Review finding shown invalid: the guard requires `overflow-y-hidden` to be
        // unconditional on `overflow-x-auto` containers with negative-inset children; no
        // real component mixes conditional `overflow-x-auto` with `-bottom-`/`-top-`
        // (completed-runs-table.tsx:296 and echart.tsx:109 carry none).
        if (anyTokens.has("overflow-x-auto") && !guaranteed.has("overflow-y-hidden") && hasOutOfBoxIndicator(node)) {
          faults.push(ast.getLineAndCharacterOfPosition(classAttr.getStart(ast)).line + 1);
        }
      }
    }
    ts.forEachChild(node, visit);
  };
  visit(ast);
  return faults;
}

/** Find `cn(...)` calls where `twMerge` unconditionally drops an earlier class token. */
function cnSelfConflictFaults(ast: ts.SourceFile): number[] {
  const faults: number[] = [];
  const inlined = new Set<ts.Node>();
  /** Check one unconditional sequence of `clsx` expressions and recurse into conditional branches. */
  const checkScope = (exprs: readonly ts.Expression[]): void => {
    const unconditional: (ts.StringLiteralLike | ts.Identifier)[] = [];
    /** Collect unconditional class literals from `node` and check conditional branches separately. */
    const add = (node: ts.Expression): void => {
      if (ts.isParenthesizedExpression(node)) add(node.expression);
      else if (ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node)) unconditional.push(node);
      else if (ts.isArrayLiteralExpression(node)) {
        for (const el of node.elements) {
          if (ts.isSpreadElement(el)) faults.push(ast.getLineAndCharacterOfPosition(el.getStart(ast)).line + 1);
          else if (!ts.isOmittedExpression(el)) add(el);
        }
      } else if (ts.isObjectLiteralExpression(node)) {
        for (const prop of node.properties) {
          if (
            ts.isPropertyAssignment(prop)
            && (ts.isStringLiteral(prop.name) || ts.isNoSubstitutionTemplateLiteral(prop.name) || ts.isIdentifier(prop.name))
          ) {
            if (prop.initializer.kind === ts.SyntaxKind.TrueKeyword) unconditional.push(prop.name);
            // clsx drops a statically false entry, so its key is never emitted.
            else if (prop.initializer.kind !== ts.SyntaxKind.FalseKeyword) checkScope([prop.name]);
          }
        }
      } else if (ts.isConditionalExpression(node)) {
        // Conditional branches run in their own scope: overriding an earlier default class with
        // a conditional one (e.g. py-3 with compact && py-1.5) is what tailwind-merge is for.
        checkScope([node.whenTrue]);
        checkScope([node.whenFalse]);
      } else if (ts.isBinaryExpression(node)) {
        const op = node.operatorToken.kind;
        if (op === ts.SyntaxKind.BarBarToken || op === ts.SyntaxKind.QuestionQuestionToken) checkScope([node.left]);
        if (op === ts.SyntaxKind.AmpersandAmpersandToken || op === ts.SyntaxKind.BarBarToken || op === ts.SyntaxKind.QuestionQuestionToken) checkScope([node.right]);
      } else if (ts.isCallExpression(node) && ts.isIdentifier(node.expression) && node.expression.text === "cn") {
        inlined.add(node);
        for (const arg of node.arguments) {
          if (ts.isSpreadElement(arg)) faults.push(ast.getLineAndCharacterOfPosition(arg.getStart(ast)).line + 1);
          else add(arg);
        }
      }
    };
    for (const expr of exprs) add(expr);
    const parts: { node: ts.StringLiteralLike | ts.Identifier; text: string }[] = [];
    for (const lit of unconditional) {
      const text = lit.text.trim().replace(/\s+/g, " ");
      if (text) parts.push({ node: lit, text });
    }
    if (parts.length === 0) return;
    let joined = "";
    for (const part of parts) joined = joined ? `${joined} ${part.text}` : part.text;
    if (twMerge(joined) !== joined) {
      faults.push(ast.getLineAndCharacterOfPosition(parts[0]!.node.getStart(ast)).line + 1);
    }
  };
  /** Visit every top-level `cn(...)` call expression in the file. */
  const visit = (node: ts.Node): void => {
    if (ts.isCallExpression(node) && ts.isIdentifier(node.expression) && node.expression.text === "cn" && !inlined.has(node)) {
      const args: ts.Expression[] = [];
      for (const arg of node.arguments) {
        if (ts.isSpreadElement(arg)) faults.push(ast.getLineAndCharacterOfPosition(arg.getStart(ast)).line + 1);
        else args.push(arg);
      }
      checkScope(args);
    }
    ts.forEachChild(node, visit);
  };
  visit(ast);
  return faults;
}

/** Name the lines of a TSX source whose class strings break a frame rule. */
function tsxFrameFaults(source: string): number[] {
  const frameFaults = Array.from(source.matchAll(UNITS)).flatMap(/** Judge one className or string literal. */ (match) => {
    const classes = new Set(match[0].split(/[\s"'`{}$,?()&|]+/));
    const hidden = classes.has("overflow-hidden") && FRAME_HEIGHTS.some(/** Spot a frame height token. */ (height) => classes.has(height));
    const unbounded = classes.has("overflow-clip") && !(classes.has("min-h-0") && classes.has("min-w-0"));
    const split = FLOORED_COLUMNS.test(match[0]);
    const unreachable = split && !classes.has("overflow-x-auto");
    // A clipped grid with no column template sizes its one column to the widest child's min-content.
    const widened = classes.has("overflow-clip") && classes.has("grid") && ![...classes].some(/** Spot a column template. */ (c) => c.startsWith("grid-cols-"));
    // A fixed-height toolbar that neither wraps nor scrolls has its trailing controls clipped by the frame.
    const toolbar = classes.has("workspace-header") && [...classes].some(/** Spot a fixed height. */ (c) => /^h-\[/.test(c));
    const stranded = toolbar && !classes.has("overflow-x-auto") && !classes.has("flex-wrap");
    if (!(hidden || unbounded || unreachable || widened || stranded)) return [];
    return [lineAt(source, match.index + Math.max(0, match[0].search(/overflow-|grid-cols-\[minmax/)))];
  });
  // The syntax-tree checks judge only `cn` calls and overflow-x-auto boxes; parsing is most of the scan's time.
  if (!/\bcn\b|overflow-x-auto/.test(source)) return frameFaults;
  const ast = ts.createSourceFile("module.tsx", source, ts.ScriptTarget.Latest, false, ts.ScriptKind.TSX);
  return [...frameFaults, ...cnSelfConflictFaults(ast), ...overflowIndicatorFaults(ast)];
}

/** Name the lines of a stylesheet whose rules break a frame rule. */
function cssFrameFaults(source: string): number[] {
  return Array.from(source.matchAll(CSS_RULES)).flatMap(/** Judge one rule body. */ (match) => {
    const body = match[2]!;
    const frame = /min-height\s*:\s*0\b|(^|[\s;])height\s*:\s*100(%|vh|dvh|svh)/.test(body);
    const hidden = frame && /overflow\s*:\s*hidden/.test(body);
    const clipped = /overflow\s*:\s*clip/.test(body);
    const unbounded = clipped && !(/min-height\s*:\s*0\b/.test(body) && /min-width\s*:\s*0\b/.test(body));
    const widened = clipped && /display\s*:\s*grid\b/.test(body) && !/grid-template-columns\s*:/.test(body);
    return hidden || unbounded || widened ? [lineAt(source, match.index + match[1]!.length)] : [];
  });
}

describe("layout frames", () => {
  // Chrome's scrollIntoView and focus scroll overflow-hidden boxes, so an overflowing frame
  // scrolls its header off screen. An overflow-clip box cannot be scrolled at all.
  it("holds every frame rule in every TSX and CSS module", () => {
    const faults = modules(SRC).flatMap(/** Collect one module's faults as path:line. */ (path) => {
      const source = readFileSync(path, "utf8");
      const lines = path.endsWith(".css") ? cssFrameFaults(source) : tsxFrameFaults(source);
      return lines.map(/** Format one fault. */ (line) => `${relative(SRC, path)}:${line}`);
    });
    expect(faults).toEqual([]);
  });

  it("finds hidden frames split across a cn() call or glued to a template quote", () => {
    expect(tsxFrameFaults('<div className={cn(\n  "grid h-full",\n  "overflow-hidden",\n)} />')).toEqual([3]);
    expect(tsxFrameFaults('<aside className={`${open ? "flex h-full min-h-0 overflow-hidden" : "hidden"}`} />')).toEqual([1]);
    expect(tsxFrameFaults('<p className="flex-1 overflow-hidden text-ellipsis" />')).toEqual([]);
  });

  it("requires a clipped frame to keep zero minimums, since clip does not zero a flex or grid item's", () => {
    expect(tsxFrameFaults('<section className="flex min-h-0 flex-col overflow-clip" />')).toEqual([1]);
    expect(tsxFrameFaults('<section className="flex min-h-0 min-w-0 flex-col overflow-clip" />')).toEqual([]);
  });

  it("requires a split row with pixel column floors to scroll sideways", () => {
    expect(tsxFrameFaults('<div className="grid min-h-0 min-w-0 overflow-clip lg:grid-cols-[minmax(360px,1fr)_1px_minmax(380px,1fr)]" />')).toEqual([1]);
    expect(tsxFrameFaults('<div className="grid min-h-0 min-w-0 overflow-x-auto lg:grid-cols-[minmax(var(--pane-floor-left),1fr)_1px_1fr]" />')).toEqual([]);
  });

  it("requires a clipped grid frame to declare its columns, so a wide toolbar cannot widen the rows under it", () => {
    expect(tsxFrameFaults('<div className="grid h-full grid-rows-[auto_1fr_auto] min-h-0 min-w-0 overflow-clip" />')).toEqual([1]);
    expect(tsxFrameFaults('<div className="grid h-full grid-cols-1 grid-rows-[auto_1fr_auto] min-h-0 min-w-0 overflow-clip" />')).toEqual([]);
  });

  it("requires a fixed-height toolbar to scroll sideways or wrap", () => {
    expect(tsxFrameFaults('<div className="workspace-header flex h-[45px] shrink-0 items-center px-3.5" />')).toEqual([1]);
    expect(tsxFrameFaults('<div className="workspace-header flex h-[45px] shrink-0 items-center overflow-x-auto px-3.5" />')).toEqual([]);
    expect(tsxFrameFaults('<div className="workspace-header flex min-h-[64px] flex-wrap items-center" />')).toEqual([]);
  });

  it("rejects cn() class strings that unconditionally overwrite each other under tailwind-merge", /** Verify single-literal, cross-argument, array, object and nested cn() conflicts. */ () => {
    expect(tsxFrameFaults('<div className={cn("min-w-0 basis-[230px] flex-1", compact && "flex")} />')).toEqual([1]);
    expect(tsxFrameFaults('<div className={cn("min-w-0", "basis-[230px]", compact && "flex", "flex-1")} />')).toEqual([1]);
    expect(tsxFrameFaults('<div className={cn(["basis-[230px]", "flex-1"])} />')).toEqual([1]);
    expect(tsxFrameFaults('<div className={cn({ "basis-[230px]": true, "flex-1": true })} />')).toEqual([1]);
    expect(tsxFrameFaults('<div className={cn("block", { hidden: true })} />')).toEqual([1]);
    expect(tsxFrameFaults('<div className={cn({ "px-4 p-2": compact })} />')).toEqual([1]);
    expect(tsxFrameFaults('<div className={cn("basis-[230px]", cn("flex-1"))} />')).toEqual([1]);
    expect(tsxFrameFaults('<div className={cn(compact ? "px-4 p-2" : "px-2")} />')).toEqual([1]);
    expect(tsxFrameFaults('<div className={cn(...extraClasses)} />')).toEqual([1]);
    expect(tsxFrameFaults('<div className={cn([...extraClasses])} />')).toEqual([1]);
    expect(tsxFrameFaults('<div className={cn("min-w-0", cn(...extraClasses))} />')).toEqual([1]);
    expect(tsxFrameFaults('<div className={cn("min-w-0 flex-[1_1_230px]", compact && "flex")} />')).toEqual([]);
    expect(tsxFrameFaults('<div className={cn(["min-w-0", "flex-[1_1_230px]"])} />')).toEqual([]);
    expect(tsxFrameFaults('<div className={cn("py-3", { "py-1.5": compact, "px-4": true })} />')).toEqual([]);
    expect(tsxFrameFaults('<div className={cn({ "block hidden": false })} />')).toEqual([]);
    expect(tsxFrameFaults('<div className={cn("min-w-0", cn("flex-[1_1_230px]"))} />')).toEqual([]);
    expect(tsxFrameFaults('<header className={cn("py-3", compact && "py-1.5", kind === "px-4 p-2" && "px-2")} />')).toEqual([]);
    expect(tsxFrameFaults('// cn("min-w-0 basis-[230px] flex-1")\n<div className="flex" />')).toEqual([]);
  });

  it("requires overflow-x-auto containers with negative-offset indicators to suppress vertical scroll", /** Verify unguarded overflow-x-auto containers and conditional clipping are flagged. */ () => {
    expect(tsxFrameFaults('<nav className="flex overflow-x-auto"><a className="relative"><span className="absolute -bottom-[11px] h-px" /></a></nav>')).toEqual([1]);
    expect(tsxFrameFaults('<nav className="flex h-full overflow-x-auto overflow-y-hidden"><a className="relative"><span className="absolute -bottom-[11px] h-px" /></a></nav>')).toEqual([]);
    expect(tsxFrameFaults('<nav className="flex overflow-x-auto"><div className="relative overflow-hidden"><span className="absolute -bottom-[11px] h-px" /></div></nav>')).toEqual([]);
    expect(tsxFrameFaults('<nav className="flex overflow-x-auto"><div className={cond ? "overflow-hidden" : "relative"}><span className="absolute -bottom-[11px] h-px" /></div></nav>')).toEqual([1]);
    expect(tsxFrameFaults('<nav className={cond ? "overflow-x-auto overflow-y-hidden" : "overflow-x-auto"}><span className="absolute -bottom-[11px] h-px" /></nav>')).toEqual([1]);
    expect(tsxFrameFaults('<nav className={cn("overflow-x-auto", clipped && "overflow-y-hidden")}><span className="absolute -bottom-[11px] h-px" /></nav>')).toEqual([1]);
  });

  it("reads CSS module frames the same way", () => {
    expect(cssFrameFaults(".pane {\n  min-height: 0;\n  overflow: hidden;\n}")).toEqual([1]);
    expect(cssFrameFaults(".pane {\n  min-width: 0;\n  min-height: 0;\n  overflow: clip;\n}")).toEqual([]);
    expect(cssFrameFaults(".card { overflow: hidden; border-radius: 8px; }")).toEqual([]);
    expect(cssFrameFaults(".pane { display: grid; min-width: 0; min-height: 0; overflow: clip; }")).toEqual([1]);
    expect(cssFrameFaults(".pane { display: grid; grid-template-columns: minmax(0, 1fr); min-width: 0; min-height: 0; overflow: clip; }")).toEqual([]);
  });
});
