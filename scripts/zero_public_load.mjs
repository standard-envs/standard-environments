// Signed-out Zero checks: `load` opens many visitors and reports their timings, and `tables` proves a
// signed-out socket reads no private row. Run `tables` again whenever the Zero pin moves.
//   node --experimental-strip-types scripts/zero_public_load.mjs load --listing ID --clients 50 --server URL --database URL
//   node --experimental-strip-types scripts/zero_public_load.mjs tables --server URL
import { randomUUID } from "node:crypto";
import { createRequire } from "node:module";
import { parseArgs } from "node:util";

const ZERO_DIR = new URL("../services/zero/", import.meta.url);
const require = createRequire(new URL("package.json", ZERO_DIR));
const { Zero, createBuilder } = await import(require.resolve("@rocicorp/zero"));
const { publicQueries, publicSchema } = await import(new URL("src/public-schema.ts", ZERO_DIR).href);
const { schema } = await import(new URL("src/schema.ts", ZERO_DIR).href);
const { values, positionals } = parseArgs({
  allowPositionals: true,
  options: { server: { type: "string" }, listing: { type: "string" }, clients: { type: "string", default: "50" }, database: { type: "string" }, hold: { type: "string", default: "12" } },
});
const [mode] = positionals;
const { server } = values;
const HOLD_MS = Number(values.hold) * 1000;
const PUBLIC_TABLE = "publicBenchmarkParts";
if (!server || !["load", "tables"].includes(mode) || (mode === "load" && !values.listing)) throw new Error("usage: zero_public_load.mjs load --listing ID|tables --server URL");

/** Resolve after *ms*. */
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
/** Median and worst of some timings, in whole milliseconds. */
function spread(times) {
  const sorted = [...times].sort((a, b) => a - b);
  return { median: Math.round(sorted[Math.floor(sorted.length / 2)]), max: Math.round(sorted.at(-1)) };
}

/** Open signed-out visitors, time their first rows and a stored change, and count Zero's records per visitor. */
async function load(count) {
  const sql = values.database ? await database(values.database) : null;
  const before = sql ? await recordRows(sql) : {};
  const visitors = Array.from({ length: count }, () => visitor());
  await Promise.all(visitors.map(entry => entry.firstRow));
  const report = { clients: count, firstRowMs: spread(visitors.map(entry => entry.firstRowMs)) };
  report.documentBytes = visitors[0].bytes();
  if (sql) {
    const changed = visitors.map(entry => entry.nextChange());
    const started = performance.now();
    await sql`UPDATE public_benchmark_parts SET value = jsonb_set(value, '{updating}', to_jsonb(NOT (value->>'updating')::boolean)) WHERE part = 'status'`;
    const seen = await Promise.all(changed);
    report.changeMs = spread(seen.map(at => at - started));
    report.clientsThatSawChange = seen.length;
  }
  await wait(HOLD_MS);
  report.stillConnectedAfterHold = visitors.filter(entry => entry.zero.connection.state.current.name === "connected").length;
  if (sql) {
    const after = await recordRows(sql);
    report.zeroRecordRowsPerClient = Object.fromEntries(Object.keys(after).map(name => [name, (after[name] - before[name]) / count]));
    await sql.end();
  }
  await Promise.all(visitors.map(entry => entry.zero.close()));
  console.log(JSON.stringify(report));
}

/** One signed-out visitor on the page query; its own storage key makes it its own client group, as a browser visit is. */
function visitor() {
  const started = performance.now();
  const zero = new Zero({ server, schema: publicSchema, kvStore: "mem", storageKey: randomUUID() });
  const entry = {
    zero, firstRowMs: 0, rows: [],
    bytes: () => JSON.stringify(entry.rows).length,
    updating: () => entry.rows.find(row => row.part === "status")?.content.updating,
    nextChange: () => new Promise(resolve => { entry.waitingFrom = entry.updating(); entry.onChange = resolve; }),
  };
  entry.firstRow = new Promise(resolve => {
    zero.materialize(publicQueries.publicBenchmark.page({ listing: values.listing })).addListener(rows => {
      entry.rows = rows;
      if (rows.length && !entry.firstRowMs) { entry.firstRowMs = performance.now() - started; resolve(); }
      if (entry.updating() !== entry.waitingFrom) entry.onChange?.(performance.now());
    });
  });
  return entry;
}

/** A connection to the local test database that holds the documents and Zero's records. */
async function database(url) {
  if (!/^postgres(ql)?:\/\/[^/]*@?(127\.0\.0\.1|localhost)[:/]/.test(url) || !url.includes("/ge_test")) throw new Error("--database must be a local ge_test database");
  const { default: postgres } = await import(require.resolve("postgres"));
  return postgres(url);
}

/** Row counts of each table in Zero's own record schema. */
async function recordRows(sql) {
  const tables = await sql`SELECT tablename FROM pg_tables WHERE schemaname = 'ge_display_0/cvr' AND tablename <> 'versionHistory'`;
  const counts = {};
  for (const { tablename } of tables) {
    const [row] = await sql`SELECT count(*)::int AS n FROM ${sql(`ge_display_0/cvr`)}.${sql(tablename)}`;
    counts[tablename] = row.n;
  }
  return counts;
}

/** Name every published table in a hand-written query on a signed-out socket, and fail if a private row arrives or it never connected. */
// Review (PR 1529, the probe stops at the handler) does not hold: hand-written queries never reach handleRequest;
// zero-cache refused them ("Legacy queries are disabled") by default and returned no row with ZERO_ALLOW_LEGACY_QUERIES=true.
async function tables() {
  const legacy = { ...schema, enableLegacyQueries: true };
  const zero = new Zero({ server, schema: legacy, kvStore: "mem" });
  const states = [];
  zero.connection.state.subscribe(state => states.push(state.name));
  const zql = createBuilder(legacy);
  const views = Object.keys(schema.tables).map(name => [name, zero.materialize(zql[name])]);
  await wait(HOLD_MS);
  const leaked = views.filter(([name, view]) => name !== PUBLIC_TABLE && view.data.length > 0).map(([name, view]) => [name, view.data.length]);
  console.log(JSON.stringify({ tables: views.length, leaked, states }));
  await zero.close();
  if (leaked.length || !states.includes("connected")) process.exitCode = 1;
}

await (mode === "load" ? load(Number(values.clients)) : tables());
process.exit();
