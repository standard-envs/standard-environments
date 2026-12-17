import {
  createBuilder,
  mustGetQuery,
  type AnyCustomQuery,
  type AnyQueryRegistry,
  type Schema as ZeroSchema,
  type SchemaQuery,
} from '@rocicorp/zero';
import {handleQueryRequest} from '@rocicorp/zero/server';
import {z} from 'zod';
import {publicQueries, publicSchema} from './public-schema.ts';
import {
  KEYED_QUERIES,
  composeQueries,
  queries,
  runDrivers,
  type ExtraQueryNamespaces,
  type RunCountReader,
  type ValidatedQueryNamespaces,
} from './queries.ts';
import {schema, type SyncContext} from './schema.ts';
import {readRequestBody} from './body.ts';
import {tokenSubject} from './token.ts';

/** One account's stored permission list, role and email (to find the invitations sent to it); empty keys when no row holds the account (`permissions.ts` has the reader). */
export type ViewerAccess = {keys: string[]; role: string; email?: string | null};
export type PermissionsReader = (userId: string) => Promise<ViewerAccess>;
/** How the handler knows a viewer: the secret its token is signed with, the reader of its stored list and role, and that read's deadline;
 *  `counts` reads what chooses where a run list starts, and a handler without it leaves Zero's planner to choose. */
export type Access = {secret: string; held: PermissionsReader; counts?: RunCountReader; deadlineMs?: number};
const QUERY_REGISTRY_BRAND: unique symbol = Symbol('QueryRegistry');
/** Schema, Zero query registry, and derived argument validators built together by `createQueryRegistry`. */
export type QueryRegistry = {
  readonly [QUERY_REGISTRY_BRAND]: true;
  readonly schema: ZeroSchema;
  readonly queries: AnyQueryRegistry;
  readonly keyedQueries: Readonly<Record<string, z.ZodType>>;
};
/** Build a QueryRegistry whose query tree and validators derive from `targetSchema`'s builder. */
export function createQueryRegistry<
  TSchema extends ZeroSchema,
  const Extra extends ValidatedQueryNamespaces<TSchema>,
>(
  targetSchema: TSchema,
  buildExtra: (zql: SchemaQuery<TSchema>) => Extra & ExtraQueryNamespaces<Extra, TSchema>,
): QueryRegistry {
  const composed = composeQueries<TSchema, Extra>(buildExtra(createBuilder(targetSchema)));
  return {[QUERY_REGISTRY_BRAND]: true, schema: targetSchema, queries: composed.queries, keyedQueries: composed.keyedQueries};
}
const DEFAULT_REGISTRY: QueryRegistry = {[QUERY_REGISTRY_BRAND]: true, schema, queries, keyedQueries: KEYED_QUERIES};
/** How long the list read may take before the request answers 503. */
export const HELD_DEADLINE_MS = 10000;
/** The viewer's stored list and role, or null when the read fails or outlasts its deadline; the log names the error and its database code, no token and no row. */
async function heldAccess(access: Access, userId: string): Promise<ViewerAccess | null> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const late = new Promise<never>((_, reject) => {
    timer = setTimeout(() => reject(new Error('permission read timed out')), access.deadlineMs ?? HELD_DEADLINE_MS);
  });
  try {
    return await Promise.race([access.held(userId), late]);
  } catch (error) {
    const {name, message, code} = (error ?? {}) as {name?: string; message?: string; code?: string};
    console.error('permission read failed:', code ?? name ?? 'unknown', code ? name : message);
    return null;
  } finally {
    clearTimeout(timer);
  }
}

/** What starts each of this request's run lists, chosen from stored rows (`runDrivers`), or nothing when no list can be sized or a read fails,
 *  which leaves the planner to choose with no retry; the log gives the database code and the error's name, or with no code its name and message. */
async function runListDrivers(access: Access, asked: {name: string; args: unknown[]}[], ctx: SyncContext): Promise<SyncContext['runDrivers']> {
  if (!access.counts) return undefined;
  try {
    return await runDrivers(access.counts, asked.filter(({name}) => name === 'runs.list').map(({args}) => args[0]), ctx);
  } catch (error) {
    const {name, message, code} = (error ?? {}) as {name?: string; message?: string; code?: string};
    console.error('run count read failed:', code ?? name ?? 'unknown', code ? name : message);
    return undefined;
  }
}

