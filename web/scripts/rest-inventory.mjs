#!/usr/bin/env node
/**
 * Write web/rest-inventory.json: each API operation and the web data files that call it.
 * `--check` writes nothing and exits 1 when the committed file differs from a fresh run.
 */

import { existsSync, readFileSync, readdirSync, writeFileSync } from "node:fs";
import { dirname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import ts from "typescript";

const WEB_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const HTTP_METHODS = ["get", "post", "put", "patch", "delete", "head", "options", "trace"];
const WRITES = ["POST", "PUT", "PATCH", "DELETE"];
const SOURCE_FILE = /\.tsx?$/;
const TEST_SOURCE = /\.test(-support)?\.tsx?$/;
export const MARK_KINDS = ["read", "write", "file-or-stream", "external"];

/** An OpenAPI path with each `{name}` made `{}`, the form a call's template path takes. */
function shape(path) {
  return path.replace(/\{[^}]*\}/g, "{}");
}

/** Whether a success response of `operation` other than 204 describes no JSON body. */
function describesNoBody(operation) {
  return Object.entries(operation.responses ?? {}).some(([status, response]) => {
    if (!status.startsWith("2") || status === "204") return false;
    const content = response.content ?? {};
    const types = Object.keys(content);
    const schema = content["application/json"]?.schema;
    return (
      types.length === 0 ||
      types.some((type) => type !== "application/json") ||
      (schema !== undefined && Object.keys(schema).length === 0)
    );
  });
}

/** The kind the rules give `key` ("METHOD /path"); `read` becomes `page-read` or `api-read` later. */
function classify(key, operation, marks) {
  const [method] = key.split(" ");
  const tag = operation.tags?.[0] ?? "";
  if (Object.hasOwn(marks.routes, key)) return marks.routes[key][0];
  if (Object.hasOwn(marks.tags, tag)) return marks.tags[tag];
  if (!Object.keys(operation.responses ?? {}).some((status) => status.startsWith("2"))) {
    return "unreviewed";
  }
  if (method === "GET" || method === "HEAD") {
    return describesNoBody(operation) ? "file-or-stream" : "read";
  }
  if (method === "POST" && key.endsWith("/preview")) return "read";
  return WRITES.includes(method) ? "write" : "unreviewed";
}

/** The text of a string or template literal, with `${x}` as `{}` and a leading base expression dropped. */
function pathText(node) {
  if (ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node)) return node.text;
  if (!ts.isTemplateExpression(node)) return null;
  const text = node.head.text + node.templateSpans.map((span) => `{}${span.literal.text}`).join("");
  const based = node.head.text === "" && node.templateSpans[0].literal.text.startsWith("/");
  return based ? text.slice(2) : text;
}

/** The `method:` string in an object argument of the call that `node` is an argument of. */
function methodNamed(node) {
  for (let child = node, parent = node.parent; parent; child = parent, parent = parent.parent) {
    if (!ts.isCallExpression(parent) || !parent.arguments.includes(child)) continue;
    for (const argument of parent.arguments.filter(ts.isObjectLiteralExpression)) {
      const property = argument.properties.find(
        (item) =>
          ts.isPropertyAssignment(item) &&
          item.name.text === "method" &&
          ts.isStringLiteralLike(item.initializer),
      );
      if (property) return property.initializer.text.toUpperCase();
    }
    return null;
  }
  return null;
}

/** Each path literal in `text` as {path, glued, text, method}; `glued` marks a `${}` joined to the end. */
function callSites(file, text) {
  const source = ts.createSourceFile(file, text, ts.ScriptTarget.Latest, true);
  const found = [];
  /** Collect the path literals at and under `node`. */
  function visit(node) {
    const raw = pathText(node);
    if (raw?.startsWith("/")) {
      const path = raw.split("?")[0];
      const glued = /[^/]\{\}$/.test(path);
      found.push({
        path: glued ? path.slice(0, -2) : path,
        glued,
        text: node.getText(source),
        method: methodNamed(node),
      });
    }
    ts.forEachChild(node, visit);
  }
  visit(source);
  return found;
}

/** Add each calling file to the rows its calls reach; return the calls the scan cannot settle. */
function attribute(sources, rows) {
  const byShape = Map.groupBy(rows, (row) => shape(row.path));
  const roots = new Set(rows.map((row) => row.path.split("/")[1]));
  const unresolved = [];
  for (const { file, text } of sources) {
    for (const site of callSites(file, text)) {
      const reached = (byShape.get(site.path) ?? []).filter(
        (row) => !site.method || row.method === site.method,
      );
      for (const row of reached) row.files.add(file);
      if (site.glued || (reached.length === 0 && roots.has(site.path.split("/")[1]))) {
        unresolved.push(JSON.stringify({ file, text: site.text }));
      }
    }
  }
  return [...new Set(unresolved)].sort().map((entry) => JSON.parse(entry));
}

