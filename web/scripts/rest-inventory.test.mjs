import { spawnSync } from "node:child_process";
import {
  copyFileSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { pathToFileURL } from "node:url";

import { afterEach, describe, expect, it } from "vitest";

import { MARK_KINDS, buildInventory, run } from "./rest-inventory.mjs";

const ROOTS = [];
const NO_BODY = { description: "Successful Response" };
const JSON_BODY = { ...NO_BODY, content: { "application/json": { schema: { type: "object" } } } };

afterEach(() => {
  for (const root of ROOTS.splice(0)) rmSync(root, { recursive: true, force: true });
});

/** One OpenAPI operation; `responses` defaults to a typed JSON 200. */
function operation(summary, { tag = "things", responses = { 200: JSON_BODY } } = {}) {
  return { summary, tags: [tag], responses };
}

/** A fixture document with one operation of each kind the rules tell apart. */
function fixtureDocument() {
  return {
    paths: {
      "/things": { get: operation("List"), post: operation("Create", { responses: { 201: JSON_BODY } }) },
      "/things/{thing_id}": { get: operation("Read one") },
      "/things/{thing_id}/download": { get: operation("Download", { responses: { 200: NO_BODY } }) },
      "/things/preview": { post: operation("Preview") },
      "/things/lookup": { post: operation("Lookup") },
      "/other": { get: operation("Other") },
      "/blog/posts": { get: operation("Posts", { tag: "blog" }) },
    },
  };
}

const FIXTURE_MARKS = {
  tags: { blog: "external" },
  routes: { "POST /things/lookup": ["read", "looks rows up by id list"] },
};

const FIXTURE_SOURCE = {
  file: "src/data/things-client.ts",
  text: [
    "export const one = (id) => fetchJson(`/things/${id}`);",
    'export const look = () => fetchJson("/things/lookup", { method: "POST" });',
    'export const all = () => fetchJson("/things");',
    "export const glued = (query) => fetchJson(`/orphan${query}`);",
    "export const files = (route) => fetchJson(`/things/${route}/files`);",
    "export const download = (id) => fetch(`${API_BASE_URL}/things/${id}/download`);",
    "export const nested = (id) => fetchJson(`${taskPath(id)}/other`);",
    'export const href = "/login";',
  ].join("\n"),
};

/** The rows of `inventory` as a `METHOD path` to row map. */
function byKey(inventory) {
  return Object.fromEntries(inventory.rows.map((row) => [`${row.method} ${row.path}`, row]));
}

/** A temp repo tree holding `document`, `marks`, one data file and any `extra` files, as `run` reads it. */
function tree(document, marks = FIXTURE_MARKS, extra = {}) {
  // Review finding shown invalid: `tmpdir()` reads `TMPDIR`, which the gate points at its own cache folder
  // (`use_gate_temp_dir` in scripts/run_touched_tests.py); web/scripts/extract-trials.test.mjs does the same.
  const root = mkdtempSync(join(tmpdir(), "ge-rest-inventory-"));
  ROOTS.push(root);
  const files = {
    "services/api/openapi.json": JSON.stringify(document),
    "web/scripts/rest-inventory.marks.json": JSON.stringify(marks),
    [`web/${FIXTURE_SOURCE.file}`]: FIXTURE_SOURCE.text,
    ...extra,
  };
  for (const [name, text] of Object.entries(files)) {
    mkdirSync(dirname(join(root, name)), { recursive: true });
    writeFileSync(join(root, name), text);
  }
  return { repoRoot: root, webRoot: join(root, "web"), document: join(root, "services/api/openapi.json") };
}

/** Run a copy of the script under `webRoot` through a symlink to it, whatever `TMPDIR` holds, and return the result. */
function cli(webRoot, ...args) {
  // Review finding shown invalid: `process.cwd()` is the web root under vitest, as in the committed-inventory
  // tests below; no hung child has been seen (Code rule 12).
  const script = join(webRoot, "scripts", "rest-inventory.mjs");
  copyFileSync(join(process.cwd(), "scripts", "rest-inventory.mjs"), script);
  if (!existsSync(join(webRoot, "node_modules"))) {
    symlinkSync(join(process.cwd(), "node_modules"), join(webRoot, "node_modules"), "dir");
  }
  const linked = join(dirname(webRoot), "web-link");
  if (!existsSync(linked)) symlinkSync(webRoot, linked, "dir");
  return spawnSync(process.execPath, [join(linked, "scripts", "rest-inventory.mjs"), ...args], {
    cwd: webRoot,
    encoding: "utf8",
  });
}

describe("buildInventory", () => {
  it("gives each fixture operation the kind its rule names", () => {
    const rows = byKey(buildInventory({ openapi: fixtureDocument(), marks: FIXTURE_MARKS, sources: [FIXTURE_SOURCE] }));

    expect(Object.fromEntries(Object.entries(rows).map(([key, row]) => [key, row.kind]))).toEqual({
      "GET /things": "page-read",
      "POST /things": "write",
      "GET /things/{thing_id}": "page-read",
      "GET /things/{thing_id}/download": "file-or-stream",
      "POST /things/preview": "api-read",
      "POST /things/lookup": "page-read",
      "GET /other": "api-read",
      "GET /blog/posts": "external",
    });
  });

  it("resolves a template path to the operation and lists the paths it cannot read", () => {
    const inventory = buildInventory({ openapi: fixtureDocument(), marks: FIXTURE_MARKS, sources: [FIXTURE_SOURCE] });
    const rows = byKey(inventory);

    expect(rows["GET /things/{thing_id}"].files).toEqual(["src/data/things-client.ts"]);
    expect(rows["GET /things/{thing_id}/download"].files).toEqual(["src/data/things-client.ts"]);
    expect(rows["GET /other"].files).toEqual([]);
    expect(inventory.unresolved).toEqual([
      { file: "src/data/things-client.ts", text: "`/orphan${query}`" },
      { file: "src/data/things-client.ts", text: "`/things/${route}/files`" },
    ]);
  });

  it("reaches every route under a path that ends in a glued expression", () => {
    const document = {
      paths: { "/x/{id}": { get: operation("One") }, "/x/{id}/sub": { get: operation("Sub") }, "/y": { get: operation("Y") } },
    };
    const sources = [{ file: "src/data/x.ts", text: "load(`/x${tail}`);" }];

    const inventory = buildInventory({ openapi: document, marks: { tags: {}, routes: {} }, sources });

    expect(Object.fromEntries(inventory.rows.map((row) => [row.path, row.kind]))).toEqual({
      "/x/{id}": "page-read",
      "/x/{id}/sub": "page-read",
      "/y": "api-read",
    });
    expect(inventory.unresolved).toEqual([{ file: "src/data/x.ts", text: "`/x${tail}`" }]);
  });

  it("reads a ${} as each string literal its type allows and leaves any other string as {}", () => {
    const post = (path) => [path, { post: operation(path, { responses: { 200: JSON_BODY } }) }];
    const document = {
      paths: Object.fromEntries(
        ["publish", "unpublish", "cancel", "pause", "resume", "other"].map((action) => post(`/x/{id}/${action}`)),
      ),
    };
    const sources = [
      {
        file: "src/data/flip.ts",
        text: 'export const flip = (id: string, on: boolean) => send(`/x/${id}/${on ? "publish" : "unpublish"}`, { method: "POST" });',
      },
      {
        file: "src/data/control.ts",
        text: 'export const control = (id: string, action: "cancel" | "pause") => send(`${API_BASE_URL}/x/${id}/${action}`, { method: "POST" });',
      },
      { file: "src/data/loose.ts", text: "export const loose = (id: string, tail: string) => send(`/x/${id}/${tail}`);" },
    ];

    const inventory = buildInventory({ openapi: document, marks: { tags: {}, routes: {} }, sources });

    expect(Object.fromEntries(inventory.rows.map((row) => [row.path, row.files]))).toEqual({
      "/x/{id}/cancel": ["src/data/control.ts"],
      "/x/{id}/other": [],
      "/x/{id}/pause": ["src/data/control.ts"],
      "/x/{id}/publish": ["src/data/flip.ts"],
      "/x/{id}/resume": [],
      "/x/{id}/unpublish": ["src/data/flip.ts"],
    });
    expect(inventory.unresolved).toEqual([{ file: "src/data/loose.ts", text: "`/x/${id}/${tail}`" }]);
  });

  it("lists a file named with backslashes under its slash name", () => {
    const document = { paths: { "/x/{id}/publish": { post: operation("Publish") } } };
    const text = 'export const publish = (id: string) => send(`/x/${id}/publish`, { method: "POST" });';

    const inventory = buildInventory({
      openapi: document,
      marks: { tags: {}, routes: {} },
      sources: [{ file: "src\\data\\flip.ts", text }],
    });

    expect(inventory.rows.map((row) => row.files)).toEqual([["src/data/flip.ts"]]);
  });

  it("keeps a GET whose only JSON success has an empty schema as a file or stream", () => {
    const empty = { ...NO_BODY, content: { "application/json": { schema: {} } } };
    const document = {
      paths: {
        "/a/stream": { get: operation("Stream", { responses: { 200: empty } }) },
        "/a/typed": { get: operation("Typed") },
      },
    };

    const inventory = buildInventory({ openapi: document, marks: { tags: {}, routes: {} }, sources: [] });

    expect(Object.fromEntries(inventory.rows.map((row) => [row.path, row.kind]))).toEqual({
      "/a/stream": "file-or-stream",
      "/a/typed": "api-read",
    });
  });

  it("reads a GET with a typed JSON success as a read even beside a bodyless success", () => {
    const document = { paths: { "/mixed": { get: operation("Mixed", { responses: { 200: JSON_BODY, 202: NO_BODY } }) } } };

    const rows = byKey(buildInventory({ openapi: document, marks: { tags: {}, routes: {} }, sources: [] }));

    expect(rows["GET /mixed"].kind).toBe("api-read");
  });

  it("refuses a mark whose kind is not a mark kind", () => {
    const routeMark = { tags: {}, routes: { "POST /things/lookup": ["reed", "typo"] } };
    const tagMark = { tags: { blog: "reed" }, routes: {} };

    expect(() => buildInventory({ openapi: fixtureDocument(), marks: routeMark, sources: [] })).toThrow("unknown mark kind: reed");
    expect(() => buildInventory({ openapi: fixtureDocument(), marks: tagMark, sources: [] })).toThrow("unknown mark kind: reed");
  });

  it("gives a call the method it names and every method at that path when it names none", () => {
    const document = { paths: { "/x/{id}": { get: operation("Read"), put: operation("Save") } } };
    const sources = [
      { file: "src/data/a.ts", text: 'save(`/x/${id}`, { method: "PUT" });' },
      { file: "src/data/b.ts", text: "load(`/x/${id}`);" },
    ];

    const rows = byKey(buildInventory({ openapi: document, marks: { tags: {}, routes: {} }, sources }));

    expect(rows["PUT /x/{id}"].files).toEqual(["src/data/a.ts", "src/data/b.ts"]);
    expect(rows["GET /x/{id}"].files).toEqual(["src/data/b.ts"]);
  });

  /** The `"/x"` inside the arrow function takes no `method:` from the `retry` call around it, so its GET and POST rows both list the file. */
  it("does not give a path inside a callback the method of the call that receives the callback", () => {
    const document = { paths: { "/x": { get: operation("Read"), post: operation("Save") } } };
    const text = 'retry(async () => { const url = "/x"; return get(url); }, { method: "POST" });';

    const rows = byKey(
      buildInventory({
        openapi: document,
        marks: { tags: {}, routes: {} },
        sources: [{ file: "src/data/retry.ts", text }],
      }),
    );

    expect(rows["GET /x"].files).toEqual(["src/data/retry.ts"]);
    expect(rows["POST /x"].files).toEqual(["src/data/retry.ts"]);
  });

  it("reads a GET that answers 204 as a read, and a GET with no body as a file", () => {
    const document = {
      paths: { "/probe": { get: operation("Probe", { responses: { 204: NO_BODY } }) }, "/blob": { get: operation("Blob", { responses: { 200: NO_BODY } }) } },
    };

    const rows = byKey(buildInventory({ openapi: document, marks: { tags: {}, routes: {} }, sources: [] }));

    expect([rows["GET /probe"].kind, rows["GET /blob"].kind]).toEqual(["api-read", "file-or-stream"]);
  });

  it("labels an operation no rule covers unreviewed", () => {
    const odd = { summary: "No success", responses: { default: NO_BODY } };
    const document = { paths: { "/odd": { get: odd, options: operation("Options") } } };

    const inventory = buildInventory({ openapi: document, marks: { tags: {}, routes: {} }, sources: [] });

    expect(Object.fromEntries(Object.entries(byKey(inventory)).map(([key, row]) => [key, row.kind]))).toEqual({
      "GET /odd": "unreviewed",
      "OPTIONS /odd": "unreviewed",
    });
  });

  it("names a mark whose route is gone and fails nothing", () => {
    const marks = { tags: { gone: "external" }, routes: { "POST /gone": ["read", "reads rows"] } };

    const inventory = buildInventory({ openapi: fixtureDocument(), marks, sources: [] });

    expect(inventory.unusedMarks).toEqual(["POST /gone", "tag gone"]);
  });
});

describe("run", () => {
  it("writes the same bytes on a second run", () => {
    const paths = tree(fixtureDocument());

    run({ ...paths, check: false });
    const first = readFileSync(join(paths.webRoot, "rest-inventory.json"), "utf8");
    run({ ...paths, check: false });

    expect(readFileSync(join(paths.webRoot, "rest-inventory.json"), "utf8")).toBe(first);
    expect(first.split("\n").filter((line) => line.includes('"method"'))).toHaveLength(8);
  });

  /** None of the six data files that name `/other` (two in skipped folders, four by file name) counts as its caller. */
  it("leaves out test, fixture and test-support files and folders that name a route", () => {
    const sample = {
      "web/src/data/test-support/helper.ts": 'export const route = "/other";',
      "web/src/data/__fixtures__/sample.ts": 'export const route = "/other";',
      "web/src/data/sample.fixture.ts": 'export const route = "/other";',
      "web/src/data/test-support.ts": 'export const route = "/other";',
      "web/src/data/sample.test.ts": 'export const route = "/other";',
      "web/src/data/sample.test.tsx": 'export const route = "/other";',
    };
    const paths = tree(fixtureDocument(), FIXTURE_MARKS, sample);

    run({ ...paths, check: false });
    const written = JSON.parse(readFileSync(join(paths.webRoot, "rest-inventory.json"), "utf8"));

    expect(written.rows.find((row) => row.path === "/other").files).toEqual([]);
  });

  it("fails --check when a route is added and passes after a rewrite, with the new row unreviewed", () => {
    const paths = tree(fixtureDocument());
    expect(run({ ...paths, check: true }).ok).toBe(false);
    run({ ...paths, check: false });
    expect(run({ ...paths, check: true }).ok).toBe(true);

    const document = fixtureDocument();
    document.paths["/new"] = { get: { summary: "New", responses: { default: NO_BODY } } };
    writeFileSync(paths.document, JSON.stringify(document));

    const stale = run({ ...paths, check: true });
    expect(stale.ok).toBe(false);
    expect(stale.message).toContain("out of date");
    run({ ...paths, check: false });
    expect(run({ ...paths, check: true }).ok).toBe(true);
    expect(readFileSync(join(paths.webRoot, "rest-inventory.json"), "utf8")).toContain('"path":"/new"');
  });

  /** Run through a symlinked path, `--check` exits 1 on a stale file and 0 after a rewrite, so the entry guard still runs `main`. */
  it("exits 1 from the --check command run through a symlink on a stale inventory, and 0 once it is rewritten", () => {
    const { webRoot } = tree(fixtureDocument());

    const stale = cli(webRoot, "--check");
    expect([stale.status, stale.stderr]).toEqual([1, expect.stringContaining("out of date")]);
    expect(cli(webRoot).status).toBe(0);
    expect(cli(webRoot, "--check").status).toBe(0);
  });

  /** Under `node -e … -- --check`, `argv[1]` is `--check`, which names no file, so the import prints nothing and exits 0. */
  it("imports without running or throwing when argv[1] names no file, as under node -e with extra arguments", () => {
    const script = pathToFileURL(join(process.cwd(), "scripts", "rest-inventory.mjs")).href;

    const result = spawnSync(process.execPath, ["-e", `import(${JSON.stringify(script)})`, "--", "--check"], {
      encoding: "utf8",
    });

    expect([result.status, result.stdout, result.stderr]).toEqual([0, "", ""]);
  });
});

describe("the committed inventory", () => {
  const repoRoot = resolve(process.cwd(), "..");
  const document = JSON.parse(readFileSync(join(repoRoot, "services/api/openapi.json"), "utf8"));
  const committed = JSON.parse(readFileSync(join(process.cwd(), "rest-inventory.json"), "utf8"));

  it("equals what the generator writes now, so a changed router or data call needs a rewrite", () => {
    expect(run({ webRoot: process.cwd(), repoRoot, check: true })).toEqual({ ok: true, message: expect.any(String) });
  });

  it("has one row for every operation in services/api/openapi.json", () => {
    const operations = Object.entries(document.paths).flatMap(([path, item]) =>
      Object.keys(item)
        .filter((method) => ["get", "post", "put", "patch", "delete", "head", "options", "trace"].includes(method))
        .map((method) => `${method.toUpperCase()} ${path}`),
    );

    expect(committed.rows.map((row) => `${row.method} ${row.path}`).sort()).toEqual(operations.sort());
  });
});

describe("the mark registry", () => {
  const marks = JSON.parse(readFileSync(join(process.cwd(), "scripts/rest-inventory.marks.json"), "utf8"));

  it("gives every mark a known kind and a reason", () => {
    for (const kind of Object.values(marks.tags)) expect(MARK_KINDS).toContain(kind);
    for (const [route, [kind, why]] of Object.entries(marks.routes)) {
      expect(MARK_KINDS, route).toContain(kind);
      expect(why.trim().length, route).toBeGreaterThan(0);
    }
  });
});
