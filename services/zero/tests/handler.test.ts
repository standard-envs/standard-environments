import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import test from 'node:test';
import {isDeepStrictEqual} from 'node:util';
import {MAX_REQUEST_BYTES} from '../src/body.ts';
import {KEYED_QUERIES, pageKey, queries} from '../src/queries.ts';
import {ACCOUNT, KEYS, SECRET, TOKEN, access, handleRequest, signedToken} from './access.ts';

const taskId = '00000000-0000-4000-8000-000000000001';
const deniedId = '00000000-0000-4000-8000-000000000002';
/** A fetch that fails the test when a request the stored list answers reaches the permission endpoint. */
const noEndpoint: typeof fetch = async () => assert.fail('the permission endpoint must not be called');

/** Build the real Zero 1.10 transform wire request. */
function request(name: string, args: unknown, token = TOKEN): Request {
  return new Request('http://localhost/query', {method: 'POST',
    headers: token ? {Authorization: `Bearer ${token}`} : {},
    body: JSON.stringify(['transform', [{id: 'q1', name, args: [args]}]])});
}

/** Return a Python authorization response without accepting client identity. */
function authorize(allowed: {kind: string; id: string}[] = [{kind: 'improvement_issue', id: taskId}]): typeof fetch {
  return async (_input, init) => {
    assert.equal(new Headers(init?.headers).get('Authorization'), `Bearer ${TOKEN}`);
    return Response.json({user_id: 'verified-account', allowed, pages: []});
  };
}

type Predicate = {type: string; conditions?: Predicate[]; op?: string;
  related?: {correlation: {parentField: string[]; childField: string[]}; subquery: QueryAST};
  left?: {type: string; name: string}; right?: {type: string; value: unknown}};
type QueryAST = {table: string; where?: Predicate};

/** Keep only effective conjuncts; a predicate hidden under OR cannot satisfy a guard. */
function conjuncts(condition?: Predicate): Predicate[] {
  return condition?.type === 'and' ? condition.conditions!.flatMap(conjuncts) : condition ? [condition] : [];
}

/** Require an exact scalar guard directly in this query's conjunction. */
function requireScalar(ast: QueryAST, column: string, op: string, value: unknown): void {
  assert.ok(conjuncts(ast.where).some(condition => isDeepStrictEqual(condition,
    {type: 'simple', op, left: {type: 'column', name: column}, right: {type: 'literal', value}})),
  `${ast.table} must constrain ${column} ${op} ${JSON.stringify(value)}`);
}

/** Require a conjunctive EXISTS joined through the exact resource or epoch key. */
function requireExists(ast: QueryAST, table: string, parent: string[], child: string[]): QueryAST {
  const predicate = conjuncts(ast.where).find(condition => condition.type === 'correlatedSubquery'
    && condition.op === 'EXISTS' && condition.related?.subquery.table === table);
  assert.ok(predicate?.related, `${ast.table} must require EXISTS ${table}`);
  assert.deepEqual(predicate.related.correlation, {parentField: parent, childField: child});
  return predicate.related.subquery;
}

/** Verify a root's resource subset is the endpoint's list, with no grant or epoch table behind it. */
function requireAuthorization(ast: QueryAST, column: string, _kind: string, allowed = [taskId]): void {
  requireScalar(ast, column, 'IN', allowed);
  assert.doesNotMatch(JSON.stringify(ast), /sync_read_grants|sync_authorization_epoch/);
}

test('jobs.viewport opens the named jobs by the viewer\'s stored keys, with no call to the endpoint', async () => {
  const response = await handleRequest(request('jobs.viewport', {jobIds: [taskId, deniedId]}), 'https://api.example.test', noEndpoint);
  assert.equal(response.status, 200);
  const result = await response.json();
  assert.equal(result.userID, ACCOUNT);
  const ast: QueryAST & {limit?: number} = result.queries[0].ast;
  assert.equal(ast.table, 'job_submissions');
  requireScalar(ast, 'job_id', 'IN', [taskId, deniedId]);
  requireScalar(requireExists(ast, 'run_list_keys', ['job_id'], ['job_id']), 'key', 'IN', KEYS);
  assert.equal(ast.limit, 100);
});

test('a token that is expired, under another secret, for another audience or malformed is refused before the list is read', async () => {
  const past = Math.floor(Date.now() / 1000) - 1;
  for (const [route, token] of [['expired', signedToken({exp: past})], ['another secret', signedToken({}, `${SECRET}x`)],
    ['another audience', signedToken({aud: 'ge-blog-draft'})], ['no subject', signedToken({sub: ''})], ['not a token', 'scoped-token']] as const) {
    let reads = 0;
    const response = await handleRequest(request('runs.list', {}, token), 'https://api.example.test', noEndpoint, undefined,
      {secret: SECRET, held: async () => {reads++; return KEYS;}});
    assert.equal(response.status, 401, route);
    assert.deepEqual(await response.json(), {error: 'Unauthorized'});
    assert.equal(reads, 0, route);
  }
});

test('the account read is the token\'s subject, and an account whose stored list is empty is refused', async () => {
  const read: string[] = [];
  const held = /** Record the account asked for; only `ACCOUNT` holds keys. */ async (userId: string) => {read.push(userId); return userId === ACCOUNT ? KEYS : [];};
  const known = await handleRequest(request('runs.list', {}), 'https://api.example.test', noEndpoint, undefined, {secret: SECRET, held});
  assert.equal(known.status, 200);
  const gone = await handleRequest(request('runs.list', {}, signedToken({sub: 'deactivated-account'})), 'https://api.example.test', noEndpoint, undefined, {secret: SECRET, held});
  assert.equal(gone.status, 401);
  assert.deepEqual(read, [ACCOUNT, 'deactivated-account']);
});

test('a list read that fails answers 503, never an unfiltered query', async () => {
  const response = await handleRequest(request('runs.list', {}), 'https://api.example.test', noEndpoint, undefined,
    {secret: SECRET, held: async () => {throw new Error('database unreachable');}});
  assert.equal(response.status, 503);
  assert.deepEqual(await response.json(), {error: 'Authorization unavailable'});
});

test('a list read that rejects with no error object answers 503 too', async () => {
  const response = await handleRequest(request('runs.list', {}), 'https://api.example.test', noEndpoint, undefined,
    {secret: SECRET, held: () => Promise.reject(null)});
  assert.equal(response.status, 503);
});

/** The endpoint call this read replaced was bounded, so a read that never settles must not hold the request either. */
test('a list read that outlasts its deadline answers 503', async () => {
  const response = await handleRequest(request('runs.list', {}), 'https://api.example.test', noEndpoint, undefined,
    {secret: SECRET, held: () => new Promise(() => {}), deadlineMs: 20});
  assert.equal(response.status, 503);
  assert.deepEqual(await response.json(), {error: 'Authorization unavailable'});
});

/** A refused read is diagnosed from Zero's own log: the database's code and the error's name, and nothing of the request. */
test('a failed list read logs the database code and the error name only', async t => {
  const logged = t.mock.method(console, 'error', () => {});
  const denied = Object.assign(new Error(`permission denied for ${TOKEN}`), {name: 'PostgresError', code: '42501'});
  await handleRequest(request('runs.list', {}), 'https://api.example.test', noEndpoint, undefined, {secret: SECRET, held: async () => {throw denied;}});
  assert.deepEqual(logged.mock.calls.map(call => call.arguments), [['permission read failed:', '42501', 'PostgresError']]);
});

/** A group's review counter is matched to the viewer's stored keys through `run_group_keys`, with no endpoint list behind it. */
test('review events open by the group\'s stored keys without publishing candidates, with no call to the endpoint', async () => {
  const response = await handleRequest(request('runGroups.reviewEvents', {groupId: taskId}), 'https://api.example.test', noEndpoint);
  assert.equal(response.status, 200);
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'run_group_review_events');
  requireScalar(ast, 'group_id', '=', taskId);
  requireScalar(requireExists(ast, 'run_group_keys', ['group_id'], ['group_id']), 'key', 'IN', KEYS);
  assert.doesNotMatch(JSON.stringify(ast), /candidate|reviewer|configuration|documents/);
});