/** One request's query, `runs.list` and walk counts and each phase's time in whole ms, logged once; a phase it did not reach is absent. */
type PhaseTimes = {queries: number; lists: number; walks: number; permission?: number; count?: number; walk?: number; build?: number; total?: number};
/** Whole milliseconds since *start*. */
const elapsed = (start: number) => Math.round(performance.now() - start);
/** *counts*, timing its key read into `count` and its batched walk read into `walk`. */
function timedCounts(counts: RunCountReader, phases: PhaseTimes): RunCountReader {
  return {
    keys: /** Count the keys and time the read. */ async keys => {
      const start = performance.now();
      try {return await counts.keys(keys);} finally {phases.count = elapsed(start);}
    },
    fills: /** Count the distinct walks and time their shared read. */ async (walks, viewerKeys) => {
      const start = performance.now();
      phases.walks = walks.length;
      try {return await counts.fills(walks, viewerKeys);} finally {phases.walk = elapsed(start);}
    },
  };
}

/** Every query name a `defineQueries` tree holds, as `namespace.query`. */
function queryNames(tree: typeof queries | typeof publicQueries): string[] {
  return Object.entries(tree).filter(([key]) => key !== '~').flatMap(([namespace, entries]) =>
    Object.keys(entries).filter(key => key !== '~').map(key => `${namespace}.${key}`));
}
/** The request shape Zero posts to transform queries: the named queries and their arguments. */
const wireRequest = (names: string[]) => z.tuple([z.literal('transform'), z.array(z.object({
  id: z.string().max(128), name: z.enum(names as [string, ...string[]]), args: z.tuple([z.unknown()]),
}))]);
/** What a request with no token may carry: public names only, with their one argument at most. */
const publicRequest = z.tuple([z.literal('transform'), z.array(z.object({
  id: z.string().max(128), name: z.enum(queryNames(publicQueries) as [string, ...string[]]), args: z.array(z.unknown()).max(1),
}))]);
// Review finding (no upper bound on chunk, CWE-770) does not hold: a cap still leaves every chunk
// under it, and one visitor can open more sockets, so it would bound nothing. The control is a rate
// limit at the edge (threat model, Public Benchmarks page), and no measured load asks for a cap.
/** The argument each public query takes; a name not listed takes none. */
const publicArgs: Record<string, z.ZodType> = {
  'publicBenchmark.page': z.strictObject({listing: z.uuid()}),
  'publicBenchmark.runs': z.strictObject({listing: z.uuid(), chunk: z.int().min(0)}),
  // A metric key's form, not a list of them, so a measure the API adds needs no edit here.
  'publicBenchmark.bytask': z.strictObject({listing: z.uuid(), measure: z.string().regex(/^[a-z0-9_]+$/)}),
};

/** Answer a request with no token from the public queries alone. Anything else
    is refused as the token check always refused it; an empty list keeps a connected visitor connected. */
async function handlePublicRequest(request: Request): Promise<Response> {
  const text = await readRequestBody(request);
  if (text === null) return Response.json({error: 'Request too large'}, {status: 413});
  let json: unknown;
  try {json = JSON.parse(text);} catch {return Response.json({error: 'Unauthorized'}, {status: 401});}
  const body = publicRequest.safeParse(json);
  if (!body.success) return Response.json({error: 'Unauthorized'}, {status: 401});
  for (const {name, args} of body.data[1]) {
    const shape = publicArgs[name];
    if (shape ? !shape.safeParse(args[0]).success : args.length > 0) {
      return Response.json({error: 'Invalid query arguments'}, {status: 400});
    }
  }
  const response = await handleQueryRequest({schema: publicSchema, userID: null, body: JSON.parse(text),
    query: new URL(request.url).searchParams,
    handler: (name, args) => mustGetQuery(publicQueries, name).fn({args, ctx: {userId: 'anon'}})});
  return Response.json(response, {headers: {'Cache-Control': 'no-store'}});
}

