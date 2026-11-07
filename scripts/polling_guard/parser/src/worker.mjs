/** Parse a bounded batch of JavaScript and Astro source into lexical facts. */
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const MAX_INPUT_BYTES = 16 * 1024 * 1024;
const MAX_DOCUMENTS = 4096;
const MODES = new Set(["js", "jsx", "ts", "tsx", "astro"]);
const SCRIPT_TYPES = new Set([
  "", "module", "application/ecmascript", "application/javascript",
  "application/x-ecmascript", "application/x-javascript", "text/ecmascript",
  "text/javascript", "text/jscript", "text/livescript", "text/x-ecmascript",
  "text/x-javascript", ...Array.from({ length: 6 }, (_, n) => `text/javascript1.${n}`),
]);
const DATA_TYPES = new Set(["application/json", "application/ld+json", "importmap", "speculationrules"]);

/** Return a direct identifier name and range, if a binding is simple. */
function identifier(node) {
  return node?.type === "Identifier" ? { name: node.name, range: node.range } : null;
}

/** Return a static property name without inventing one for computed keys. */
function propertyName(node) {
  if (!node || node.computed || node.key?.type === "PrivateIdentifier") return null;
  const key = node.key;
  if (key?.type === "Identifier") return key.name;
  if (key?.type === "Literal" && typeof key.value === "string") return key.value;
  return null;
}

/** Describe a function only when it has a stable lexical or property owner. */
function ownerFor(node, parent, base) {
  let symbol = null;
  let binding = null;
  const names = [];
  if (node.type === "FunctionDeclaration" && node.id) {
    symbol = node.id.name;
    binding = node.id.range;
    names.push(symbol);
  } else if (parent?.type === "VariableDeclarator" && parent.init === node) {
    const id = identifier(parent.id);
    if (id) { symbol = id.name; binding = id.range; names.push(symbol); }
    if (node.id?.name && node.id.name !== symbol) names.push(node.id.name);
  } else if (["Property", "PropertyDefinition", "MethodDefinition"].includes(parent?.type)) {
    symbol = propertyName(parent);
    if (symbol) names.push(symbol);
  } else if (node.id?.name) {
    symbol = node.id.name;
    binding = node.id.range;
    names.push(symbol);
  }
  const selfBinding = node.type === "FunctionExpression" && node.id?.range
    ? node.id.range.map((offset) => base + offset) : null;
  if (selfBinding && !names.includes(node.id.name)) names.push(node.id.name);
  if (!symbol || !node.body?.range) return null;
  return {
    symbol, names,
    start: base + node.body.range[0], end: base + node.body.range[1],
    binding: binding ? binding.map((offset) => base + offset) : null, selfBinding,
  };
}