/** A task's document is matched to the viewer's stored keys through `task_keys`, with no endpoint answer behind it. */
test('a task document opens by the task\'s stored keys and its supported version, with no call to the endpoint', async () => {
  const response = await handleRequest(request('tasks.display', {taskId}), 'https://api.example.test', noEndpoint);
  assert.equal(response.status, 200);
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'task_display_projections');
  requireScalar(ast, 'task_id', '=', taskId);
  requireScalar(ast, 'projector_version', '=', 1);
  requireScalar(ast, 'state', '=', 'ready');
  requireScalar(requireExists(ast, 'task_keys', ['task_id'], ['task_id']), 'key', 'IN', KEYS);
});

/** A trial's document is matched to the viewer's stored keys through `trial_keys`, with no endpoint answer behind it. */
test('a trial document opens by the trial\'s stored keys and its supported versions, with no call to the endpoint', async () => {
  const response = await handleRequest(request('trials.display', {trialId: taskId}), 'https://api.example.test', noEndpoint);
  assert.equal(response.status, 200);
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'trial_display_projections');
  requireScalar(ast, 'trial_id', '=', taskId);
  requireScalar(ast, 'projector_version', '=', 2);
  requireScalar(ast, 'state', '=', 'ready');
  requireScalar(ast, 'scrub_version', '=', 2);
  requireScalar(ast, 'artifact_path', '=', 'agent/trajectory.json');
  requireScalar(requireExists(ast, 'trial_keys', ['trial_id'], ['trial_id']), 'key', 'IN', KEYS);
  // Credential generations no longer hide ready trial displays (STA-115).
  assert.equal(conjuncts(ast.where).filter(condition => condition.type === 'or').length, 0);
});

test('entity queries no page calls are unknown names, refused before authorization', async () => {
  let calls = 0;
  const fetcher: typeof fetch = async () => {calls++; throw new Error('unexpected authorization');};
  for (const [name, args] of [['tasks.get', {taskId}], ['tasks.viewport', {taskIds: [taskId]}], ['trials.get', {trialId: taskId}],
    ['trials.viewport', {trialIds: [taskId]}], ['jobs.get', {jobId: taskId}], ['runGroups.get', {groupId: taskId}],
    ['runGroups.viewport', {groupIds: [taskId]}]] as const) {
    const response = await handleRequest(request(name, args), 'https://api.example.test', fetcher);
    assert.equal(response.status, 400, name);
  }
  assert.equal(calls, 0);
});

test('client ASTs and unknown query names cannot reach authorization', async () => {
  let calls = 0;
  const fetcher: typeof fetch = async () => {calls++; throw new Error('unexpected authorization');};
  const response = await handleRequest(request('arbitrary.sql', {sql: 'select * from users'}),
    'https://api.example.test', fetcher);
  assert.equal(response.status, 400);
  assert.equal(calls, 0);
  for (const inherited of ['toString', 'constructor', '__proto__', 'hasOwnProperty']) {
    assert.equal((await handleRequest(request(inherited, {}), 'https://api.example.test', fetcher)).status, 400, inherited);
  }
  assert.equal(calls, 0);
  const anonymous = await handleRequest(request('trials.display', {trialId: taskId}, ''), 'https://api.example.test', fetcher);
  assert.equal(anonymous.status, 401);
});

/** A 401 from the permission endpoint ends the request, so no earlier answer is served to an expired session. */
test('expired sessions are rejected instead of returning a previous query', async () => {
  const fetcher: typeof fetch = async () => new Response(null, {status: 401});
  const response = await handleRequest(request('improvementIssues.viewport', {issueIds: [taskId]}), 'https://api.example.test', fetcher);
  assert.equal(response.status, 401);
  assert.deepEqual(await response.json(), {error: 'Unauthorized'});
});

/** An endpoint that allows none of the asked ids leaves the query filtered to no row. */
test('denied resource subsets yield an empty root filter', async () => {
  const response = await handleRequest(request('improvementIssues.viewport', {issueIds: [taskId]}), 'https://api.example.test', authorize([]));
  const result = await response.json();
  requireAuthorization(result.queries[0].ast, 'issue_id', 'improvement_issue', []);
});

test('empty periodic revalidation checks the token and the stored list, with no call to the endpoint', async () => {
  const revalidation = /** Zero's timed request, naming no query. */ (token: string) => new Request('http://localhost/query', {method: 'POST',
    headers: {Authorization: `Bearer ${token}`}, body: JSON.stringify(['transform', []])});
  const response = await handleRequest(revalidation(TOKEN), 'https://api.example.test', noEndpoint);
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), {kind: 'QueryResponse', queries: [], userID: ACCOUNT});
  const expired = await handleRequest(revalidation(signedToken({exp: 1})), 'https://api.example.test', noEndpoint);
  assert.equal(expired.status, 401);
  const emptied = await handleRequest(revalidation(TOKEN), 'https://api.example.test', noEndpoint, undefined, access([]));
  assert.equal(emptied.status, 401);
});

test('malformed resource IDs fail with 400 before authorization', async () => {
  let calls = 0;
  const fetcher: typeof fetch = async () => {calls++; throw new Error('unexpected authorization');};
  const response = await handleRequest(request('trials.display', {trialId: 'invalid-uuid'}), 'https://api.example.test', fetcher);
  assert.equal(response.status, 400);
  assert.equal(calls, 0);
});

test('streaming bodies stop at the byte limit and cancel without authorizing', async () => {
  let chunks = 0;
  let cancelled = false;
  let calls = 0;
  const body = new ReadableStream<Uint8Array>({
    pull(controller) {
      chunks++;
      controller.enqueue(new Uint8Array(65536));
      if (chunks === 20) controller.close();
    },
    cancel() {cancelled = true;},
  }, {highWaterMark: 0});
  const input = new Request('http://localhost/query', {method: 'POST',
    headers: {Authorization: 'Bearer unverified-token'}, body, duplex: 'half'} as RequestInit);
  const response = await handleRequest(input, 'https://api.example.test', async () => {
    calls++;
    throw new Error('oversize request must not authorize');
  });
  assert.equal(response.status, 413);
  assert.equal(cancelled, true);
  assert.ok(chunks <= 5, `read ${chunks} chunks before rejection`);
  assert.equal(calls, 0);
});

const pageId = '00000000-0000-4000-8000-0000000000aa';

/** A stored page's key rows, matched to the viewer's stored keys through `analyze_page_keys` joined on *fields*, with no alternative beside the match. */
function requirePageKeys(ast: QueryAST, fields: string[], keys: string[] = KEYS): QueryAST {
  const held = requireExists(ast, 'analyze_page_keys', fields, fields);
  requireScalar(held, 'key', 'IN', keys);
  assert.equal(conjuncts(ast.where).some(/** An alternative beside the match. */ condition => condition.type === 'or'), false, `${ast.table} opens by nothing else`);
  return held;
}

test('evidence opens by the stored keys of its page version on its board, with no call to the endpoint', /** The part row, key-matched on its board and page version. */ async () => {
  const part = JSON.stringify(['pageEvidence', pageId, taskId]);
  const args = {page: {benchmarkId: taskId, groupId: null, partitionId: null}, pageId, boardId: deniedId, part};
  const response = await handleRequest(request('leaderboards.evidence', args), 'https://api.example.test', noEndpoint);
  assert.equal(response.status, 200);
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'analyze_board_parts');
  requireScalar(ast, 'board_id', '=', deniedId);
  requireScalar(ast, 'part', '=', part);
  requireScalar(requirePageKeys(ast, ['board_id']), 'page_id', '=', pageId);
});

