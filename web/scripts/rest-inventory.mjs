#!/usr/bin/env node
/**
 * Write web/rest-inventory.json: each API operation and the web data files that call it.
 * `--check` writes nothing and exits 1 when the committed file differs from a fresh run.
 */

import { existsSync, readFileSync, readdirSync, realpathSync, writeFileSync } from "node:fs";
import { dirname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import ts from "typescript";

const WEB_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const HTTP_METHODS = ["get", "post", "put", "patch", "delete", "head", "options", "trace"];
const WRITES = ["POST", "PUT", "PATCH", "DELETE"];
const SOURCE_FILE = /\.tsx?$/;
const TEST_SOURCE = /(^|\.)(test|test-support|fixture)\.tsx?$/;
const SKIPPED_FOLDERS = ["__fixtures__", "test-support"];
export const MARK_KINDS = ["read", "write", "file-or-stream", "external"];

/** An OpenAPI path with each `{name}` made `{}`, the form a call's template path takes. */
function shape(path) {
  return path.replace(/\{[^}]*\}/g, "{}");
}

/** Whether `response` carries a JSON body with a schema that says something. */
function hasJsonBody(response) {
  const json = response.content?.["application/json"];
  return json !== undefined && !(json.schema !== undefined && Object.keys(json.schema).length === 0);
}

/** Whether `operation` has a success response other than 204 and none of them carries a JSON body. */
function describesNoBody(operation) {
  // Review finding shown invalid: an empty JSON schema stays a file or stream. Each current GET or HEAD
  // with one is an archive, a file or an event stream, never a JSON read.
  const successes = Object.entries(operation.responses ?? {}).filter(
    ([status]) => status.startsWith("2") && status !== "204",
  );
  return successes.length > 0 && !successes.some(([, response]) => hasJsonBody(response));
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

/** Whether the template `node` opens with a base URL such as `${API_BASE_URL}` and then a path. */
function startsWithBase(node) {
  const [first] = node.templateSpans;
  const named = ts.isIdentifier(first.expression) && first.expression.text.endsWith("BASE_URL");
  return node.head.text === "" && named && first.literal.text.startsWith("/");
}

/** The string literals the type of `expression` allows, or `{}` for a value that can be any other string. */
function literalsOf(checker, expression) {
  const type = checker.getTypeAtLocation(expression);
  const members = type.isUnion() ? type.types : [type];
  return members.every((member) => member.isStringLiteral()) ? members.map((member) => member.value) : ["{}"];
}

/** The paths a string or template literal can read as: each `${x}` becomes `literalsOf` its type, a leading base URL drops. */
function pathTexts(checker, node) {
  if (ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node)) return [node.text];
  if (!ts.isTemplateExpression(node)) return [];
  const base = startsWithBase(node);
  return node.templateSpans.reduce((texts, span, index) => {
    const parts = base && index === 0 ? [""] : literalsOf(checker, span.expression);
    return texts.flatMap((text) => parts.map((part) => `${text}${part}${span.literal.text}`));
  }, [node.head.text]);
}

/** A program over `sources` ({file, text}) that follows no imports, so a type reads only what its file declares. */
function programOf(sources) {
  const files = new Map(
    sources.map(({ file, text }) => [
      `/${file}`,
      ts.createSourceFile(`/${file}`, text, ts.ScriptTarget.Latest, true),
    ]),
  );
  const host = {
    ...ts.createCompilerHost({}),
    getSourceFile: (name) => files.get(name),
    fileExists: (name) => files.has(name),
    getCurrentDirectory: () => "/",
  };
  const options = { noResolve: true, noLib: true, types: [], target: ts.ScriptTarget.Latest };
  return ts.createProgram({ rootNames: [...files.keys()], options, host });
}

/** The `method:` string in an object argument of the call `node` is an argument of; null if a function comes first. */
function methodNamed(node) {
  for (let child = node, parent = node.parent; parent; child = parent, parent = parent.parent) {
    if (ts.isFunctionLike(parent)) return null;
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

/** Each path literal in `source` as {path, glued, text, method}; `glued` marks a `${}` joined to the end. */
function callSites(checker, source) {
  const found = [];
  /** Collect the path literals at and under `node`, one site for each text a `${x}` can read as. */
  function visit(node) {
    for (const raw of pathTexts(checker, node).filter((text) => text.startsWith("/"))) {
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

/**
 * Add each calling file to the rows its calls reach, a glued call reaching every row below its path.
 * Return the calls the scan leaves unsettled.
 */
function attribute(sources, rows) {
  const shaped = rows.map((row) => ({ row, at: shape(row.path) }));
  const roots = new Set(rows.map((row) => row.path.split("/")[1]));
  const unresolved = [];
  const program = programOf(sources);
  const checker = program.getTypeChecker();
  // Review finding shown invalid: a literal need not be an argument of a call. The route literals that
  // are not one build URLs a page loads (images, streams, downloads); none is a UI link.
  for (const { file } of sources) {
    for (const site of callSites(checker, program.getSourceFile(`/${file}`))) {
      const reached = shaped
        .filter(({ at }) => at === site.path || (site.glued && at.startsWith(`${site.path}/`)))
        .map(({ row }) => row)
        .filter((row) => !site.method || row.method === site.method);
      for (const row of reached) row.files.add(file);
      if (site.glued || (reached.length === 0 && roots.has(site.path.split("/")[1]))) {
        unresolved.push(JSON.stringify({ file, text: site.text }));
      }
    }
  }
  return [...new Set(unresolved)].sort().map((entry) => JSON.parse(entry));
}

/** Throw when a mark's kind is not one of MARK_KINDS, so a typo cannot reach the written file. */
function checkMarks(marks) {
  const kinds = [...Object.values(marks.tags), ...Object.values(marks.routes).map(([kind]) => kind)];
  const unknown = kinds.find((kind) => !MARK_KINDS.includes(kind));
  if (unknown !== undefined) throw new TypeError(`unknown mark kind: ${unknown}`);
}

/** The inventory of `openapi`, with `marks` applied and `sources` ({file, text}) scanned, file names read with `/`. */
export function buildInventory({ openapi, marks, sources: named }) {
  const sources = named.map(({ file, text }) => ({ file: file.replaceAll("\\", "/"), text }));
  checkMarks(marks);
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
function renderInventory({ rows, unresolved, unusedMarks }) {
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
        if (!SKIPPED_FOLDERS.includes(entry.name)) walk(path);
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

// Real paths on both sides: a symlinked path (macOS `/var`, a linked checkout) would skip `main` and exit 0.
// Review finding shown invalid: `argv[1]` is the script node ran or a runner's own file, both real, and
// `node -e` leaves it undefined, which the first operand covers.
if (process.argv[1] && realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url))) {
  main(process.argv.slice(2));
}