/** Parse one JavaScript fragment and return spans, owners and lexical bindings. */
function parseFragment(parser, source, file, base, configNames, context, sourceType = "module") {
  const jsx = /\.(jsx|tsx)$/i.test(file);
  const parsed = parser.parseForESLint(source, {
    filePath: file, range: true, loc: true, tokens: true, comment: true,
    sourceType, ecmaVersion: "latest",
    ecmaFeatures: { jsx },
  });
  const spans = [];
  const owners = [];
  const references = [];
  /** Add a parser-owned span translated into document offsets. */
  const add = (kind, range) => spans.push({ kind, start: base + range[0], end: base + range[1] });
  for (const comment of parsed.ast.comments) add("comment", comment.range);

  /** Visit parser-owned child nodes, never following parent links. */
  function walk(node, parent) {
    if (!node || typeof node.type !== "string") return;
    if (!jsx && node.type.startsWith("JSX")) throw new Error(`JSX is not supported in ${file}`);
    if (node.type === "JSXText") add("jsx", node.range);
    if (node.type === "TemplateElement") add("template", node.range);
    if (node.type === "Literal" && (typeof node.value === "string" || node.regex)) {
      const preserveKey = typeof node.value === "string" && parent?.type === "Property" &&
        parent.key === node && !parent.computed && configNames.has(node.value);
      if (preserveKey) {
        add("quote", [node.range[0], node.range[0] + 1]);
        add("quote", [node.range[1] - 1, node.range[1]]);
      } else add(node.regex ? "regex" : "string", node.range);
    }
    if (["TSInterfaceDeclaration", "TSTypeAliasDeclaration", "TSTypeAnnotation"].includes(node.type)) add("type", node.range);
    if (["TSAsExpression", "TSSatisfiesExpression", "TSTypeAssertion"].includes(node.type) && node.typeAnnotation?.range) {
      add("type", node.typeAnnotation.range);
    }
    for (const key of ["typeArguments", "typeParameters"]) {
      if (node[key]?.range) add("type", node[key].range);
    }
    if (["FunctionDeclaration", "FunctionExpression", "ArrowFunctionExpression"].includes(node.type)) {
      const owner = ownerFor(node, parent, base);
      if (owner) owners.push({ ...owner, context });
    }
    if (node.type === "ClassDeclaration" && node.id && node.body?.range) {
      owners.push({ symbol: node.id.name, names: [], start: base + node.body.range[0],
        end: base + node.body.range[1], binding: node.id.range.map((x) => base + x), context });
    }
    if (node.type === "VariableDeclarator" && node.init?.type === "ObjectExpression") {
      const id = identifier(node.id);
      if (id) owners.push({ symbol: id.name, names: [], start: base + node.init.range[0],
        end: base + node.init.range[1], binding: id.range.map((x) => base + x), context });
    }
    for (const key of parsed.visitorKeys[node.type] || []) {
      const child = node[key];
      if (Array.isArray(child)) child.forEach((item) => walk(item, node));
      else walk(child, node);
    }
  }
  walk(parsed.ast, null);
  const scopes = [];
  for (const scope of parsed.scopeManager.scopes) {
    if (!scope.block?.range) continue;
    let depth = 0;
    for (let upper = scope.upper; upper; upper = upper.upper) depth++;
    const bindings = scope.variables.filter((variable) => variable.defs.length).map((variable) => ({
      name: variable.name,
      isValue: variable.isValueVariable,
      definitions: variable.defs.map((definition) => ({ type: definition.type,
        range: definition.name?.range?.map((offset) => base + offset) ?? null })),
    }));
    if (bindings.length) scopes.push({ start: base + scope.block.range[0],
      end: base + scope.block.range[1], depth, bindings, context });
    for (const ref of scope.references) {
      if (!ref.identifier?.range) continue;
      references.push({ name: ref.identifier.name,
        start: base + ref.identifier.range[0], end: base + ref.identifier.range[1],
        definitions: ref.resolved?.defs.map((definition) => ({ type: definition.type,
          range: definition.name?.range?.map((offset) => base + offset) ?? null })) ?? null,
        context });
    }
  }
  return { spans, owners, scopes, references };
}

/** Collect Astro script and server-expression ranges without guessing dynamic types. */
function astroFragments(ast, source) {
  const fragments = [];
  const manual = [];
  const front = ast.frontmatter?.program;
  if (front && front.end > front.start) fragments.push({ start: front.start, end: front.end, context: "server" });

  /** Mark scripts inside server expressions without guessing their client execution. */
  function embeddedScripts(node) {
    if (!node || typeof node !== "object") return;
    if (Array.isArray(node)) { node.forEach(embeddedScripts); return; }
    if (node.type === "JSXElement" && node.openingElement?.name?.name === "script") {
      manual.push({ start: node.openingElement.start, end: node.end, reason: "script nested in server expression" });
      return;
    }
    for (const [key, value] of Object.entries(node)) {
      if (!["loc", "range", "parent"].includes(key)) embeddedScripts(value);
    }
  }

  /** Record an embedded server expression once, avoiding nested duplicate spans. */
  function expression(node) {
    const part = node.expression;
    if (part && part.type !== "JSXEmptyExpression" && typeof part.start === "number" && part.end > part.start) {
      fragments.push({ start: part.start, end: part.end, context: "server-expression" });
      embeddedScripts(part);
    }
  }

  /** Walk the Astro tree; script tags have separate MIME and body rules. */
  function visit(node) {
    if (!node || typeof node !== "object") return;
    if (Array.isArray(node)) { node.forEach(visit); return; }
    if (node.type === "JSXExpressionContainer") { expression(node); return; }
    if (node.type === "JSXSpreadAttribute") { expression({ expression: node.argument }); return; }
    const opening = node.type === "JSXElement" ? node.openingElement : null;
    if (opening?.name?.name === "script") {
      for (const attr of opening.attributes || []) visit(attr);
      const attrs = opening.attributes || [];
      const types = attrs.filter((attr) => attr.type === "JSXAttribute" && attr.name?.name === "type");
      if (attrs.some((attr) => attr.type !== "JSXAttribute") || types.length > 1) {
        manual.push({ start: opening.start, end: node.end, reason: "dynamic script attributes" });
        return;
      }
      let mime = "";
      if (types.length) {
        const value = types[0].value;
        if (value?.type !== "Literal" || typeof value.value !== "string") {
          manual.push({ start: opening.start, end: node.end, reason: "dynamic script type" });
          return;
        }
        mime = value.value.trim().toLowerCase();
      }
      if (DATA_TYPES.has(mime)) return;
      if (!SCRIPT_TYPES.has(mime)) {
        manual.push({ start: opening.start, end: node.end, reason: `unknown script type: ${mime}` });
        return;
      }
      if (!node.closingElement || !node.children?.some((child) => child.type === "AstroScript")) {
        manual.push({ start: opening.start, end: node.end, reason: "missing executable script body" });
        return;
      }
      fragments.push({ start: opening.end, end: node.closingElement.start, context: "client" });
      return;
    }
    for (const [key, value] of Object.entries(node)) {
      if (key !== "frontmatter" && key !== "comments") visit(value);
    }
  }
  for (const child of ast.body || []) visit(child);
  return { fragments, manual };
}