test('an evidence board and page version written in upper case match the lowercase replica ids', /** Upper-case ids in the request, lowercase ids in the query. */ async () => {
  const board = '01234567-89ab-4cde-8fab-0123456789ab';
  const version = 'abcdef00-0000-4000-8000-0000000000aa';
  const page = {benchmarkId: taskId, groupId: null, partitionId: null};
  const part = JSON.stringify(['pageEvidence', version, taskId]);
  const response = await handleRequest(request('leaderboards.evidence', {page, pageId: version.toUpperCase(), boardId: board.toUpperCase(), part}),
    'https://api.example.test', noEndpoint);
  const ast: QueryAST = (await response.json()).queries[0].ast;
  requireScalar(ast, 'board_id', '=', board);
  requireScalar(requirePageKeys(ast, ['board_id']), 'page_id', '=', version);
});

test('an evidence part cannot name another page version or a board document part', async () => {
  const page = {benchmarkId: taskId, groupId: null, partitionId: null};
  for (const part of [JSON.stringify(['pageEvidence', deniedId, taskId]), '["board"]']) {
    const response = await handleRequest(request('leaderboards.evidence', {page, pageId, boardId: deniedId, part}),
      'https://api.example.test', async () => {throw new Error('invalid part must not authorize');});
    assert.equal(response.status, 400);
  }
});

test('each evidence query of a batch is matched on its own page version', /** Two evidence queries in one request, each with its own page id. */ async () => {
  const page = {benchmarkId: taskId, groupId: null, partitionId: null};
  const versions = [pageId, 'abcdef00-0000-4000-8000-0000000000bb'];
  const body = ['transform', versions.map(/** One evidence query per page version. */ (version, i) => ({id: `q${i}`, name: 'leaderboards.evidence',
    args: [{page, pageId: version, boardId: taskId, part: JSON.stringify(['pageEvidence', version, 'row'])}]}))];
  const input = new Request('http://localhost/query', {method: 'POST', headers: {Authorization: `Bearer ${TOKEN}`}, body: JSON.stringify(body)});
  const result = await (await handleRequest(input, 'https://api.example.test', noEndpoint)).json();
  for (const [i, version] of versions.entries()) requireScalar(requirePageKeys(result.queries[i].ast, ['board_id']), 'page_id', '=', version);
});

test('a leaderboard page opens by its stored keys, for any viewer, with no call to the endpoint', /** A benchmark group's page row, key-matched. */ async () => {
  const response = await handleRequest(request('leaderboards.page', {benchmarkId: taskId}), 'https://api.example.test', noEndpoint);
  assert.equal(response.status, 200);
  const ast = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'analyze_group_stats');
  requireScalar(ast, 'benchmark_id', '=', taskId);
  requireScalar(ast, 'group_position', '=', 0);
  requireScalar(ast, 'is_default', '=', true);
  requirePageKeys(ast, ['board_id', 'page_id']);
  assert.doesNotMatch(JSON.stringify(ast), /user_id|sync_read_grants|sync_authorization_epoch/);
});

test('a page selection has one key whatever case its ids were written in', /** The same selection in two cases gives one key. */ () => {
  const upper = {benchmarkId: taskId.toUpperCase(), groupId: deniedId.toUpperCase(), partitionId: 'p'};
  assert.equal(pageKey(upper), pageKey({benchmarkId: taskId, groupId: deniedId, partitionId: 'p'}));
  assert.equal(pageKey({benchmarkId: taskId, groupId: null, partitionId: null}), JSON.stringify([taskId, null, null]));
});

test('a named group and partition filter the page instead of the position and default', async () => {
  const response = await handleRequest(request('leaderboards.page', {benchmarkId: taskId, groupId: deniedId, partitionId: 'sha256:x'}), 'https://api.example.test', noEndpoint);
  const ast = (await response.json()).queries[0].ast;
  requireScalar(ast, 'group_id', '=', deniedId);
  requireScalar(ast, 'partition_id', '=', 'sha256:x');
  requirePageKeys(ast, ['board_id', 'page_id']);
});

test('leaderboard work stays bounded before calling the permission endpoint', async () => {
  let calls = 0;
  const response = await handleRequest(request('leaderboards.page', {benchmarkId: taskId, partitionId: 'x'.repeat(257)}), 'https://api.example.test', async () => {
    calls++;
    throw new Error('an oversized selection must not authorize');
  });
  assert.equal(response.status, 400);
  assert.equal(calls, 0);
});

test('a client that still sends a comparison query is refused before authorization', async () => {
  let calls = 0;
  const response = await handleRequest(request('comparisons.page', {benchmarkId: taskId}), 'https://api.example.test', async () => {
    calls++;
    throw new Error('a retired query must not authorize');
  });
  assert.equal(response.status, 400);
  assert.equal(calls, 0);
});

/** The registry's contract: each kind with a prefix is filtered by the endpoint's list, and no query reads a grant table. */
test('no exported query reads a grant or epoch table, and each kind takes its list from the endpoint', async () => {
  const {queries} = await import('../src/queries.ts');
  const {READ_KINDS} = await import('../src/kinds.ts');
  const {mustGetQuery} = await import('@rocicorp/zero');
  const {handleQueryRequest} = await import('@rocicorp/zero/server');
  const {schema} = await import('../src/schema.ts');
  assert.doesNotMatch(JSON.stringify(schema.tables), /sync_read_grants|sync_authorization_epoch|comparison_reads/);
  for (const row of READ_KINDS.filter(candidate => candidate.prefix)) {
    const single = ({analyses: ['analyses.files', 'analysisId']} as Record<string, [string, string] | undefined>)[row.prefix!];
    const name = single ? single[0] : `${row.prefix}.viewport`;
    const args = single ? {[single[1]]: taskId} : {[row.ids!.at(-1)!]: [taskId, deniedId]};
    const result = await handleQueryRequest({schema, userID: 'u', query: new URLSearchParams(), body: ['transform', [{id: 'q', name, args: [args]}]],
      handler: (queryName, queryArgs) => mustGetQuery(queries, queryName).fn({args: queryArgs, ctx: {userId: 'u', [row.context]: [deniedId]}})});
    requireScalar((result as unknown as {queries: {ast: QueryAST}[]}).queries[0].ast, ({improvement_issue: 'issue_id', analysis: 'analysis_id'} as Record<string, string | undefined>)[row.kind] ?? `${row.kind}_id`, 'IN', [deniedId]);
  }
});

test('analysis files require the read grant, and evidence rows its evidence grant', async () => {
  const response = await handleRequest(request('analyses.files', {analysisId: taskId, after: 'SUMMARY.md'}),
    'https://api.example.test', authorize([{kind: 'analysis', id: taskId}]));
  assert.equal(response.status, 200);
  const ast: QueryAST & {limit?: number; start?: unknown; orderBy?: unknown} = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'analysis_files');
  requireScalar(ast, 'analysis_id', '=', taskId);
  requireAuthorization(ast, 'analysis_id', 'analysis');
  const evidence = conjuncts(ast.where).find(condition => condition.type === 'or');
  assert.ok(evidence, 'files must be narrative or evidence the viewer may read');
  requireScalar({table: ast.table, where: {type: 'and', conditions: evidence.conditions}}, 'narrative', '=', true);
  const guarded: QueryAST = {table: ast.table, where: {type: 'and', conditions: evidence.conditions!.filter(condition => condition.type === 'simple' && condition.left?.name === 'analysis_id')}};
  requireScalar(guarded, 'analysis_id', 'IN', []);
  assert.deepEqual(ast.orderBy, [['path', 'asc']]);
  assert.deepEqual(ast.start, {row: {analysis_id: taskId, path: 'SUMMARY.md'}, exclusive: true});
  assert.equal(ast.limit, 1000);
});

test('an evidence grant from the bridge admits evidence rows', async () => {
  const response = await handleRequest(request('analyses.files', {analysisId: taskId}), 'https://api.example.test',
    authorize([{kind: 'analysis', id: taskId}, {kind: 'analysis_evidence', id: taskId}]));
  const ast: QueryAST = (await response.json()).queries[0].ast;
  const evidence = conjuncts(ast.where).find(condition => condition.type === 'or')!;
  const guard = evidence.conditions!.find(condition => condition.type === 'simple' && condition.left?.name === 'analysis_id')!;
  requireScalar({table: ast.table, where: guard}, 'analysis_id', 'IN', [taskId]);
});

