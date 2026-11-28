import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import test from 'node:test';
import {isDeepStrictEqual} from 'node:util';
import {MAX_REQUEST_BYTES} from '../src/body.ts';
import {handleRequest} from '../src/handler.ts';
import {pageKey, queries, runByIdsArgs, selectionQuery} from '../src/queries.ts';

const taskId = '00000000-0000-4000-8000-000000000001';
const deniedId = '00000000-0000-4000-8000-000000000002';

/** Build the real Zero 1.10 transform wire request. */
function request(name: string, args: unknown, token = 'scoped-token'): Request {
  return new Request('http://localhost/query', {method: 'POST',
    headers: token ? {Authorization: `Bearer ${token}`} : {},
    body: JSON.stringify(['transform', [{id: 'q1', name, args: [args]}]])});
}

/** Return a Python authorization response without accepting client identity. */
function authorize(allowed: {kind: string; id: string}[] = [{kind: 'task', id: taskId}]): typeof fetch {
  return async (_input, init) => {
    assert.equal(new Headers(init?.headers).get('Authorization'), 'Bearer scoped-token');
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

/** Require a hidden trial group to pass the row guard only after the stored projection is scrubbed. */
function requireTrialVisibilityGate(ast: QueryAST, id: string): void {
  const gate = conjuncts(ast.where).find(condition => condition.type === 'or');
  assert.ok(gate?.conditions, `${ast.table} must gate trial-restricted groups`);
  assert.ok(gate.conditions.some(condition => isDeepStrictEqual(condition,
    {type: 'simple', op: 'NOT IN', left: {type: 'column', name: 'group_id'}, right: {type: 'literal', value: [id]}})));
  assert.ok(gate.conditions.some(condition => isDeepStrictEqual(condition,
    {type: 'simple', op: '=', left: {type: 'column', name: 'trial_data_visible'}, right: {type: 'literal', value: false}})));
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

test('jobs.viewport requires the requested IDs and allowed live grant as conjuncts', async () => {
  const response = await handleRequest(request('jobs.viewport', {jobIds: [taskId, deniedId]}),
    'https://api.example.test', authorize([{kind: 'job', id: taskId}]));
  assert.equal(response.status, 200);
  const result = await response.json();
  assert.equal(result.userID, 'verified-account');
  const ast: QueryAST = result.queries[0].ast;
  assert.equal(ast.table, 'job_submissions');
  requireScalar(ast, 'job_id', 'IN', [taskId, deniedId]);
  requireAuthorization(ast, 'job_id', 'job');
});

test('review events require the group grant without publishing candidates', async () => {
  for (const allowed of [true, false]) {
    const response = await handleRequest(request('runGroups.reviewEvents', {groupId: taskId}),
      'https://api.example.test', async (_url, init) => {
        assert.deepEqual(JSON.parse(String(init?.body)).resources, [{kind: 'run_group', id: taskId}]);
        return Response.json({user_id: 'verified-account', allowed: allowed ? [{kind: 'run_group', id: taskId}] : [], pages: []});
      });
    assert.equal(response.status, 200);
    const ast: QueryAST = (await response.json()).queries[0].ast;
    assert.equal(ast.table, 'run_group_review_events');
    requireScalar(ast, 'group_id', '=', taskId);
    requireAuthorization(ast, 'group_id', 'run_group', allowed ? [taskId] : []);
    assert.doesNotMatch(JSON.stringify(ast), /candidate|reviewer|configuration|documents/);
  }
});

test('prepared documents conjunctively require authorization and supported versions', async () => {
  for (const kind of ['task', 'trial']) {
    const response = await handleRequest(request(`${kind}s.display`, {[kind + 'Id']: taskId}),
      'https://api.example.test', authorize([{kind, id: taskId}]));
    const result = await response.json();
    const ast: QueryAST = result.queries[0].ast;
    assert.equal(ast.table, `${kind}_display_projections`);
    requireAuthorization(ast, `${kind}_id`, kind);
    requireScalar(ast, `${kind}_id`, '=', taskId);
    requireScalar(ast, 'projector_version', '=', kind === 'task' ? 1 : 2);
    requireScalar(ast, 'state', '=', 'ready');
    if (kind === 'trial') {
      requireScalar(ast, 'scrub_version', '=', 2);
      requireScalar(ast, 'artifact_path', '=', 'agent/trajectory.json');
      const freshness = conjuncts(ast.where).find(condition => condition.type === 'or');
      assert.ok(freshness);
      assert.equal(freshness.conditions?.length, 2);
      const detached: QueryAST = {table: ast.table, where: {type: 'and', conditions: freshness.conditions}};
      requireScalar(detached, 'scrub_owner_id', 'IS', null);
      requireExists(detached, 'users', ['scrub_owner_id', 'scrub_generation'], ['user_id', 'display_scrub_generation']);
    }
  }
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
  const anonymous = await handleRequest(request('tasks.display', {taskId}, ''), 'https://api.example.test', fetcher);
  assert.equal(anonymous.status, 401);
});

test('expired sessions are rejected instead of returning a previous query', async () => {
  const fetcher: typeof fetch = async () => new Response(null, {status: 401});
  const response = await handleRequest(request('tasks.display', {taskId}), 'https://api.example.test', fetcher);
  assert.equal(response.status, 401);
  assert.deepEqual(await response.json(), {error: 'Unauthorized'});
});

test('denied resource subsets yield an empty root filter', async () => {
  const response = await handleRequest(request('tasks.display', {taskId}), 'https://api.example.test', authorize([]));
  const result = await response.json();
  requireAuthorization(result.queries[0].ast, 'task_id', 'task', []);
});

test('empty periodic revalidation still authenticates and returns verified identity', async () => {
  const input = new Request('http://localhost/query', {method: 'POST',
    headers: {Authorization: 'Bearer scoped-token'}, body: JSON.stringify(['transform', []])});
  const response = await handleRequest(input, 'https://api.example.test', authorize([]));
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), {kind: 'QueryResponse', queries: [], userID: 'verified-account'});
});

test('malformed resource IDs fail with 400 before authorization', async () => {
  let calls = 0;
  const fetcher: typeof fetch = async () => {calls++; throw new Error('unexpected authorization');};
  const response = await handleRequest(request('tasks.display', {taskId: 'invalid-uuid'}), 'https://api.example.test', fetcher);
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

test('evidence requires its exact authorized page version and board', async () => {
  const part = JSON.stringify(['pageEvidence', pageId, taskId]);
  const selection = {benchmarkId: taskId, groupId: null, partitionId: null};
  const args = {page: selection, pageId, boardId: deniedId, part};
  for (const [grantedPage, grantedBoard, allowed] of [
    [pageId, deniedId, true], [taskId, deniedId, false], [pageId, taskId, false],
  ] as const) {
    const response = await handleRequest(request('leaderboards.evidence', args), 'https://api.example.test', async (_url, init) => {
      assert.deepEqual(JSON.parse(String(init?.body)).pages, [{...selection, includeBoard: true}]);
      return Response.json({user_id: 'verified-account', allowed: [], pages: [{...selection, page_id: grantedPage, board_id: grantedBoard}]});
    });
    assert.equal(response.status, 200);
    const ast = (await response.json()).queries[0].ast;
    requireScalar(ast, 'part', '=', part);
    requireScalar(ast, 'board_id', 'IN', allowed ? [deniedId] : []);
  }
});

test('an uppercase evidence board id matches the granted lowercase replica id', async () => {
  const board = '01234567-89ab-4cde-8fab-0123456789ab';
  const page = {benchmarkId: taskId, groupId: null, partitionId: null};
  const part = JSON.stringify(['pageEvidence', pageId, taskId]);
  const response = await handleRequest(request('leaderboards.evidence', {page, pageId, boardId: board.toUpperCase(), part}),
    'https://api.example.test', async () => Response.json({user_id: 'verified-account', allowed: [], pages: [{...page, page_id: pageId, board_id: board}]}));
  requireScalar((await response.json()).queries[0].ast, 'board_id', 'IN', [board]);
});

test('an evidence part cannot name another page version or a board document part', async () => {
  const page = {benchmarkId: taskId, groupId: null, partitionId: null};
  for (const part of [JSON.stringify(['pageEvidence', deniedId, taskId]), '["board"]']) {
    const response = await handleRequest(request('leaderboards.evidence', {page, pageId, boardId: deniedId, part}),
      'https://api.example.test', async () => {throw new Error('invalid part must not authorize');});
    assert.equal(response.status, 400);
  }
});

test('a granted evidence query cannot grant another query in the same batch', async () => {
  const page = {benchmarkId: taskId, groupId: null, partitionId: null};
  const other = {benchmarkId: deniedId, groupId: null, partitionId: null};
  const part = JSON.stringify(['pageEvidence', pageId, 'first']);
  const otherPart = JSON.stringify(['pageEvidence', pageId, 'second']);
  const body = ['transform', [
    {id: 'a', name: 'leaderboards.evidence', args: [{page, pageId, boardId: taskId, part}]},
    {id: 'b', name: 'leaderboards.evidence', args: [{page: other, pageId, boardId: taskId, part: otherPart}]},
  ]];
  const input = new Request('http://localhost/query', {method: 'POST', headers: {Authorization: 'Bearer scoped-token'}, body: JSON.stringify(body)});
  const response = await handleRequest(input, 'https://api.example.test', async () => Response.json({user_id: 'verified-account', allowed: [],
    pages: [{...page, page_id: pageId, board_id: taskId}]}));
  const result = await response.json();
  requireScalar(result.queries[0].ast, 'board_id', 'IN', [taskId]);
  requireScalar(result.queries[1].ast, 'board_id', 'IN', []);
});

/** The permission endpoint's answer for stored pages. */
function pages(...allowed: {benchmarkId: string; groupId: string | null; partitionId: string | null; page_id: string}[]): typeof fetch {
  return async () => Response.json({user_id: 'verified-account', allowed: [], pages: allowed});
}

test('leaderboard page is the one row the endpoint allowed, for any viewer', async () => {
  const response = await handleRequest(request('leaderboards.page', {benchmarkId: taskId}), 'https://api.example.test', async (_url, init) => {
    const body = JSON.parse(String(init?.body));
    assert.deepEqual(body.pages, [{benchmarkId: taskId, groupId: null, partitionId: null}]);
    assert.deepEqual(body.resources, []);
    return Response.json({user_id: 'verified-account', allowed: [],
      pages: [{benchmarkId: taskId, groupId: null, partitionId: null, page_id: pageId}]});
  });
  assert.equal(response.status, 200);
  const ast = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'analyze_group_stats');
  requireScalar(ast, 'benchmark_id', '=', taskId);
  requireScalar(ast, 'group_position', '=', 0);
  requireScalar(ast, 'is_default', '=', true);
  requireScalar(ast, 'page_id', 'IN', [pageId]);
  assert.doesNotMatch(JSON.stringify(ast), /user_id|sync_read_grants|sync_authorization_epoch/);
});

test('a page selection written in upper case is answered by the lower-case page the endpoint allowed', async () => {
  const upper = {benchmarkId: taskId.toUpperCase(), groupId: deniedId.toUpperCase(), partitionId: 'p'};
  const response = await handleRequest(request('leaderboards.page', upper), 'https://api.example.test',
    pages({benchmarkId: taskId, groupId: deniedId, partitionId: 'p', page_id: pageId}));
  requireScalar((await response.json()).queries[0].ast, 'page_id', 'IN', [pageId]);
  assert.equal(pageKey(upper), pageKey({benchmarkId: taskId, groupId: deniedId, partitionId: 'p'}));
  assert.equal(pageKey({benchmarkId: taskId, groupId: null, partitionId: null}), JSON.stringify([taskId, null, null]));
});

test('a named group and partition filter the page instead of the position and default', async () => {
  const response = await handleRequest(request('leaderboards.page', {benchmarkId: taskId, groupId: deniedId, partitionId: 'sha256:x'}), 'https://api.example.test', pages());
  const ast = (await response.json()).queries[0].ast;
  requireScalar(ast, 'group_id', '=', deniedId);
  requireScalar(ast, 'partition_id', '=', 'sha256:x');
  requireScalar(ast, 'page_id', 'IN', []);
});

test('a page the endpoint did not allow, or one it answered for another selection, yields an empty filter', async () => {
  const other = {benchmarkId: deniedId, groupId: null, partitionId: null, page_id: pageId};
  const response = await handleRequest(request('leaderboards.page', {benchmarkId: taskId}), 'https://api.example.test', pages(other));
  requireScalar((await response.json()).queries[0].ast, 'page_id', 'IN', []);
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

test('no exported query reads a grant or epoch table, and each kind takes its list from the endpoint', async () => {
  const {queries} = await import('../src/queries.ts');
  const {READ_KINDS} = await import('../src/kinds.ts');
  const {mustGetQuery} = await import('@rocicorp/zero');
  const {handleQueryRequest} = await import('@rocicorp/zero/server');
  const {schema} = await import('../src/schema.ts');
  assert.doesNotMatch(JSON.stringify(schema.tables), /sync_read_grants|sync_authorization_epoch|comparison_reads/);
  for (const row of READ_KINDS.filter(candidate => candidate.prefix)) {
    const single = ({analyses: ['analyses.files', 'analysisId'], analyzeBoards: ['analyzeBoards.parts', 'boardId'], tasks: ['tasks.display', 'taskId'],
      trials: ['trials.display', 'trialId'], runGroups: ['runGroups.reviewEvents', 'groupId']} as Record<string, [string, string] | undefined>)[row.prefix!];
    const name = single ? single[0] : `${row.prefix}.viewport`;
    const args = single ? {[single[1]]: taskId} : {[row.ids!.at(-1)!]: [taskId, deniedId]};
    const result = await handleQueryRequest({schema, userID: 'u', query: new URLSearchParams(), body: ['transform', [{id: 'q', name, args: [args]}]],
      handler: (queryName, queryArgs) => mustGetQuery(queries, queryName).fn({args: queryArgs, ctx: {userId: 'u', [row.context]: [deniedId]}})});
    requireScalar((result as unknown as {queries: {ast: QueryAST}[]}).queries[0].ast, ({improvement_issue: 'issue_id', analysis: 'analysis_id', analyze_board: 'board_id', run_group: 'group_id'} as Record<string, string | undefined>)[row.kind] ?? `${row.kind}_id`, 'IN', [deniedId]);
  }
});

test('a campaign board requires the read grant', async () => {
  const response = await handleRequest(request('campaigns.tasks', {campaignId: taskId}),
    'https://api.example.test', authorize([{kind: 'campaign', id: taskId}]));
  assert.equal(response.status, 200);
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'campaign_tasks');
  requireScalar(ast, 'campaign_id', '=', taskId);
  requireAuthorization(ast, 'campaign_id', 'campaign');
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

test('board parts take the endpoint\'s analyze_board list, and a denied board selects nothing', async () => {
  let asked: unknown;
  const fetcher: typeof fetch = async (_input, init) => {
    asked = JSON.parse(String(init?.body));
    return Response.json({user_id: 'verified-account', allowed: [{kind: 'analyze_board', id: taskId}], pages: []});
  };
  const response = await handleRequest(request('analyzeBoards.parts', {boardId: taskId}), 'https://api.example.test', fetcher);
  assert.equal(response.status, 200);
  assert.deepEqual(asked, {resources: [{kind: 'analyze_board', id: taskId}]});
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'analyze_board_parts');
  requireScalar(ast, 'board_id', '=', taskId);
  requireScalar(ast, 'part', 'NOT LIKE', '["pageEvidence"%');
  requireAuthorization(ast, 'board_id', 'analyze_board');
  const denied = await handleRequest(request('analyzeBoards.parts', {boardId: deniedId}), 'https://api.example.test', authorize([]));
  requireScalar((await denied.json()).queries[0].ast, 'board_id', 'IN', []);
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
  test(`${query} reads its owner kind's stored setup page under the endpoint's page allow list`, /** Allow the named setup's page, and nothing for another. */ async () => {
    const response = await handleRequest(request(query, {settingsId: taskId}), 'https://api.example.test', async (_url, init) => {
      assert.deepEqual(JSON.parse(String(init?.body)).pages, [{settingsId: taskId, owner}]);
      return Response.json({user_id: 'verified-account', allowed: [], pages: [{settingsId: taskId, owner, page_id: pageId}]});
    });
    const ast: QueryAST = (await response.json()).queries[0].ast;
    assert.equal(ast.table, table);
    requireScalar(ast, 'settings_id', '=', taskId);
    requireScalar(ast, 'page_id', 'IN', [pageId]);
    const other = await handleRequest(request(query, {settingsId: taskId}), 'https://api.example.test',
      async () => Response.json({user_id: 'verified-account', allowed: [], pages: [{settingsId: deniedId, owner, page_id: pageId}]}));
    requireScalar((await other.json()).queries[0].ast, 'page_id', 'IN', []);
  });
}

test('a source list forwards its selection and filters to the endpoint\'s list grant, 300 ids included', async () => {
  const datasetId = '00000000-0000-4000-8000-0000000000aa';
  const listed = Array.from({length: 300}, (_, i) => `00000000-0000-4000-8000-${String(i).padStart(12, '0')}`);
  let forwarded: unknown;
  const response = await handleRequest(request('runGroups.forSource', {datasetId}), 'https://api.example.test',
    async (_input, init) => {
      forwarded = JSON.parse(String(init?.body));
      // A single-group grant must not widen the list: only `run_group_list` fills it.
      return Response.json({user_id: 'verified-account', pages: [],
        allowed: [...listed.map(id => ({kind: 'run_group_list', id})), {kind: 'run_group', id: deniedId}]});
    });
  assert.equal(response.status, 200);
  assert.deepEqual(forwarded, {resources: [], group_lists: [{datasetId}]});
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'run_group_summaries');
  requireScalar(ast, 'dataset_id', '=', datasetId);
  requireAuthorization(ast, 'group_id', 'run_group_list', listed);
});

test('an own list forwards `own` and syncs only the endpoint\'s own grant, never the plain list\'s other groups', async () => {
  const customBenchmarkId = '00000000-0000-4000-8000-0000000000bb';
  let forwarded: unknown;
  const response = await handleRequest(request('runGroups.ownForSource', {customBenchmarkId}), 'https://api.example.test',
    async (_input, init) => {
      forwarded = JSON.parse(String(init?.body));
      // Another person's group the plain list grants must not reach the own list.
      return Response.json({user_id: 'verified-account', pages: [],
        allowed: [{kind: 'own_run_group_list', id: taskId}, {kind: 'run_group_list', id: deniedId}]});
    });
  assert.equal(response.status, 200);
  assert.deepEqual(forwarded, {resources: [], group_lists: [{customBenchmarkId, own: true}]});
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'run_group_summaries');
  requireScalar(ast, 'custom_benchmark_id', '=', customBenchmarkId);
  requireAuthorization(ast, 'group_id', 'own_run_group_list', [taskId]);
});

/** With a run_group_withheld grant, both group lists filter rows through the trial-visibility gate. */
test('trial-restricted source rows require a scrubbed summary in either list', async () => {
  const datasetId = '00000000-0000-4000-8000-0000000000ac';
  const customBenchmarkId = '00000000-0000-4000-8000-0000000000ad';
  for (const [name, args, grant] of [
    ['runGroups.forSource', {datasetId}, 'run_group_list'],
    ['runGroups.ownForSource', {customBenchmarkId}, 'own_run_group_list'],
  ] as const) {
    const response = await handleRequest(request(name, args), 'https://api.example.test',
      authorize([{kind: grant, id: taskId}, {kind: 'run_group_withheld', id: taskId}]));
    const ast: QueryAST = (await response.json()).queries[0].ast;
    assert.equal(ast.table, 'run_group_summaries');
    requireTrialVisibilityGate(ast, taskId);
  }
});

test('a dataset page is the one row the endpoint allowed, named by its dataset and group', async () => {
  const response = await handleRequest(request('leaderboards.datasetPage', {datasetId: taskId, groupId: deniedId}), 'https://api.example.test', async (_url, init) => {
    assert.deepEqual(JSON.parse(String(init?.body)).pages, [{datasetId: taskId, groupId: deniedId, partitionId: null}]);
    return Response.json({user_id: 'verified-account', allowed: [],
      pages: [{datasetId: taskId, groupId: deniedId, partitionId: null, page_id: pageId}]});
  });
  assert.equal(response.status, 200);
  const ast = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'analyze_dataset_stats');
  requireScalar(ast, 'dataset_id', '=', taskId);
  requireScalar(ast, 'group_id', '=', deniedId);
  requireScalar(ast, 'page_id', 'IN', [pageId]);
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
type RunAST = QueryAST & {orderBy?: [string, string][]; limit?: number; start?: {row: Record<string, unknown>; exclusive: boolean}};

/** Transform runs queries as Zero posts them, the endpoint answering as given, and keep what it was asked. */
async function runsAsts(asked: {name: string; args: unknown}[],
  answer: {allowed?: {kind: string; id: string}[]; run_keys?: string[]; omitKeys?: boolean; run_floors?: {id: string; at: number}[]} = {}) {
  const calls: unknown[] = [];
  const response = await handleRequest(new Request('http://localhost/query', {method: 'POST', headers: {Authorization: 'Bearer scoped-token'},
    body: JSON.stringify(['transform', asked.map(({name, args}, i) => ({id: `q${i}`, name, args: [args]}))])}), 'https://api.example.test',
  async (_input, init) => {
    calls.push(JSON.parse(String(init?.body)));
    return Response.json({user_id: 'verified-account', allowed: answer.allowed ?? [], pages: [],
      ...(answer.omitKeys ? {} : {run_keys: answer.run_keys ?? []}), ...(answer.run_floors ? {run_floors: answer.run_floors} : {})});
  });
  assert.equal(response.status, 200);
  return {calls, asts: (await response.json()).queries.map((query: {ast: RunAST}) => query.ast) as RunAST[]};
}

/** The key values a runs query requires one by one (dataset, benchmark, agent), each its own EXISTS on the keys. */
const requiredKeys = (ast: QueryAST): unknown[] => conjuncts(ast.where).filter(condition => condition.type === 'correlatedSubquery'
  && condition.related?.subquery.table === 'run_list_keys').flatMap(condition => conjuncts(condition.related!.subquery.where)
  .filter(predicate => predicate.type === 'simple' && predicate.left?.name === 'key' && predicate.op === '=')
  .map(predicate => predicate.right?.value));

/** Require a run's visibility to join through this viewer's key rows, with no alternate grant list, less its withheld runs. */
function requireOpenTo(ast: QueryAST, viewer: string, withheld: string[] = []): void {
  const keyPredicates = conjuncts(ast.where).filter(condition => condition.type === 'correlatedSubquery'
    && condition.related?.subquery.table === 'run_list_keys' && JSON.stringify(condition).includes('viewer_keys'));
  assert.ok(keyPredicates.length, `${ast.table} must join run keys through viewer_keys`);
  assert.equal(conjuncts(ast.where).some(condition => condition.type === 'or'), false, `${ast.table} has no alternate run grant`);
  for (const predicate of keyPredicates) {
    const keys: QueryAST = predicate.related!.subquery;
    requireScalar(requireExists(keys, 'viewer_keys', ['key'], ['key']), 'viewer', '=', viewer);
  }
  requireScalar(ast, 'job_id', 'NOT IN', withheld);
}

/** A preference-only grant attaches its part without granting the source run. */
test('a preference-source grant reaches parts without opening a run', async () => {
  const {asts: [ast]} = await runsAsts([{name: 'runs.byIds', args: {jobIds: [taskId]}}],
    {allowed: [{kind: 'run_preference_source', id: deniedId}], run_keys: ['audience:public']});
  requireOpenTo(ast, 'verified-account');
  assert.ok(JSON.stringify(ast).includes(`live:${deniedId}`));
});

/** One endpoint round trip per batch, so a page's three runs queries cost one authorization. */
test('a batch of runs queries makes one authorization call, naming each custom benchmark once', async () => {
  const {calls, asts} = await runsAsts([{name: 'runs.list', args: {scope: {customBenchmarkId: benchmarkId}}},
    {name: 'runs.active', args: {scope: {customBenchmarkId: benchmarkId.toUpperCase()}}}, {name: 'runs.byIds', args: {jobIds: [taskId]}}]);
  assert.equal(asts.length, 3);
  assert.deepEqual(calls, [{resources: [], run_lists: [{customBenchmarkId: benchmarkId}, {}]}]);
});

/** `tsc` holds each extractor to its own schema's output, so a lost scope is a compile error, not an empty grant. */
test('a selection extractor that reads a field its schema lacks does not compile', () => {
  // @ts-expect-error A by-id ask has no scope, so a scope-reading extractor cannot pair with its schema.
  const mismatched = selectionQuery(runByIdsArgs, 'run_lists', ({scope}: {scope: {customBenchmarkId?: string}}) => scope);
  assert.equal(typeof mismatched.select, 'function');
});

/** A live share or benchmark grant in the answer cannot widen the viewer-key join; only the withheld list narrows it. */
test('a runs query is open only through the viewer key rows, less the withheld runs the endpoint answered', async () => {
  const {asts} = await runsAsts([{name: 'runs.list', args: {}}, {name: 'runs.active', args: {}}, {name: 'runs.byIds', args: {jobIds: [taskId]}}],
    {allowed: [{kind: 'run_extra', id: deniedId}, {kind: 'run_benchmark_filter', id: benchmarkId}, {kind: 'run_withheld', id: taskId}],
      run_keys: ['audience:public']});
  for (const ast of asts) {
    assert.equal(ast.table, 'run_list_rows');
    requireOpenTo(ast, 'verified-account', [taskId]);
  }
});

/** A malformed answer fails closed in the query's shape; `run-paging.test.ts` runs the same case on rows. */
test('an endpoint answer with no run keys opens no run beyond the viewer key rows', async () => {
  const {asts} = await runsAsts([{name: 'runs.list', args: {}}, {name: 'runs.active', args: {}}, {name: 'runs.byIds', args: {jobIds: [taskId]}}],
    {omitKeys: true});
  for (const ast of asts) requireOpenTo(ast, 'verified-account');
});

/** The endpoint's floors reach every runs query as a bound on the row's `computedAt`; with none the query holds no such bound. */
test('each run floor the endpoint answers bounds its run by computedAt in every runs query', async () => {
  const asked = [{name: 'runs.list', args: {}}, {name: 'runs.active', args: {}}, {name: 'runs.byIds', args: {jobIds: [taskId]}}];
  const {asts} = await runsAsts(asked, {run_keys: ['audience:public'], run_floors: [{id: taskId, at: 1700000000000}]});
  const bound = JSON.stringify({type: 'simple', op: '>=', left: {type: 'column', name: 'computed_at'}, right: {type: 'literal', value: 1700000000000}});
  for (const ast of asts) assert.ok(JSON.stringify(ast.where).includes(bound), `${ast.table} must bound computed_at by the floor`);
  const {asts: none} = await runsAsts(asked, {run_keys: ['audience:public']});
  for (const ast of none) assert.ok(!JSON.stringify(ast.where).includes('computed_at'), `${ast.table} holds no floor`);
});

/** A custom benchmark filter requires its `cb:` row from the viewer's keys. */
test('a custom benchmark scope joins its cb key through the viewer rows', async () => {
  const scope = {customBenchmarkId: benchmarkId, grouped: false, taskId: deniedId};
  const {asts} = await runsAsts([{name: 'runs.list', args: {scope}}, {name: 'runs.active', args: {scope}}]);
  for (const ast of asts) {
    assert.deepEqual(requiredKeys(ast), [`cb:${benchmarkId}`]);
    requireOpenTo(ast, 'verified-account');
    requireScalar(ast, 'task_id', '=', deniedId);
    requireScalar(ast, 'grouped', '=', false);
  }
  const {asts: [dataset]} = await runsAsts([{name: 'runs.list', args: {scope: {datasetId: taskId}}}]);
  assert.deepEqual(requiredKeys(dataset), [`dataset:${taskId}`]);
  requireOpenTo(dataset, 'verified-account');
});

/** The client holds no keys, so its own evaluation must not drop rows the server already authorized. */
test('a client evaluating without the server keys keeps the rows the server synced', async () => {
  const {mustGetQuery} = await import('@rocicorp/zero');
  const {handleQueryRequest} = await import('@rocicorp/zero/server');
  const {schema} = await import('../src/schema.ts');
  const result = await handleQueryRequest({schema, userID: 'verified-account', query: new URLSearchParams(),
    body: ['transform', [{id: 'q1', name: 'runs.list', args: [{scope: {customBenchmarkId: benchmarkId}}]}]],
    handler: (name, args) => mustGetQuery(queries, name).fn({args, ctx: {userId: 'verified-account'}})});
  const ast = (result as unknown as {queries: {ast: QueryAST}[]}).queries[0].ast;
  assert.equal(conjuncts(ast.where).some(condition => condition.type === 'or'), false);
  assert.deepEqual(requiredKeys(ast), [`cb:${benchmarkId}`]);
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
    ['runs.byIds', {jobIds: []}], ['runs.byIds', {jobIds: ['x']}]];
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
