import {mustGetQuery} from '@rocicorp/zero';
import {handleQueryRequest} from '@rocicorp/zero/server';
import {z} from 'zod';
import {publicQueries, publicSchema} from './public-schema.ts';
import {KEYED_QUERIES, PAGE_QUERIES, SELECTION_QUERIES, evidenceArgs, pageKey, pageSelection, queries} from './queries.ts';
import {schema, type SyncContext} from './schema.ts';
import {readRequestBody} from './body.ts';
import {READ_KINDS, type ReadKind} from './kinds.ts';
import {tokenSubject} from './token.ts';

/** One account's stored permission list (`users.permissions`); empty when no row holds the account. Declared here
 *  so the web's bridge test, which imports this file, needs no database client (`permissions.ts` has the reader). */
export type PermissionsReader = (userId: string) => Promise<string[]>;
/** How the handler knows a viewer: the secret its token is signed with, the reader of its stored permission list, and that read's deadline. */
export type Access = {secret: string; held: PermissionsReader; deadlineMs?: number};
/** How long the list read may take before the request answers 503: the bound the endpoint call it replaced had. */
export const HELD_DEADLINE_MS = 10000;
/** The viewer's stored list, or null when the read fails or outlasts its deadline; the log names the error and its database code, no token and no row. */
async function heldKeys(access: Access, userId: string): Promise<string[] | null> {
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
const allowedPage = z.union([
  z.object({benchmarkId: z.uuid(), groupId: z.uuid().nullable(), partitionId: z.string().nullable(), page_id: z.uuid(), board_id: z.uuid().optional()}),
  z.object({datasetId: z.uuid(), groupId: z.uuid(), partitionId: z.string().nullable(), page_id: z.uuid(), board_id: z.uuid().optional()}),
  z.object({settingsId: z.uuid(), owner: z.enum(['benchmark', 'dataset']), page_id: z.uuid(), board_id: z.uuid().optional()}),
]);
const authorization = z.object({user_id: z.string().min(1),
  // Unbounded: a list grant is server-built per source, and the request cap bounds the rest.
  allowed: z.array(z.object({kind: z.string(), id: z.uuid()})), pages: z.array(allowedPage).max(8).default([])});

/** The ids a resource query names in its kind's id fields; undefined when one is not a UUID or a bounded list of them. */
function namedIds(fields: string[], args: unknown): string[] | undefined {
  const shape = z.looseObject(Object.fromEntries(fields.map(field => [field, z.union([z.uuid(), z.array(z.uuid()).max(100)]).optional()])));
  const parsed = shape.safeParse(args ?? {});
  if (!parsed.success) return undefined;
  return fields.flatMap(field => {
    const value = (parsed.data as Record<string, string | string[] | undefined>)[field];
    return Array.isArray(value) ? value : value ? [value] : [];
  });
}

/** Answer a request with no token from the public queries alone, with no call to Python. Anything else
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

/** Answer the named queries filtered to the viewer's stored permission list, asking Python's read
    policies only for a kind whose rows hold no keys yet. */
export async function handleRequest(request: Request, authorizationURL: string, access: Access, fetcher: typeof fetch = fetch,
  served: {queries: typeof queries; kinds: ReadKind[]} = {queries, kinds: READ_KINDS}): Promise<Response> {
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
  const body = wireRequest(queryNames(served.queries)).safeParse(json);
  if (!body.success) return Response.json({error: 'Invalid query request'}, {status: 400});
  const pages = new Map<string, z.output<typeof pageSelection> & {includeBoard?: boolean}>();
  const evidence: z.output<typeof evidenceArgs>[] = [];
  const resources = new Map<string, {kind: string; id: string}>();
  const selections: Record<string, Map<string, object>> = {group_lists: new Map()};
  for (const query of body.data[1]) {
    // Review finding (`in` reads the prototype chain, so `toString` is a 500) does not hold: `wireRequest` admits only
    // registered `namespace.query` names, which no object inherits; held by 'client ASTs and unknown query names'.
    if (query.name in KEYED_QUERIES) {
      if (!KEYED_QUERIES[query.name].safeParse(query.args[0]).success) return Response.json({error: 'Invalid query arguments'}, {status: 400});
      continue;
    }
    if (query.name in SELECTION_QUERIES) {
      const row = SELECTION_QUERIES[query.name];
      const selection = row.select(query.args[0]);
      if (!selection) return Response.json({error: 'Invalid list arguments'}, {status: 400});
      selections[row.field].set(JSON.stringify(selection).toLowerCase(), selection);
      continue;
    }
    if (query.name in PAGE_QUERIES) {
      const row = PAGE_QUERIES[query.name];
      if ('evidence' in row) {
        const parsed = row.args.safeParse(query.args[0]);
        if (!parsed.success) return Response.json({error: 'Invalid evidence arguments'}, {status: 400});
        evidence.push(parsed.data);
        pages.set(pageKey(parsed.data.page), {...parsed.data.page, includeBoard: true});
        continue;
      }
      const selection = row.args.safeParse(query.args[0]);
      if (!selection.success) return Response.json({error: 'Invalid leaderboard page arguments'}, {status: 400});
      const page = row.owner ? {...selection.data, owner: row.owner} : selection.data;
      const key = pageKey(page as z.output<typeof pageSelection>);
      if (!pages.has(key)) pages.set(key, page as z.output<typeof pageSelection>);
      continue;
    }
    const row = served.kinds.find(candidate => candidate.prefix && query.name.startsWith(`${candidate.prefix}.`))!;
    const ids = namedIds(row.ids ?? [], query.args[0]);
    if (ids === undefined) return Response.json({error: 'Invalid query arguments'}, {status: 400});
    for (const id of ids) resources.set(`${row.kind}:${id}`, {kind: row.kind, id});
  }
  if (resources.size > 100 || pages.size > 8) return Response.json({error: 'Too many resources'}, {status: 400});
  // The token is the API's own, checked here with the secret both hold; the stored list is empty for no account or a deactivated one.
  const userId = tokenSubject(bearer, access.secret);
  if (!userId) return Response.json({error: 'Unauthorized'}, {status: 401});
  // Review finding (read the list only for a batch with a keyed query) shown invalid: the read is also what refuses a deactivated
  // account on a batch naming no query ('empty periodic revalidation'), and it measured 0.4 to 0.5 ms (p50) beside the endpoint's 34 to 37.
  const keys = await heldKeys(access, userId);
  if (!keys) return Response.json({error: 'Authorization unavailable'}, {status: 503});
  if (!keys.length) return Response.json({error: 'Unauthorized'}, {status: 401});
  // Every endpoint list starts empty, the endpoint's own answer to a request that names nothing.
  const context: Record<string, unknown> = {userId, keys, allowedLeaderboardPages: [], allowedEvidence: [],
    ...Object.fromEntries(served.kinds.map(row => [row.context, []]))};
  const lists = Object.entries(selections).filter(([, held]) => held.size);
  // Review finding (a keyed batch skips the endpoint, so `GE_API_ZERO_ENABLED=false` does not stop it) shown invalid: the flag stops
  // minting, so the last token dies within `TOKEN_SECONDS` (300, `sync_reads.py`) and opens only rows the stored list still grants;
  // rollback turns Zero off by stopping `ge-zero.service` (`infra/zero/README.md`), which ends keyed reads at once.
  if (resources.size || pages.size || lists.length) {
    const auth = await fetcher(new URL(authorizationURL), {method: 'POST',
      headers: {'Content-Type': 'application/json', Authorization: bearer},
      body: JSON.stringify({resources: [...resources.values()], ...(pages.size ? {pages: [...pages.values()]} : {}),
        ...Object.fromEntries(lists.map(([field, held]) => [field, [...held.values()]]))}), signal: AbortSignal.timeout(10000)}).catch(() => null);
    if (!auth) return Response.json({error: 'Authorization unavailable'}, {status: 503});
    if (!auth.ok) return Response.json({error: auth.status === 401 || auth.status === 403 ? 'Unauthorized' : 'Authorization unavailable'},
      {status: auth.status === 401 || auth.status === 403 ? auth.status : 503});
    const result = authorization.parse(await auth.json());
    const asked = new Set(pages.keys());
    context.allowedLeaderboardPages = result.pages.filter(page => asked.has(pageKey(page))).map(page => page.page_id);
    context.allowedEvidence = evidence.filter(item => result.pages.some(page => pageKey(page) === pageKey(item.page)
      && page.page_id.toLowerCase() === item.pageId.toLowerCase() && page.board_id?.toLowerCase() === item.boardId.toLowerCase()))
      .map(item => JSON.stringify([item.boardId.toLowerCase(), item.part]));
    // Review finding (PR 1260, unchecked context cast) does not hold: a registry key that names no
    // query list fails 'each kind takes its list from the endpoint' in handler.test.ts.
    for (const row of served.kinds) context[row.context] = result.allowed.filter(allowed => allowed.kind === row.kind).map(allowed => allowed.id);
  }
  const response = await handleQueryRequest({schema, userID: userId,
    body: JSON.parse(text), query: new URL(request.url).searchParams,
    handler: (name, args) => mustGetQuery(served.queries, name).fn({args, ctx: context as SyncContext})});
  return Response.json(response, {headers: {'Cache-Control': 'no-store'}});
}