test('a client evaluating without the server lists keeps the rows the server synced', async () => {
  // Found end to end (2026-10-21): the client ran the query with an empty evidence
  // list and hid metrics.json from its owner although zero-cache had synced it.
  const {mustGetQuery} = await import('@rocicorp/zero');
  const {handleQueryRequest} = await import('@rocicorp/zero/server');
  const {queries} = await import('../src/queries.ts');
  const {schema} = await import('../src/schema.ts');
  const result = await handleQueryRequest({schema, userID: 'verified-account', query: new URLSearchParams(),
    body: ['transform', [{id: 'q1', name: 'analyses.files', args: [{analysisId: taskId}]}]],
    handler: (name, args) => mustGetQuery(queries, name).fn({args, ctx: {userId: 'verified-account'}})});
  const ast = (result as unknown as {queries: {ast: QueryAST}[]}).queries[0].ast;
  const evidence = conjuncts(ast.where).find(condition => condition.type === 'or')!;
  const guard = evidence.conditions!.find(condition => condition.type === 'simple' && condition.left?.name === 'analysis_id')!;
  requireScalar({table: ast.table, where: guard}, 'analysis_id', 'IN', [taskId]);
});

test('the next kind is one registry row: the handler forwards its ids and fills its list with no other edit', async () => {
  const {defineQueries, defineQuery} = await import('@rocicorp/zero');
  const {z} = await import('zod');
  const {zql} = await import('../src/schema.ts');
  const {READ_KINDS} = await import('../src/kinds.ts');
  const {queries} = await import('../src/queries.ts');
  const widgets = defineQueries({widgets: {get: defineQuery(z.object({widgetId: z.uuid()}), ({args, ctx}) =>
    zql.taskDisplay.where('taskId', args.widgetId).where('taskId', 'IN', (ctx as unknown as {allowedWidgets: string[]}).allowedWidgets))}});
  const kinds = [...READ_KINDS, {kind: 'widget', prefix: 'widgets', ids: ['widgetId'], context: 'allowedWidgets'}];
  const response = await handleRequest(request('widgets.get', {widgetId: taskId}), 'https://api.example.test', async (_url, init) => {
    assert.deepEqual(JSON.parse(String(init?.body)).resources, [{kind: 'widget', id: taskId}]);
    return Response.json({user_id: 'verified-account', allowed: [{kind: 'widget', id: taskId}], pages: []});
  }, {queries: {...queries, ...widgets} as typeof queries, kinds});
  assert.equal(response.status, 200);
  requireScalar((await response.json()).queries[0].ast, 'task_id', 'IN', [taskId]);
});

/** A board's parts are matched to the viewer's stored keys through `analyze_board_keys`, with no endpoint answer behind them. */
test('board parts open by the board\'s stored keys and nothing else, never its evidence parts, with no call to the endpoint', async () => {
  const response = await handleRequest(request('analyzeBoards.parts', {boardId: taskId}), 'https://api.example.test', noEndpoint);
  assert.equal(response.status, 200);
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'analyze_board_parts');
  requireScalar(ast, 'board_id', '=', taskId);
  requireScalar(ast, 'part', 'NOT LIKE', '["pageEvidence"%');
  requireScalar(requireExists(ast, 'analyze_board_keys', ['board_id'], ['board_id']), 'key', 'IN', KEYS);
  assert.equal(conjuncts(ast.where).some(condition => condition.type === 'or'), false, 'a board opens by nothing else');
  const malformed = await handleRequest(request('analyzeBoards.parts', {boardId: 'not-a-board'}), 'https://api.example.test', noEndpoint);
  assert.equal(malformed.status, 400);
});

test('issue rows take the endpoint\'s list, and a denied issue selects nothing', async () => {
  const response = await handleRequest(request('improvementIssues.viewport', {issueIds: [taskId, deniedId]}), 'https://api.example.test',
    authorize([{kind: 'improvement_issue', id: taskId}]));
  assert.equal(response.status, 200);
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'improvement_issues');
  requireAuthorization(ast, 'issue_id', 'improvement_issue');
});

for (const [query, owner, table] of [['leaderboards.modelPage', 'benchmark', 'analyze_model_stats'], ['leaderboards.datasetModelPage', 'dataset', 'analyze_dataset_model_stats']] as const) {
  test(`${query} reads its ${owner} setup's stored page by the page's stored keys, with no call to the endpoint`, /** The setup's row in its owner kind's table, key-matched. */ async () => {
    const response = await handleRequest(request(query, {settingsId: taskId}), 'https://api.example.test', noEndpoint);
    assert.equal(response.status, 200);
    const ast: QueryAST = (await response.json()).queries[0].ast;
    assert.equal(ast.table, table);
    requireScalar(ast, 'settings_id', '=', taskId);
    requirePageKeys(ast, ['board_id', 'page_id']);
  });
}

/** Both source queries filter their own table by the source and join `run_group_keys` on the viewer's stored keys. */
test('a source list and its id list open by the groups\' stored keys, with no call to the endpoint', async () => {
  const datasetId = '00000000-0000-4000-8000-0000000000aa';
  for (const [name, table] of [['runGroups.forSource', 'run_group_summaries'], ['runGroups.idsForSource', 'run_groups']] as const) {
    const response = await handleRequest(request(name, {datasetId}), 'https://api.example.test', noEndpoint);
    assert.equal(response.status, 200);
    const ast: QueryAST = (await response.json()).queries[0].ast;
    assert.equal(ast.table, table);
    requireScalar(ast, 'dataset_id', '=', datasetId);
    requireScalar(requireExists(ast, 'run_group_keys', ['group_id'], ['group_id']), 'key', 'IN', KEYS);
    assert.equal(conjuncts(ast.where).some(condition => condition.type === 'or'), false, `${name} opens by nothing else`);
  }
});

/** A share or the operator audience opens another person's group, so the own list matches the submitter's key alone. */
test('an own list opens only by the viewer\'s own key, whatever else the stored list holds', async () => {
  const customBenchmarkId = '00000000-0000-4000-8000-0000000000bb';
  const keys = [...KEYS, 'audience:evidence', `bench:${customBenchmarkId}`, 'user:someone-else'];
  const response = await handleRequest(request('runGroups.ownForSource', {customBenchmarkId}), 'https://api.example.test', noEndpoint, undefined, access(keys));
  assert.equal(response.status, 200);
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'run_group_summaries');
  requireScalar(ast, 'custom_benchmark_id', '=', customBenchmarkId);
  requireScalar(requireExists(ast, 'run_group_keys', ['group_id'], ['group_id']), 'key', 'IN', [`user:${ACCOUNT}`]);
});

/** The owner's own rows are the token's account: no argument names another, and no stored key opens them. */
test('the profile, keys and repositories open by the token subject alone, with no call to the endpoint', async () => {
  const {asts} = await runsAsts([{name: 'viewer.profile', args: {}}, {name: 'apiKeys.own', args: {}}, {name: 'repoSources.own', args: {}}]);
  for (const [ast, column] of [[asts[0], 'user_id'], [asts[1], 'user_id'], [asts[2], 'owner_id']] as const) {
    requireScalar(ast, column, '=', ACCOUNT);
    assert.equal(keyTests(ast, 'IN').length, 0, `${ast.table} opens by no stored key`);
  }
  assert.equal(asts[2].related?.find(related => related.subquery.table === 'repo_benchmarks') !== undefined, true, 'the repository links follow their own source');
  assert.equal(asts[2].limit, undefined, 'the repository list carries no limit');
});