/** Parse one document, retaining per-file errors and unsupported cases. */
function parseDocument(parser, astro, document, configNames) {
  const { path, source, mode } = document;
  if (typeof path !== "string" || typeof source !== "string" || !MODES.has(mode)) {
    throw new Error("Each document needs a path, source and explicit supported mode");
  }
  if (mode !== "astro") {
    const commonjs = /\.(?:cjs|cts)$/i.test(path);
    const file = commonjs ? `input.${path.split(".").at(-1)}` : `input.${mode}`;
    return { path, mode, ...parseFragment(parser, source, file, 0, configNames, "script", commonjs ? "script" : "module"),
      fragments: [{ start: 0, end: source.length, context: "script" }], manual: [] };
  }
  const parsed = astro.parse(source);
  if (parsed.diagnostics.some((diagnostic) => diagnostic.severity === "error")) {
    return { path, mode, error: { message: "Astro parse failed", diagnostics: parsed.diagnostics } };
  }
  const { fragments, manual } = astroFragments(parsed.ast, source);
  const aggregate = { path, mode, spans: [], owners: [], scopes: [], references: [], fragments, manual };
  for (const fragment of fragments) {
    const body = source.slice(fragment.start, fragment.end);
    // Parenthesize an isolated template expression without changing source offsets.
    const prefix = fragment.context === "server-expression" ? "(" : "";
    const suffix = prefix ? ")" : "";
    try {
      const file = fragment.context === "server-expression" ? "fragment.tsx" : "fragment.ts";
      const part = parseFragment(parser, prefix + body + suffix, file, fragment.start - prefix.length, configNames, fragment.context);
      part.scopes = part.scopes.map((scope) => ({ ...scope,
        start: Math.max(fragment.start, scope.start), end: Math.min(fragment.end, scope.end) }));
      for (const key of ["spans", "owners", "scopes", "references"]) aggregate[key].push(...part[key]);
    } catch (error) {
      return { path, mode, error: { message: `Astro fragment parse failed: ${error.message}` } };
    }
  }
  return aggregate;
}

/** Import a parser dependency only when it resolves inside this package's node_modules. */
async function ownDependency(spec) {
  const packageDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
  let resolved = null;
  let owned = null;
  try { resolved = fs.realpathSync(fileURLToPath(import.meta.resolve(spec))); } catch {}
  try { owned = fs.realpathSync(path.join(packageDir, "node_modules")) + path.sep; } catch {}
  if (!resolved || !owned || !resolved.startsWith(owned)) {
    throw new Error(`Missing ${spec} in the parser package; run scripts/polling_guard/parser/setup.sh`);
  }
  return import(import.meta.resolve(spec));
}

/** Read one finite request and return one result or a visible failure. */
async function main() {
  const raw = fs.readFileSync(0);
  if (raw.byteLength > MAX_INPUT_BYTES) throw new Error("Parser request exceeds 16 MiB");
  const request = JSON.parse(raw.toString("utf8"));
  if (request.version !== 1 || !Array.isArray(request.documents) || request.documents.length > MAX_DOCUMENTS) {
    throw new Error("Invalid parser batch protocol");
  }
  if (process.versions.node !== request.nodeVersion) {
    throw new Error(`Polling parser requires Node ${request.nodeVersion}; found ${process.versions.node}`);
  }
  if (process.env.NAPI_RS_ENFORCE_VERSION_CHECK && process.env.NAPI_RS_ENFORCE_VERSION_CHECK !== "0") {
    throw new Error("Astro compiler 0.5.1 has an incompatible strict native version check");
  }
  const parser = await ownDependency("@typescript-eslint/parser");
  const astro = await ownDependency("@astrojs/compiler-rs");
  const configNames = new Set(request.configNames);
  const documents = request.documents.map((document) => {
    try { return parseDocument(parser, astro, document, configNames); }
    catch (error) { return { path: document.path, mode: document.mode,
      error: { message: error.message, line: error.lineNumber, column: error.column } }; }
  });
  process.stdout.write(JSON.stringify({ version: 1, documents }));
}

main().catch((error) => { console.error(`polling parser: ${error.message}`); process.exitCode = 1; });
