import {mustGetQuery} from '@rocicorp/zero';
import {handleQueryRequest} from '@rocicorp/zero/server';
import {z} from 'zod';
import {publicQueries, publicSchema} from './public-schema.ts';
import {KEYED_QUERIES, queries, runDriverKeys, runListArgs} from './queries.ts';
import {schema, type RunCounts, type SyncContext} from './schema.ts';
import {readRequestBody} from './body.ts';
import {tokenSubject} from './token.ts';

/** One account's stored permission list, role and email (to find the invitations sent to it); empty keys when no row holds the account (`permissions.ts` has the reader). */
export type ViewerAccess = {keys: string[]; role: string; email?: string | null};
export type PermissionsReader = (userId: string) => Promise<ViewerAccess>;
/** The stored run count of each key named and the run table's size, or none while Postgres has no estimate (`permissions.ts` has the reader). */
export type RunCountReader = (keys: string[]) => Promise<RunCounts | undefined>;
/** How the handler knows a viewer: the secret its token is signed with, the reader of its stored list and role, and that read's deadline;
 *  `counts` reads the key counts a run list starts from, and a handler without it leaves Zero's planner to choose. */
export type Access = {secret: string; held: PermissionsReader; counts?: RunCountReader; deadlineMs?: number};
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

// Review finding (the count read races no deadline) left as is: the count adds no timer of its own, and the reader's `statement_timeout`
// (`readerClient`, `HELD_DEADLINE_MS`) ends a count that runs past it, after which the planner chooses.
/** The stored counts of every key this request's run lists could start from, read once, or none when no list names one or the read fails,
 *  which leaves the planner to choose with no retry; the log names the error and its database code, no key. */
async function runCounts(access: Access, asked: {name: string; args: unknown[]}[], ctx: SyncContext): Promise<RunCounts | undefined> {
  const keys = new Set(asked.filter(({name}) => name === 'runs.list')
    .flatMap(({args}) => Object.values(runDriverKeys(runListArgs.parse(args[0]), ctx)).filter(key => key !== undefined)));
  if (!access.counts || keys.size === 0) return undefined;
  try {
    return await access.counts([...keys]);
  } catch (error) {
    const {name, message, code} = (error ?? {}) as {name?: string; message?: string; code?: string};
    console.error('run count read failed:', code ?? name ?? 'unknown', code ? name : message);
    return undefined;
  }
}

/** Every query name a `defineQueries` tree holds, as `namespace.query`. */
function queryNames(tree: typeof queries | typeof publicQueries): string[] {
  return Object.entries(tree).filter(([key]) => key !== '~').flatMap(([namespace, entries]) =>
    Object.keys(entries).filter(key => key !== '~').map(key => `${namespace}.${key}`));
}
/** The request shape Zero posts to transform queries: the named queries and their arguments. */
const wireRequest = (names: string[]) => z.tuple([z.literal('transform'), z.array(z.object({
  id: z.string().max(128), name: z.enum(names as [string, ...string[]]), args: z.tuple([z.unknown()]),
})).max(100)]);
/** What a request with no token may carry: public names only, with their one argument at most. */
const publicRequest = z.tuple([z.literal('transform'), z.array(z.object({
  id: z.string().max(128), name: z.enum(queryNames(publicQueries) as [string, ...string[]]), args: z.array(z.unknown()).max(1),
})).max(100)]);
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
export async function handleRequest(request: Request, access: Access): Promise<Response> {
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
  // A name with no row in `KEYED_QUERIES` is refused here, so a query added without its arguments is never served.
  const body = wireRequest(Object.keys(KEYED_QUERIES)).safeParse(json);
  if (!body.success) return Response.json({error: 'Invalid query request'}, {status: 400});
  for (const query of body.data[1]) {
    if (!KEYED_QUERIES[query.name].safeParse(query.args[0]).success) return Response.json({error: 'Invalid query arguments'}, {status: 400});
  }
  // The token is the API's own, checked here with the secret both hold; the stored list is empty for no account or a deactivated one.
  const userId = tokenSubject(bearer, access.secret);
  if (!userId) return Response.json({error: 'Unauthorized'}, {status: 401});
  const viewer = await heldAccess(access, userId);
  if (!viewer) return Response.json({error: 'Authorization unavailable'}, {status: 503});
  if (!viewer.keys.length) return Response.json({error: 'Unauthorized'}, {status: 401});
  // Review finding (`GE_API_ZERO_ENABLED=false` does not stop a read that asks the API nothing) shown invalid: the flag stops
  // minting, so the last token dies within `TOKEN_SECONDS` (300, `sync_reads.py`) and opens only rows the stored list still grants;
  // rollback turns Zero off by stopping `ge-zero.service` (`infra/zero/README.md`), which ends these reads at once.
  const ctx: SyncContext = {userId, keys: viewer.keys, role: viewer.role, email: viewer.email};
  ctx.runCounts = await runCounts(access, body.data[1], ctx);
  const response = await handleQueryRequest({schema, userID: userId,
    body: JSON.parse(text), query: new URL(request.url).searchParams,
    handler: (name, args) => mustGetQuery(queries, name).fn({args, ctx})});
  return Response.json(response, {headers: {'Cache-Control': 'no-store'}});
}