test('a dataset page, named by its dataset and group, opens by its stored keys, with no call to the endpoint', /** A dataset group's page row, key-matched. */ async () => {
  const response = await handleRequest(request('leaderboards.datasetPage', {datasetId: taskId, groupId: deniedId}), 'https://api.example.test', noEndpoint);
  assert.equal(response.status, 200);
  const ast = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'analyze_dataset_stats');
  requireScalar(ast, 'dataset_id', '=', taskId);
  requireScalar(ast, 'group_id', '=', deniedId);
  requirePageKeys(ast, ['board_id', 'page_id']);
});

test('a dataset page without its group is refused before authorization', async () => {
  const response = await handleRequest(request('leaderboards.datasetPage', {datasetId: taskId}), 'https://api.example.test',
    async () => assert.fail('authorization must not be called'));
  assert.equal(response.status, 400);
});

test('a source list naming both sources, or neither, is refused before authorization', async () => {
  for (const args of [{}, {datasetId: taskId, customBenchmarkId: taskId}]) {
    const response = await handleRequest(request('runGroups.forSource', args), 'https://api.example.test',
      async () => assert.fail('authorization must not be called'));
    assert.equal(response.status, 400);
  }
});

const benchmarkId = '00000000-0000-4000-8000-0000000000b1';
const runCursor = {jobId: deniedId, submittedAt: 5, statusRank: 1, hasReward: true, bestReward: 0.5};
type RunAST = QueryAST & {orderBy?: [string, string][]; limit?: number; start?: {row: Record<string, unknown>; exclusive: boolean};
  related?: {subquery: QueryAST}[]};

/** Transform queries the stored list answers, as Zero posts them for a viewer holding *keys* (or *viewer*); any endpoint call fails the test. */
async function runsAsts(asked: {name: string; args: unknown}[], keys: string[] = KEYS, viewer = access(keys)) {
  const response = await handleRequest(new Request('http://localhost/query', {method: 'POST', headers: {Authorization: `Bearer ${TOKEN}`},
    body: JSON.stringify(['transform', asked.map(({name, args}, i) => ({id: `q${i}`, name, args: [args]}))])}), 'https://api.example.test',
  noEndpoint, undefined, viewer);
  assert.equal(response.status, 200);
  return {asts: (await response.json()).queries.map((query: {ast: RunAST}) => query.ast) as RunAST[]};
}

const KEY_TABLES = ['run_list_keys', 'run_group_keys', 'task_keys', 'trial_keys', 'analyze_board_keys', 'analyze_page_keys', 'campaign_keys'];
/** The test on `key` inside a key table's EXISTS, beside whatever else names its row (an evidence part's page version). */
const keyTest = (condition: Predicate): Predicate | undefined => conjuncts(condition.related?.subquery.where).find(inner => inner.left?.name === 'key');
/** A query's EXISTS conjuncts on the stored keys whose key test is *op*: `=` narrows to one key, `IN` opens to the viewer's. */
const keyTests = (ast: QueryAST, op: string): Predicate[] => conjuncts(ast.where).filter(condition => condition.type === 'correlatedSubquery'
  && KEY_TABLES.includes(condition.related?.subquery.table ?? '') && keyTest(condition)?.op === op);
/** The key values a runs query requires one by one (dataset, benchmark, agent), each its own EXISTS on the keys. */
const requiredKeys = (ast: QueryAST): unknown[] => keyTests(ast, '=').map(condition => keyTest(condition)!.right?.value);

/** Require the one conjunct that opens a row: a stored key of its job among the viewer's, with no alternative beside it. */
function requireOpenTo(ast: QueryAST, keys: string[]): void {
  const opening = keyTests(ast, 'IN');
  assert.equal(opening.length, 1, `${ast.table} opens by one key match`);
  assert.deepEqual(opening[0].related!.correlation, {parentField: ['job_id'], childField: ['job_id']});
  requireScalar(opening[0].related!.subquery, 'key', 'IN', keys);
  assert.equal(conjuncts(ast.where).some(condition => condition.type === 'or'), false, `${ast.table} opens by nothing else`);
}

const everyRunsQuery = [{name: 'runs.list', args: {}}, {name: 'runs.active', args: {}}, {name: 'runs.byIds', args: {jobIds: [taskId]}},
  {name: 'runs.byFamily', args: {family: 'acme/sort'}}];
const everyGroupQuery = [{name: 'runGroups.reviewEvents', args: {groupId: taskId}}, {name: 'runGroups.forSource', args: {datasetId: taskId}},
  {name: 'runGroups.idsForSource', args: {customBenchmarkId: benchmarkId}}, {name: 'runGroups.ownForSource', args: {customBenchmarkId: benchmarkId}}];

/** The stored list is the whole grant: no runs query opens a row by anything else. */
test('a runs query is open to the viewer\'s stored keys and nothing else', async () => {
  const keys = ['audience:public', `user:${ACCOUNT}`, `bench:${benchmarkId}`];
  const {asts} = await runsAsts(everyRunsQuery, keys);
  for (const ast of asts) {
    assert.equal(ast.table, 'run_list_rows');
    requireOpenTo(ast, keys);
  }
});

/** The list is read for every transform, so a transform that kept an earlier one's keys would leave a revoked share readable. */
test('a key taken from the stored list between two transforms is gone from the second, for every keyed query', async () => {
  const asked = [...everyRunsQuery, {name: 'jobs.viewport', args: {jobIds: [taskId]}}, ...everyGroupQuery, {name: 'tasks.display', args: {taskId}},
    {name: 'trials.display', args: {trialId: taskId}}, {name: 'analyzeBoards.parts', args: {boardId: taskId}}, {name: 'viewer.generation', args: {}},
    {name: 'viewer.profile', args: {}}, {name: 'apiKeys.own', args: {}}, {name: 'repoSources.own', args: {}},
    {name: 'leaderboards.page', args: {benchmarkId}}, {name: 'leaderboards.datasetPage', args: {datasetId: taskId, groupId: deniedId}},
    {name: 'leaderboards.modelPage', args: {settingsId: taskId}}, {name: 'leaderboards.datasetModelPage', args: {settingsId: taskId}},
    {name: 'leaderboards.evidence', args: {page: {benchmarkId, groupId: null, partitionId: null}, pageId, boardId: taskId, part: JSON.stringify(['pageEvidence', pageId, 'row'])}},
    {name: 'campaigns.get', args: {campaignId: taskId}}, {name: 'campaigns.viewport', args: {campaignIds: [taskId, deniedId]}},
    {name: 'campaigns.tasks', args: {campaignId: taskId}}, {name: 'people.names', args: {userIds: [ACCOUNT]}}];
  assert.deepEqual(asked.map(query => query.name).sort(), Object.keys(KEYED_QUERIES).sort());
  // The own list opens by the viewer's own key alone, which no share moves; the viewer's counter,
  // profile, keys and repositories, and the account names, open by no key.
  const noKeys = ['viewer.generation', 'viewer.profile', 'apiKeys.own', 'repoSources.own', 'people.names'];
  const expected = /** The keys each query opens to while the stored list is *held*. */ (held: string[]) =>
    asked.map(query => noKeys.includes(query.name) ? [] : [query.name === 'runGroups.ownForSource' ? [`user:${ACCOUNT}`] : held]);
  const kept = ['audience:public', `user:${ACCOUNT}`];
  let stored = [...kept, `bench:${benchmarkId}`];
  const viewer = {secret: SECRET, held: /** The list as it is stored when a transform reads it. */ async () => stored};
  const opened = /** The keys each keyed query opens its rows to, in one transform. */ async () =>
    (await runsAsts(asked, undefined, viewer)).asts.map(ast => keyTests(ast, 'IN').map(condition => keyTest(condition)!.right?.value));
  assert.deepEqual(await opened(), expected(stored));
  stored = kept;
  assert.deepEqual(await opened(), expected(kept));
});

/** Every `run_list_parts` subquery a runs query attaches. */
const attachedParts = (ast: QueryAST & {related?: {subquery: QueryAST}[]}): QueryAST[] =>
  (ast.related ?? []).map(related => related.subquery).filter(subquery => subquery.table === 'run_list_parts');
