import assert from 'node:assert/strict';
import test from 'node:test';
import {isDeepStrictEqual} from 'node:util';
import {handleRequest} from '../src/handler.ts';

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
    return Response.json({user_id: 'verified-account', epoch: 7, allowed});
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

/** Verify every root's resource subset and current-user live-grant chain together. */
function requireAuthorization(ast: QueryAST, column: string, kind: string, allowed = [taskId]): void {
  requireScalar(ast, column, 'IN', allowed);
  const grant = requireExists(ast, 'sync_read_grants', [column], ['resource_id']);
  requireScalar(grant, 'user_id', '=', 'verified-account');
  requireScalar(grant, 'resource_kind', '=', kind);
  const epoch = requireExists(grant, 'sync_authorization_epoch', ['epoch'], ['version']);
  requireScalar(epoch, 'id', '=', 1);
  requireScalar(epoch, 'enabled', '=', true);
}

for (const [prefix, kind, column, argument, root] of [
  ['tasks', 'task', 'task_id', 'taskId', 'tasks'],
  ['trials', 'trial', 'trial_id', 'trialId', 'trials'],
  ['jobs', 'job', 'job_id', 'jobId', 'job_submissions'],
  ['runGroups', 'run_group', 'group_id', 'groupId', 'run_groups'],
]) {
  for (const mode of ['get', 'viewport']) {
    test(`${prefix}.${mode} requires the requested IDs and allowed live grant as conjuncts`, async () => {
      const viewport = mode === 'viewport';
      const args = viewport ? {[argument + 's']: [taskId, deniedId]} : {[argument]: taskId};
      const response = await handleRequest(request(`${prefix}.${mode}`, args),
        'https://api.example.test', authorize([{kind, id: taskId}]));
      assert.equal(response.status, 200);
      const result = await response.json();
      assert.equal(result.userID, 'verified-account');
      const ast: QueryAST = result.queries[0].ast;
      assert.equal(ast.table, root);
      requireScalar(ast, column, viewport ? 'IN' : '=', viewport ? [taskId, deniedId] : taskId);
      requireAuthorization(ast, column, kind);
    });
  }
}