/** The inventory of `openapi`, with `marks` applied and `sources` ({file, text}) scanned. */
export function buildInventory({ openapi, marks, sources }) {
  const rows = Object.entries(openapi.paths).flatMap(([path, item]) =>
    HTTP_METHODS.filter((method) => item[method]).map((method) => ({
      method: method.toUpperCase(),
      path,
      tag: item[method].tags?.[0] ?? "",
      summary: item[method].summary ?? "",
      kind: classify(`${method.toUpperCase()} ${path}`, item[method], marks),
      files: new Set(),
    })),
  );
  const unresolved = attribute(sources, rows);
  const keys = new Set(rows.map((row) => `${row.method} ${row.path}`));
  const tags = new Set(rows.map((row) => row.tag));
  rows.sort(
    (a, b) =>
      (a.path < b.path ? -1 : a.path > b.path ? 1 : 0) ||
      HTTP_METHODS.indexOf(a.method.toLowerCase()) - HTTP_METHODS.indexOf(b.method.toLowerCase()),
  );
  return {
    rows: rows.map((row) => ({
      ...row,
      kind: row.kind === "read" ? (row.files.size ? "page-read" : "api-read") : row.kind,
      files: [...row.files].sort(),
    })),
    unresolved,
    unusedMarks: [
      ...Object.keys(marks.routes).filter((key) => !keys.has(key)),
      ...Object.keys(marks.tags)
        .filter((tag) => !tags.has(tag))
        .map((tag) => `tag ${tag}`),
    ],
  };
}

/** A JSON array of `items`, one item per line, or `[]` for none. */
function list(items) {
  if (items.length === 0) return "[]";
  return `[\n${items.map((item) => `    ${JSON.stringify(item)}`).join(",\n")}\n  ]`;
}

/** The inventory as JSON text with one row per line, so a diff names the rows that changed. */
export function renderInventory({ rows, unresolved, unusedMarks }) {
  return `{\n  "rows": ${list(rows)},\n  "unresolved": ${list(unresolved)},\n  "unusedMarks": ${list(unusedMarks)}\n}\n`;
}

/** The text of each non-test source under `web/src/data`, as {file, text} with `file` from the web root. */
function collectSources(webRoot) {
  const found = [];
  /** Add the sources in `directory` and below it, in name order. */
  function walk(directory) {
    const entries = readdirSync(directory, { withFileTypes: true });
    for (const entry of entries.sort((a, b) => (a.name < b.name ? -1 : 1))) {
      const path = join(directory, entry.name);
      if (entry.isDirectory()) {
        if (entry.name !== "__fixtures__") walk(path);
      } else if (SOURCE_FILE.test(entry.name) && !TEST_SOURCE.test(entry.name)) {
        found.push({ file: relative(webRoot, path), text: readFileSync(path, "utf8") });
      }
    }
  }
  walk(join(webRoot, "src", "data"));
  return found;
}

/** Write the inventory, or with `check` compare it to the committed one; return {ok, message}. */
export function run({ repoRoot, webRoot, check }) {
  const openapi = JSON.parse(readFileSync(join(repoRoot, "services/api/openapi.json"), "utf8"));
  const marks = JSON.parse(readFileSync(join(webRoot, "scripts/rest-inventory.marks.json"), "utf8"));
  const text = renderInventory(buildInventory({ openapi, marks, sources: collectSources(webRoot) }));
  const target = join(webRoot, "rest-inventory.json");
  if (!check) {
    writeFileSync(target, text);
    return { ok: true, message: "wrote web/rest-inventory.json" };
  }
  if (existsSync(target) && readFileSync(target, "utf8") === text) {
    return { ok: true, message: "web/rest-inventory.json is up to date" };
  }
  return {
    ok: false,
    message: "web/rest-inventory.json is out of date; run `pnpm rest-inventory` and commit it",
  };
}

/** Run from the command line: write the inventory, or check it with `--check`. */
function main(argv) {
  const unexpected = argv.find((argument) => argument !== "--check");
  if (unexpected) throw new TypeError(`unexpected argument: ${unexpected}`);
  const { ok, message } = run({
    repoRoot: resolve(WEB_ROOT, ".."),
    webRoot: WEB_ROOT,
    check: argv.includes("--check"),
  });
  (ok ? console.log : console.error)(message);
  process.exitCode = ok ? 0 : 1;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main(process.argv.slice(2));
}