/** The attached parts subquery that keeps only rows whose *flag* column is true. */
const partsGatedBy = (attached: QueryAST[], flag: string): QueryAST | undefined => attached.find(parts => conjuncts(parts.where).some(condition =>
  isDeepStrictEqual(condition, {type: 'simple', op: '=', left: {type: 'column', name: flag}, right: {type: 'literal', value: true}})));

/** A preference part carries the key of the audience it was built for, so it attaches under the same list. */
test('a run\'s preference parts attach under the viewer\'s stored keys alone', async () => {
  const keys = ['audience:public', `user:${ACCOUNT}`];
  const {asts} = await runsAsts(everyRunsQuery, keys);
  for (const ast of asts) {
    const attached = attachedParts(ast);
    assert.ok(partsGatedBy(attached, 'has_preference'), `${ast.table} must attach its preference parts`);
    for (const parts of attached) requireScalar(parts, 'key', 'IN', keys);
  }
});

/** An outcome part carries the key of the readers its trials are restricted to, so a family's runs attach it under the same list. */
test('a family\'s outcome parts attach under the viewer\'s stored keys alone', async () => {
  const keys = ['audience:public', `user:${ACCOUNT}`];
  const {asts: [ast]} = await runsAsts([{name: 'runs.byFamily', args: {family: 'acme/sort'}}], keys);
  const outcomes = partsGatedBy(attachedParts(ast), 'has_outcomes');
  assert.ok(outcomes, 'runs.byFamily must attach its outcome parts');
  requireScalar(outcomes, 'key', 'IN', keys);
});

/** The acceptance target of STA-71: a page's runs and jobs queries cost no call to Python. */
test('a batch of runs and jobs queries makes no endpoint call', async () => {
  const {asts} = await runsAsts([{name: 'runs.list', args: {scope: {customBenchmarkId: benchmarkId}}},
    {name: 'runs.active', args: {scope: {customBenchmarkId: benchmarkId.toUpperCase()}}}, {name: 'runs.byIds', args: {jobIds: [taskId]}},
    {name: 'jobs.viewport', args: {jobIds: [taskId]}}]);
  assert.deepEqual(asts.map(ast => ast.table), ['run_list_rows', 'run_list_rows', 'run_list_rows', 'job_submissions']);
});

/** The acceptance target of STA-72: a page's run group queries cost no call to Python. */
test('a batch of run group queries makes no endpoint call', async () => {
  const {asts} = await runsAsts(everyGroupQuery);
  assert.deepEqual(asts.map(ast => ast.table), ['run_group_review_events', 'run_group_summaries', 'run_groups', 'run_group_summaries']);
});

/** The row a tab watches to learn its list changed: the token's own account, whatever a client asks for. */
test('the viewer generation query reads the signed-in account\'s own counter row and makes no endpoint call', async () => {
  const {asts} = await runsAsts([{name: 'viewer.generation', args: {}}]);
  assert.equal(asts.length, 1);
  assert.equal(asts[0].table, 'users');
  assert.deepEqual(conjuncts(asts[0].where).map(condition => [condition.left?.name, condition.op, condition.right?.value]), [['user_id', '=', ACCOUNT]]);
  assert.equal(asts[0].limit, 1);
  const named = await handleRequest(new Request('http://localhost/query', {method: 'POST', headers: {Authorization: `Bearer ${TOKEN}`},
    body: JSON.stringify(['transform', [{id: 'q0', name: 'viewer.generation', args: [{userId: 'someone-else'}]}]])}), 'https://api.example.test',
  noEndpoint, undefined, access(KEYS));
  assert.equal(named.status, 400);
});

/** Any signed-in account may read any account's name and role, as `GET /identity/names` answers (2026-10-07). */
test('the person names query reads the asked account ids for any signed-in account, and for no one else', async () => {
  // An id is whatever text the identity provider gave, and no count of them is refused.
  const asked = ['dev-admin', 'user_01J8ZK', ...Array.from({length: 101}, /** One made-up account id. */ (_, i) => `account-${i}`)];
  const {asts} = await runsAsts([{name: 'people.names', args: {userIds: asked}}], ['audience:public']);
  assert.equal(asts.length, 1);
  assert.equal(asts[0].table, 'users');
  assert.deepEqual(conjuncts(asts[0].where).map(/** One filter as name, operator and value. */ condition => [condition.left?.name, condition.op, condition.right?.value]), [['user_id', 'IN', asked]]);
  const ask = /** The status of one names request with *args*, by *viewer* holding *token*. */ async (args: unknown, token = TOKEN, viewer = access()) =>
    (await handleRequest(request('people.names', args, token), 'https://api.example.test', noEndpoint, undefined, viewer)).status;
  for (const args of [{}, {userIds: []}, {userIds: ['']}, {userIds: [7]}, {userIds: 'dev-admin'}, {userIds: ['dev-admin'], role: 'admin'}]) {
    assert.equal(await ask(args), 400, JSON.stringify(args));
  }
  // A visitor with no token, and a deactivated account, whose stored list is empty.
  assert.equal(await ask({userIds: ['dev-admin']}, ''), 401);
  assert.equal(await ask({userIds: ['dev-admin']}, TOKEN, access([])), 401);
});

/** A kind not yet moved still asks the endpoint, which is told nothing about the runs beside it. */
test('a batch mixing runs with an endpoint kind asks the endpoint for that kind alone, and the runs keep their keys', async () => {
  const calls: unknown[] = [];
  const response = await handleRequest(new Request('http://localhost/query', {method: 'POST', headers: {Authorization: `Bearer ${TOKEN}`},
    body: JSON.stringify(['transform', [{id: 'q0', name: 'runs.list', args: [{}]}, {id: 'q1', name: 'improvementIssues.viewport', args: [{issueIds: [taskId]}]}]])}),
  'https://api.example.test', async (_input, init) => {
    calls.push(JSON.parse(String(init?.body)));
    return Response.json({user_id: ACCOUNT, allowed: [{kind: 'improvement_issue', id: taskId}], pages: []});
  });
  assert.equal(response.status, 200);
  assert.deepEqual(calls, [{resources: [{kind: 'improvement_issue', id: taskId}]}]);
  const [runs, issues] = (await response.json()).queries.map((query: {ast: QueryAST}) => query.ast);
  requireOpenTo(runs, KEYS);
  requireAuthorization(issues, 'issue_id', 'improvement_issue');
});

/** A scope narrows within what the viewer's keys open; it is no grant, so naming a benchmark widens nothing. */
test('a custom benchmark or dataset scope narrows by its own key inside the viewer\'s keys', async () => {
  const scope = {customBenchmarkId: benchmarkId, grouped: false, taskId: deniedId};
  // The benchmark's own key for a viewer whose list opens it or an operator, else the key only a published benchmark's runs hold.
  for (const [held, key] of [[[`bench:${benchmarkId}`], `cb:${benchmarkId}`], [[`bench_owner:${benchmarkId}`], `cb:${benchmarkId}`],
    [['audience:evidence'], `cb:${benchmarkId}`], [[], `cb:open:${benchmarkId}`], [[`bench:${deniedId}`, 'bench:open'], `cb:open:${benchmarkId}`]] as const) {
    const keys = ['audience:public', ...held];
    const {asts} = await runsAsts([{name: 'runs.list', args: {scope}}, {name: 'runs.active', args: {scope}}], keys);
    for (const ast of asts) {
      assert.deepEqual(requiredKeys(ast), [key], `holding ${held.join(', ') || 'no benchmark key'}`);
      requireOpenTo(ast, keys);
      requireScalar(ast, 'task_id', '=', deniedId);
      requireScalar(ast, 'grouped', '=', false);
    }
  }
  const {asts: [dataset]} = await runsAsts([{name: 'runs.list', args: {scope: {datasetId: taskId}}}]);
  assert.deepEqual(requiredKeys(dataset), [`dataset:${taskId}`]);
  requireOpenTo(dataset, KEYS);
});