test('prepared documents conjunctively require authorization and supported versions', async () => {
  for (const kind of ['task', 'trial']) {
    const response = await handleRequest(request(`${kind}s.display`, {[kind + 'Id']: taskId}),
      'https://api.example.test', authorize([{kind, id: taskId}]));
    const result = await response.json();
    const ast: QueryAST = result.queries[0].ast;
    assert.equal(ast.table, `${kind}_display_projections`);
    requireAuthorization(ast, `${kind}_id`, kind);
    requireScalar(ast, `${kind}_id`, '=', taskId);
    requireScalar(ast, 'projector_version', '=', 1);
    requireScalar(ast, 'state', '=', 'ready');
    if (kind === 'trial') {
      requireScalar(ast, 'scrub_version', '=', 1);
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

test('client ASTs and unknown query names cannot reach authorization', async () => {
  let calls = 0;
  const fetcher: typeof fetch = async () => {calls++; throw new Error('unexpected authorization');};
  const response = await handleRequest(request('arbitrary.sql', {sql: 'select * from users'}),
    'https://api.example.test', fetcher);
  assert.equal(response.status, 400);
  assert.equal(calls, 0);
  const anonymous = await handleRequest(request('tasks.get', {taskId}, ''), 'https://api.example.test', fetcher);
  assert.equal(anonymous.status, 401);
});

test('expired sessions are rejected instead of returning a previous query', async () => {
  const fetcher: typeof fetch = async () => new Response(null, {status: 401});
  const response = await handleRequest(request('tasks.get', {taskId}), 'https://api.example.test', fetcher);
  assert.equal(response.status, 401);
  assert.deepEqual(await response.json(), {error: 'Unauthorized'});
});

test('denied resource subsets yield an empty root filter', async () => {
  const response = await handleRequest(request('tasks.get', {taskId}), 'https://api.example.test', authorize([]));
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
  const response = await handleRequest(request('tasks.get', {taskId: 'invalid-uuid'}), 'https://api.example.test', fetcher);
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

test('comparison page requires verified viewer, exact selection, grant and document epoch', async () => {
  const args = {benchmarkId: taskId};
  const key = JSON.stringify([taskId, null, null, null, 0, null]);
  const response = await handleRequest(request('comparisons.page', args), 'https://api.example.test', async (_url, init) => {
    const body = JSON.parse(String(init?.body));
    assert.equal(body.comparisons.length, 1);
    assert.equal(body.comparisons[0].benchmarkId, taskId);
    assert.deepEqual(body.resources, []);
    return Response.json({user_id: 'verified-account', epoch: 7, allowed: [],
      comparisons: [{request_key: key, snapshot_id: taskId}]});
  });
  assert.equal(response.status, 200);
  const ast = (await response.json()).queries[0].ast;
  requireScalar(ast, 'user_id', '=', 'verified-account');
  requireScalar(ast, 'request_key', '=', key);
  requireScalar(ast, 'request_key', 'IN', [key]);
  requireScalar(ast, 'state', 'IN', ['ready', 'unavailable']);
  const grant = requireExists(ast, 'sync_read_grants', ['snapshot_id'], ['resource_id']);
  requireScalar(grant, 'user_id', '=', 'verified-account');
  requireScalar(grant, 'resource_kind', '=', 'comparison');
  const epoch = requireExists(ast, 'sync_authorization_epoch', ['authorization_epoch'], ['version']);
  requireScalar(epoch, 'id', '=', 1);
  requireScalar(epoch, 'enabled', '=', true);
  requireExists(grant, 'sync_authorization_epoch', ['epoch'], ['version']);
});

/** The pinned Zero image and older tabs still send the retired field; it is dropped, not refused. */
test('a comparison from a client that still sends candidateIds authorizes its batch without forwarding them', async () => {
  const response = await handleRequest(request('comparisons.page', {benchmarkId: taskId, candidateIds: null}), 'https://api.example.test', /** Check the forwarded body, then allow nothing. */ async (_url, init) => {
    const body = JSON.parse(String(init?.body));
    assert.equal('candidateIds' in body.comparisons[0], false);
    return Response.json({user_id: 'verified-account', epoch: 7, allowed: [], comparisons: []});
  });
  assert.equal(response.status, 200);
});

test('comparison denial and unrelated authorization keys cannot broaden the selection', async () => {
  const response = await handleRequest(request('comparisons.page', {benchmarkId: taskId}), 'https://api.example.test', async () =>
    Response.json({user_id: 'verified-account', epoch: 7, allowed: [],
      comparisons: [{request_key: 'unrequested', snapshot_id: taskId}]}));
  const ast = (await response.json()).queries[0].ast;
  requireScalar(ast, 'request_key', 'IN', []);
});

test('comparison work stays bounded before calling the authorization bridge', async () => {
  let calls = 0;
  const response = await handleRequest(request('comparisons.page', {benchmarkId: taskId, partitionId: '\u0001'.repeat(256), revision: '\u0001'.repeat(256)}), 'https://api.example.test', async () => {
    calls++;
    throw new Error('oversized selection must not authorize');
  });
  assert.equal(response.status, 400);
  assert.equal(calls, 0);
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
  const guard = evidence.conditions!.find(condition => condition.type === 'and');
  assert.ok(guard, 'evidence rows need the evidence list and grant together');
  const guarded: QueryAST = {table: ast.table, where: guard};
  requireScalar(guarded, 'analysis_id', 'IN', []);
  const grant = requireExists(guarded, 'sync_read_grants', ['analysis_id'], ['resource_id']);
  requireScalar(grant, 'resource_kind', '=', 'analysis_evidence');
  requireScalar(grant, 'user_id', '=', 'verified-account');
  assert.deepEqual(ast.orderBy, [['path', 'asc']]);
  assert.deepEqual(ast.start, {row: {analysis_id: taskId, path: 'SUMMARY.md'}, exclusive: true});
  assert.equal(ast.limit, 1000);
});

test('an evidence grant from the bridge admits evidence rows', async () => {
  const response = await handleRequest(request('analyses.files', {analysisId: taskId}), 'https://api.example.test',
    authorize([{kind: 'analysis', id: taskId}, {kind: 'analysis_evidence', id: taskId}]));
  const ast: QueryAST = (await response.json()).queries[0].ast;
  const evidence = conjuncts(ast.where).find(condition => condition.type === 'or')!;
  const guard = evidence.conditions!.find(condition => condition.type === 'and')!;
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
  const guard = evidence.conditions!.find(condition => condition.type === 'and')!;
  requireScalar({table: ast.table, where: guard}, 'analysis_id', 'IN', [taskId]);
});

test('board parts need the analyze_board grant, and a denied board selects nothing', async () => {
  let asked: unknown;
  const fetcher: typeof fetch = async (_input, init) => {
    asked = JSON.parse(String(init?.body));
    return Response.json({user_id: 'verified-account', epoch: 7, allowed: [{kind: 'analyze_board', id: taskId}]});
  };
  const response = await handleRequest(request('analyzeBoards.parts', {boardId: taskId}), 'https://api.example.test', fetcher);
  assert.equal(response.status, 200);
  assert.deepEqual(asked, {resources: [{kind: 'analyze_board', id: taskId}]});
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'analyze_board_parts');
  requireScalar(ast, 'board_id', '=', taskId);
  requireAuthorization(ast, 'board_id', 'analyze_board');
  const denied = await handleRequest(request('analyzeBoards.parts', {boardId: deniedId}), 'https://api.example.test', authorize([]));
  requireScalar((await denied.json()).queries[0].ast, 'board_id', 'IN', []);
});