/** Answer the named queries filtered to the viewer's stored permission list; no query asks the API. */
export async function handleRequest(request: Request, access: Access, registry: QueryRegistry = DEFAULT_REGISTRY): Promise<Response> {
  const entered = performance.now();
  if (request.method !== 'POST') return new Response(null, {status: 405});
  const bearer = request.headers.get('authorization');
  // Review (PR 1529, rate-limit anonymous client groups), kept: the owner chose the existing
  // Zero, with a 50-visitor production load test deciding any limit (plan R18); a limit would
  // sit at the edge, as the threat model's Public Benchmarks page entry records.
  if (!bearer?.startsWith('Bearer ')) return handlePublicRequest(request);
  const text = await readRequestBody(request);
  if (text === null) return Response.json({error: 'Request too large'}, {status: 413});
  let json: unknown;
  try {json = JSON.parse(text);} catch {return Response.json({error: 'Invalid JSON'}, {status: 400});}
  // A name with no row in `keyedQueries` is refused here, so a query added without its arguments is never served.
  const body = wireRequest(Object.keys(registry.keyedQueries)).safeParse(json);
  if (!body.success) return Response.json({error: 'Invalid query request'}, {status: 400});
  // Review finding (discarded parsed Zod value) shown invalid: line 164 is the pre-auth 400 gate,
  // while `mustGetQuery(...).fn` runs Zero's `validateInput` (`~standard.validate`, `validate-input.js:29`)
  // and passes the transformed/defaulted Zod output to `definition.fn`, keeping wire args for `.nameAndArgs`;
  // `runDrivers` (`queries.ts:479`) also parses `runListArgs` itself.
  for (const query of body.data[1]) {
    if (!registry.keyedQueries[query.name].safeParse(query.args[0]).success) return Response.json({error: 'Invalid query arguments'}, {status: 400});
  }
  // The token is the API's own, checked here with the secret both hold; the stored list is empty for no account or a deactivated one.
  const userId = tokenSubject(bearer, access.secret);
  if (!userId) return Response.json({error: 'Unauthorized'}, {status: 401});
  const asked = body.data[1];
  const phases: PhaseTimes = {queries: asked.length, lists: asked.filter(({name}) => name === 'runs.list').length, walks: 0};
  try {
    let start = performance.now();
    const viewer = await heldAccess(access, userId);
    phases.permission = elapsed(start);
    if (!viewer) return Response.json({error: 'Authorization unavailable'}, {status: 503});
    if (!viewer.keys.length) return Response.json({error: 'Unauthorized'}, {status: 401});
    // Review finding (`GE_API_ZERO_ENABLED=false` does not stop a read that asks the API nothing) shown invalid: the flag stops
    // minting, so the last token dies within `TOKEN_SECONDS` (300, `sync_reads.py`) and opens only rows the stored list still grants;
    // rollback turns Zero off by stopping `ge-zero.service` (`infra/zero/README.md`), which ends these reads at once.
    const ctx: SyncContext = {userId, keys: viewer.keys, role: viewer.role, email: viewer.email};
    // Review finding (the count read races no deadline) left as is: the count and walk reads add no timer of their own, and the reader's
    // `statement_timeout` (`readerClient`, `HELD_DEADLINE_MS`) ends one that runs past it, after which the planner chooses; either read waits
    // unsent, with that timeout not yet started, while its connection opens or every connection is full, as `readerClient`'s note says.
    ctx.runDrivers = await runListDrivers({...access, counts: access.counts && timedCounts(access.counts, phases)}, asked, ctx);
    start = performance.now();
    const response = await handleQueryRequest({schema: registry.schema, userID: userId,
      body: JSON.parse(text), query: new URL(request.url).searchParams,
      handler: /** Build the named query with this request's context. */ (name, args) =>
        (mustGetQuery(registry.queries as Parameters<typeof mustGetQuery>[0], name) as AnyCustomQuery).fn({args, ctx})});
    phases.build = elapsed(start);
    return Response.json(response, {headers: {'Cache-Control': 'no-store'}});
  } finally {
    // Review finding (a line for each 401 and 503 too) left as is: a request whose token fails its check is answered above before any
    // line, a 401 for an empty permission list and a 503 each follow a permission read this line times, and logging only slow requests
    // would need a threshold no measurement sets yet.
    phases.total = elapsed(entered);
    console.log('query request ms', JSON.stringify(phases));
  }
}