/** The client holds no keys, so its own evaluation must not drop rows the server already authorized. */
test('a client evaluating without the server keys keeps the rows the server synced', async () => {
  const {mustGetQuery} = await import('@rocicorp/zero');
  const {handleQueryRequest} = await import('@rocicorp/zero/server');
  const {schema} = await import('../src/schema.ts');
  const result = await handleQueryRequest({schema, userID: 'verified-account', query: new URLSearchParams(),
    body: ['transform', [{id: 'q1', name: 'runs.list', args: [{scope: {customBenchmarkId: benchmarkId}}]},
      {id: 'q2', name: 'jobs.viewport', args: [{jobIds: [taskId]}]}, {id: 'q3', name: 'runGroups.forSource', args: [{datasetId: taskId}]},
      {id: 'q4', name: 'analyzeBoards.parts', args: [{boardId: taskId}]}]],
    handler: (name, args) => mustGetQuery(queries, name).fn({args, ctx: {userId: 'verified-account'}})});
  const [ast, jobs, groups, board] = (result as unknown as {queries: {ast: QueryAST}[]}).queries.map(query => query.ast);
  // No viewer keys, so the one key test left is the scope's, under either key the server may have synced the row by.
  assert.deepEqual(keyTests(ast, 'IN').map(condition => condition.related!.subquery.where!.right?.value), [[`cb:${benchmarkId}`, `cb:open:${benchmarkId}`]]);
  assert.deepEqual(requiredKeys(ast), []);
  assert.deepEqual(keyTests(jobs, 'IN'), []);
  assert.deepEqual(keyTests(groups, 'IN'), []);
  assert.deepEqual(keyTests(board, 'IN'), []);
});

/** Filter parity with `GET /runs`, so a page reads the same runs over either path. */
test('a runs list takes each filter REST takes, and hides purged runs unless asked', async () => {
  const {asts} = await runsAsts([{name: 'runs.list', args: {statuses: ['failed', 'running'], since: 1000, submittedBy: 'someone', agent: 'codex', gradedOnly: true}},
    {name: 'runs.list', args: {includePurged: true}}, {name: 'runs.list', args: {}}]);
  const [filtered, withPurged, plain] = asts;
  requireScalar(filtered, 'status', 'IN', ['failed', 'running']);
  requireScalar(filtered, 'submitted_at', '>=', 1000);
  requireScalar(filtered, 'submitted_by', '=', 'someone');
  requireScalar(filtered, 'graded', '=', true);
  requireScalar(filtered, 'purged', '=', false);
  assert.deepEqual(requiredKeys(filtered), ['agent:codex']);
  assert.equal(conjuncts(withPurged.where).some(condition => condition.left?.name === 'purged'), false);
  assert.equal(conjuncts(plain.where).some(condition => condition.left?.name === 'graded'), false);
});

/** Order parity with REST, and a total order, so cursor pages neither skip nor repeat a run. */
test('a runs page is in REST\'s order on stored columns, ends in the job id, and starts after its cursor', async () => {
  for (const [sort, order, expected] of [
    ['submittedAt', 'desc', [['submitted_at', 'desc']]], ['status', 'asc', [['status_rank', 'asc']]],
    ['reward', 'desc', [['has_reward', 'desc'], ['best_reward', 'desc']]], ['reward', 'asc', [['has_reward', 'desc'], ['best_reward', 'asc']]]] as const) {
    const {asts: [first, next]} = await runsAsts([{name: 'runs.list', args: {sort, order}}, {name: 'runs.list', args: {sort, order, start: runCursor}}]);
    assert.deepEqual(first.orderBy, [...expected, ['job_id', 'desc']]);
    assert.equal(first.limit, 51);
    assert.equal(first.start, undefined);
    assert.deepEqual(next.start, {row: {job_id: deniedId, submitted_at: 5, status_rank: 1, has_reward: true, best_reward: 0.5}, exclusive: true});
  }
});

/** The in-flight strip shows every live run, so it takes no page size. */
test('the runs in flight are every pending or running run, newest first, with no limit', async () => {
  const {asts: [active]} = await runsAsts([{name: 'runs.active', args: {submittedBy: 'someone'}}]);
  requireScalar(active, 'status', 'IN', ['pending', 'running']);
  requireScalar(active, 'purged', '=', false);
  requireScalar(active, 'submitted_by', '=', 'someone');
  assert.deepEqual(active.orderBy, [['submitted_at', 'desc'], ['job_id', 'desc']]);
  assert.equal(active.limit, undefined);
});

/** Code rule 12: no cap without a recorded incident, so no id or value a caller names is cut. */
test('runs queries hold no size bound of their own: every id and every value a caller names is read', async () => {
  const {asts: [byIds, listed]} = await runsAsts([{name: 'runs.byIds', args: {jobIds: Array.from({length: 150}, () => taskId)}},
    {name: 'runs.list', args: {submittedBy: 's'.repeat(300), agent: 'a'.repeat(300)}}]);
  assert.equal(byIds.limit, undefined);
  assert.deepEqual(requiredKeys(listed), [`agent:${'a'.repeat(300)}`]);
  requireScalar(listed, 'submitted_by', '=', 's'.repeat(300));
});

/** A malformed query never reaches the endpoint, so it can neither widen a grant nor spend a call. */
test('runs queries outside the expected shape are refused before authorization', async () => {
  const bad: [string, unknown][] = [['runs.list', {sort: 'name'}], ['runs.list', {scope: {datasetId: 'x'}}], ['runs.list', {unknown: 1}],
    ['runs.list', {scope: {datasetId: taskId, customBenchmarkId: deniedId}}], ['runs.active', {scope: {datasetId: taskId, customBenchmarkId: deniedId}}],
    ['runs.list', {start: {jobId: taskId}}], ['runs.list', {statuses: []}], ['runs.active', {scope: {family: 'org/name'}}],
    ['runs.list', {scope: {family: 'org/name'}}],
    ['runs.byIds', {jobIds: []}], ['runs.byIds', {jobIds: ['x']}], ['jobs.viewport', {jobIds: []}], ['jobs.viewport', {jobIds: ['x']}]];
  for (const [name, args] of bad) {
    const response = await handleRequest(request(name, args), 'https://api.example.test', async () => assert.fail('authorization must not be called'));
    assert.equal(response.status, 400, `${name} ${JSON.stringify(args)}`);
  }
});

/** A fetch that fails the test if anything calls it. */
const noCall: typeof fetch = async () => assert.fail('a signed-out request must never reach the API');
const SIGNED_OUT = '';

/** Every private query name, read from the tree itself so a new one is covered at once. */
function privateNames(): string[] {
  return Object.entries(queries).filter(([key]) => key !== '~').flatMap(([namespace, entries]) =>
    Object.keys(entries).filter(key => key !== '~').map(key => `${namespace}.${key}`));
}

const listing = '11111111-1111-4111-8111-111111111111';

/** The answer Zero gets for a signed-out request. */
async function publicAnswer(name: string, args?: unknown): Promise<{queries: {ast: QueryAST}[]; userID?: unknown}> {
  const body = ['transform', [{id: 'q1', name, args: args === undefined ? [] : [args]}]];
  const response = await handleRequest(new Request('http://localhost/query', {method: 'POST', body: JSON.stringify(body)}), 'http://authorize', noCall);
  assert.equal(response.status, 200);
  return await response.json() as {queries: {ast: QueryAST}[]; userID?: unknown};
}

/** The transformed query Zero would run for a signed-out request. */
async function publicAst(name: string, args?: unknown): Promise<QueryAST> {
  return (await publicAnswer(name, args)).queries[0].ast;
}

test('a signed-out request reads every listing\'s card and nothing else', async () => {
  const ast = await publicAst('publicBenchmark.cards');
  assert.equal(ast.table, 'public_benchmark_parts');
  requireScalar(ast, 'part', '=', 'card');
});

test('a signed-out request reads one listing\'s page and no runs', async () => {
  const ast = await publicAst('publicBenchmark.page', {listing});
  assert.equal(ast.table, 'public_benchmark_parts');
  requireScalar(ast, 'listing_id', '=', listing);
  requireScalar(ast, 'part', 'NOT LIKE', 'runs:%');
  requireScalar(ast, 'part', 'NOT LIKE', 'bytask:%');
});

test('a signed-out request reads one measure\'s per-task part and its chunks of one listing', async () => {
  const ast = await publicAst('publicBenchmark.bytask', {listing, measure: 'cost_usd'});
  assert.equal(ast.table, 'public_benchmark_parts');
  requireScalar(ast, 'listing_id', '=', listing);
  const or = conjuncts(ast.where).find(condition => condition.type === 'or');
  assert.ok(or);
  assert.equal(or.conditions?.length, 2);
  const detached: QueryAST = {table: ast.table, where: {type: 'and', conditions: or.conditions}};
  requireScalar(detached, 'part', '=', 'bytask:cost_usd');
  requireScalar(detached, 'part', 'LIKE', String.raw`bytask:cost\_usd:%`);
});

/** The exact-name and chunk-name literals the per-task query compares `part` against for *measure*. */
async function bytaskLiterals(measure: string): Promise<{exact: string; like: string}> {
  const ast = await publicAst('publicBenchmark.bytask', {listing, measure});
  const or = conjuncts(ast.where).find(each => each.type === 'or');
  assert.ok(or?.conditions);
  const branches = or.conditions.map(/** The literal each branch compares. */ each => {
    assert.ok(each.type === 'simple' && each.left?.type === 'column' && each.left.name === 'part' && each.right?.type === 'literal');
    return {op: each.op!, value: each.right!.value as string};
  });
  const exact = branches.find(each => each.op === '=')?.value;
  const like = branches.find(each => each.op === 'LIKE')?.value;
  assert.ok(exact && like, 'the query compares the unchunked name and its chunks');
  return {exact: exact!, like: like!};
}

/** Whether *part* matches the per-task query's pattern for *measure*, as the query server's SQLite replica runs it. */
async function bytaskMatches(measure: string, part: string): Promise<boolean> {
  const {exact, like} = await bytaskLiterals(measure);
  if (part === exact) return true;
  // The query server's SQL for a LIKE condition: `zqlite`'s query builder adds this ESCAPE clause.
  const row = new DatabaseSync(':memory:').prepare(String.raw`SELECT ? LIKE ? ESCAPE '\' AS hit`).get(part, like);
  return row?.hit === 1;
}

test('a measure\'s per-task pattern matches its own name and chunks and nothing else, its underscores literal', async () => {
  for (const part of ['bytask:cost_usd', 'bytask:cost_usd:0', 'bytask:cost_usd:12']) assert.equal(await bytaskMatches('cost_usd', part), true, part);
  for (const part of ['bytask:costXusd:0', 'bytask:cost_usd_x:0', 'bytask:cost:0', 'tasks:0', 'runs:0', 'measures']) {
    assert.equal(await bytaskMatches('cost_usd', part), false, part);
  }
  assert.equal(await bytaskMatches('_', 'bytask:a:0'), false, 'an underscore measure is no wildcard');
  assert.equal(await bytaskMatches('_', 'bytask:_:0'), true);
  assert.equal(await bytaskMatches('_', 'bytask:_'), true, 'the unchunked underscore name');
});

test('a per-task measure outside the expected shape is refused', async () => {
  for (const args of [{}, {listing}, {measure: 'reward'}, {listing: 'x', measure: 'reward'}, {listing, measure: ''}, {listing, measure: '%'}, {listing, measure: 'runs:0'}, {listing, measure: 'Reward'}, {listing, measure: 1}, {listing, measure: 'reward', extra: true}]) {
    const response = await handleRequest(request('publicBenchmark.bytask', args, SIGNED_OUT), 'http://authorize', noCall);
    assert.equal(response.status, 400, JSON.stringify(args));
  }
});

test('a signed-out answer names no user, matching a connection that gave none', async () => {
  assert.equal((await publicAnswer('publicBenchmark.cards')).userID, null);
});

test('a signed-out request reads one chunk of one listing\'s runs', async () => {
  const ast = await publicAst('publicBenchmark.runs', {listing, chunk: 2});
  assert.equal(ast.table, 'public_benchmark_parts');
  requireScalar(ast, 'listing_id', '=', listing);
  requireScalar(ast, 'part', '=', 'runs:2');
});

test('every public query reads only the public table', async () => {
  for (const [name, args] of [['publicBenchmark.cards', undefined], ['publicBenchmark.page', {listing}], ['publicBenchmark.runs', {listing, chunk: 0}], ['publicBenchmark.bytask', {listing, measure: 'reward'}]] as const) {
    const text = JSON.stringify(await publicAst(name, args));
    assert.deepEqual([...text.matchAll(/"table":"([^"]+)"/g)].map(match => match[1]), ['public_benchmark_parts']);
  }
});

test('every private query is refused signed out, and Python is never asked', async () => {
  const names = privateNames();
  assert.ok(names.length >= 10, 'the private tree must be read, not empty');
  for (const name of names) {
    const response = await handleRequest(request(name, {taskId}, SIGNED_OUT), 'http://authorize', noCall);
    assert.equal(response.status, 401, name);
  }
});

test('a signed-out request naming a public and a private query is refused whole', async () => {
  const body = ['transform', [{id: 'q1', name: 'publicBenchmark.page', args: []},
    {id: 'q2', name: 'tasks.display', args: [{taskId}]}]];
  const response = await handleRequest(new Request('http://localhost/query', {method: 'POST', body: JSON.stringify(body)}), 'http://authorize', noCall);
  assert.equal(response.status, 401);
});

test('an empty transform stays connected, so revalidation does not drop a visitor', async () => {
  const response = await handleRequest(new Request('http://localhost/query', {method: 'POST', body: '["transform",[]]'}), 'http://authorize', noCall);
  assert.equal(response.status, 200);
});

test('a runs chunk outside the expected shape is refused', async () => {
  for (const args of [{}, {chunk: 0}, {listing: 'x', chunk: 0}, {listing, chunk: -1}, {listing, chunk: 1.5}, {listing, chunk: '1'}, {listing, chunk: 1, extra: true}, {listing, chunk: 2 ** 60}]) {
    const response = await handleRequest(request('publicBenchmark.runs', args, SIGNED_OUT), 'http://authorize', noCall);
    assert.equal(response.status, 400, JSON.stringify(args));
  }
});

test('a page query outside the expected shape is refused', async () => {
  for (const args of [{}, {part: 'runs:0'}, {listing: 'x'}, {listing, extra: true}]) {
    const response = await handleRequest(request('publicBenchmark.page', args, SIGNED_OUT), 'http://authorize', noCall);
    assert.equal(response.status, 400, JSON.stringify(args));
  }
});

test('a cards query carrying arguments is refused', async () => {
  const response = await handleRequest(request('publicBenchmark.cards', {listing}, SIGNED_OUT), 'http://authorize', noCall);
  assert.equal(response.status, 400);
});

test('a signed-out body that is not a query request is refused as unauthorized', async () => {
  for (const body of ['not json', '{}', '["other",[]]']) {
    const response = await handleRequest(new Request('http://localhost/query', {method: 'POST', body}), 'http://authorize', noCall);
    assert.equal(response.status, 401, body);
  }
});

test('a signed-out body over the limit is refused before it is parsed', async () => {
  const response = await handleRequest(new Request('http://localhost/query', {method: 'POST', body: 'x'.repeat(MAX_REQUEST_BYTES + 1)}), 'http://authorize', noCall);
  assert.equal(response.status, 413);
});

test('a signed-in request cannot name a public query', async () => {
  const response = await handleRequest(request('publicBenchmark.page', {}), 'http://authorize', authorize());
  assert.equal(response.status, 400);
});
