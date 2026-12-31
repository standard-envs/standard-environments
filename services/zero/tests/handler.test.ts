import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import test from 'node:test';
import {isDeepStrictEqual} from 'node:util';
import {MAX_REQUEST_BYTES} from '../src/body.ts';
import {KEYED_QUERIES, pageKey, queries, runDrivers, type RunCountReader, type RunWalk} from '../src/queries.ts';
import type {Access} from '../src/handler.ts';
import {ACCOUNT, KEYS, SECRET, TOKEN, access, handleRequest, signedToken} from './access.ts';

const taskId = '00000000-0000-4000-8000-000000000001';
const deniedId = '00000000-0000-4000-8000-000000000002';
/** A viewer whose stored list must not be read: a read answers 503, so a request refused with 400 or 413 never reached it. */
const unread: Access = {secret: SECRET, held: async () => {throw new Error('the stored list must not be read');}};

/** Build the real Zero 1.10 transform wire request. */
function request(name: string, args: unknown, token = TOKEN): Request {
  return new Request('http://localhost/query', {method: 'POST',
    headers: token ? {Authorization: `Bearer ${token}`} : {},
    body: JSON.stringify(['transform', [{id: 'q1', name, args: [args]}]])});
}

type Predicate = {type: string; conditions?: Predicate[]; op?: string;
  related?: {correlation: {parentField: string[]; childField: string[]}; subquery: QueryAST};
  left?: {type: string; name: string}; right?: {type: string; value: unknown}; flip?: boolean};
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


test('jobs.viewport opens the named jobs by the viewer\'s stored keys', async () => {
  const response = await handleRequest(request('jobs.viewport', {jobIds: [taskId, deniedId]}));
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
    const response = await handleRequest(request('runs.list', {}, token),
      {secret: SECRET, held: /** Count the list read and answer for the verified account. */ async () => {reads++; return {keys: KEYS, role: 'contributor'};}});
    assert.equal(response.status, 401, route);
    assert.deepEqual(await response.json(), {error: 'Unauthorized'});
    assert.equal(reads, 0, route);
  }
});

test('the account read is the token\'s subject, and an account whose stored list is empty is refused', async () => {
  const read: string[] = [];
  const held = /** Record the account asked for; only `ACCOUNT` holds keys. */ async (userId: string) => {read.push(userId); return {keys: userId === ACCOUNT ? KEYS : [], role: 'contributor'};};
  const known = await handleRequest(request('runs.list', {}), {secret: SECRET, held});
  assert.equal(known.status, 200);
  const gone = await handleRequest(request('runs.list', {}, signedToken({sub: 'deactivated-account'})), {secret: SECRET, held});
  assert.equal(gone.status, 401);
  assert.deepEqual(read, [ACCOUNT, 'deactivated-account']);
});

test('a list read that fails answers 503, never an unfiltered query', async () => {
  const response = await handleRequest(request('runs.list', {}),
    {secret: SECRET, held: async () => {throw new Error('database unreachable');}});
  assert.equal(response.status, 503);
  assert.deepEqual(await response.json(), {error: 'Authorization unavailable'});
});

test('a list read that rejects with no error object answers 503 too', async () => {
  const response = await handleRequest(request('runs.list', {}),
    {secret: SECRET, held: () => Promise.reject(null)});
  assert.equal(response.status, 503);
});

/** A read that never settles must not hold the request. */
test('a list read that outlasts its deadline answers 503', async () => {
  const response = await handleRequest(request('runs.list', {}),
    {secret: SECRET, held: () => new Promise(() => {}), deadlineMs: 20});
  assert.equal(response.status, 503);
  assert.deepEqual(await response.json(), {error: 'Authorization unavailable'});
});

/** A refused read is diagnosed from Zero's own log: the database's code and the error's name, and nothing of the request. */
test('a failed list read logs the database code and the error name only', async t => {
  const logged = t.mock.method(console, 'error', () => {});
  const denied = Object.assign(new Error(`permission denied for ${TOKEN}`), {name: 'PostgresError', code: '42501'});
  await handleRequest(request('runs.list', {}), {secret: SECRET, held: async () => {throw denied;}});
  assert.deepEqual(logged.mock.calls.map(call => call.arguments), [['permission read failed:', '42501', 'PostgresError']]);
});

/** A group's review counter is matched to the viewer's stored keys through `run_group_keys`, and by nothing else. */
test('review events open by the group\'s stored keys without publishing candidates', async () => {
  const response = await handleRequest(request('runGroups.reviewEvents', {groupId: taskId}));
  assert.equal(response.status, 200);
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'run_group_review_events');
  requireScalar(ast, 'group_id', '=', taskId);
  requireScalar(requireExists(ast, 'run_group_keys', ['group_id'], ['group_id']), 'key', 'IN', KEYS);
  assert.doesNotMatch(JSON.stringify(ast), /candidate|reviewer|configuration|documents/);
});

/** A task's document is matched to the viewer's stored keys through `task_keys`, and by nothing else. */
test('a task document opens by the task\'s stored keys and its supported version', async () => {
  const response = await handleRequest(request('tasks.display', {taskId}));
  assert.equal(response.status, 200);
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'task_display_projections');
  requireScalar(ast, 'task_id', '=', taskId);
  requireScalar(ast, 'projector_version', '=', 1);
  requireScalar(ast, 'state', '=', 'ready');
  requireScalar(requireExists(ast, 'task_keys', ['task_id'], ['task_id']), 'key', 'IN', KEYS);
});

/** A trial's document is matched to the viewer's stored keys through `trial_keys`, and by nothing else. */
test('a trial document opens by the trial\'s stored keys and its supported versions', async () => {
  const response = await handleRequest(request('trials.display', {trialId: taskId}));
  assert.equal(response.status, 200);
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'trial_display_projections');
  requireScalar(ast, 'trial_id', '=', taskId);
  requireScalar(ast, 'projector_version', '=', 2);
  requireScalar(ast, 'state', '=', 'ready');
  requireScalar(ast, 'scrub_version', '=', 3);
  requireScalar(ast, 'artifact_path', '=', 'agent/trajectory.json');
  requireScalar(requireExists(ast, 'trial_keys', ['trial_id'], ['trial_id']), 'key', 'IN', KEYS);
  // Credential generations no longer hide ready trial displays (STA-115).
  assert.equal(conjuncts(ast.where).filter(condition => condition.type === 'or').length, 0);
});

test('entity queries no page calls are unknown names, refused before the stored list is read', async () => {
  for (const [name, args] of [['tasks.get', {taskId}], ['tasks.viewport', {taskIds: [taskId]}], ['trials.get', {trialId: taskId}],
    ['trials.viewport', {trialIds: [taskId]}], ['jobs.get', {jobId: taskId}], ['runGroups.get', {groupId: taskId}],
    ['runGroups.viewport', {groupIds: [taskId]}]] as const) {
    const response = await handleRequest(request(name, args), unread);
    assert.equal(response.status, 400, name);
  }
});

test('client ASTs and unknown query names cannot reach the stored list', async () => {
  const response = await handleRequest(request('arbitrary.sql', {sql: 'select * from users'}), unread);
  assert.equal(response.status, 400);
  for (const inherited of ['toString', 'constructor', '__proto__', 'hasOwnProperty']) {
    assert.equal((await handleRequest(request(inherited, {}), unread)).status, 400, inherited);
  }
  const anonymous = await handleRequest(request('trials.display', {trialId: taskId}, ''), unread);
  assert.equal(anonymous.status, 401);
});

test('empty periodic revalidation checks the token and the stored list', async () => {
  const revalidation = /** Zero's timed request, naming no query. */ (token: string) => new Request('http://localhost/query', {method: 'POST',
    headers: {Authorization: `Bearer ${token}`}, body: JSON.stringify(['transform', []])});
  const response = await handleRequest(revalidation(TOKEN));
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), {kind: 'QueryResponse', queries: [], userID: ACCOUNT});
  const expired = await handleRequest(revalidation(signedToken({exp: 1})));
  assert.equal(expired.status, 401);
  const emptied = await handleRequest(revalidation(TOKEN), access([]));
  assert.equal(emptied.status, 401);
});

test('malformed resource IDs fail with 400 before the stored list is read', async () => {
  const response = await handleRequest(request('trials.display', {trialId: 'invalid-uuid'}), unread);
  assert.equal(response.status, 400);
});

test('streaming bodies stop at the byte limit and cancel before the stored list is read', async () => {
  let chunks = 0;
  let cancelled = false;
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
  const response = await handleRequest(input, unread);
  assert.equal(response.status, 413);
  assert.equal(cancelled, true);
  assert.ok(chunks <= 5, `read ${chunks} chunks before rejection`);
});

const pageId = '00000000-0000-4000-8000-0000000000aa';

/** A stored page's key rows, matched to the viewer's stored keys through `analyze_page_keys` joined on *fields*, with no alternative beside the match. */
function requirePageKeys(ast: QueryAST, fields: string[], keys: string[] = KEYS): QueryAST {
  const held = requireExists(ast, 'analyze_page_keys', fields, fields);
  requireScalar(held, 'key', 'IN', keys);
  assert.equal(conjuncts(ast.where).some(/** An alternative beside the match. */ condition => condition.type === 'or'), false, `${ast.table} opens by nothing else`);
  return held;
}

test('evidence opens by the stored keys of its page version on its board', /** The part row, key-matched on its board and page version. */ async () => {
  const part = JSON.stringify(['pageEvidence', pageId, taskId]);
  const args = {page: {benchmarkId: taskId, groupId: null, partitionId: null}, pageId, boardId: deniedId, part};
  const response = await handleRequest(request('leaderboards.evidence', args));
  assert.equal(response.status, 200);
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'analyze_board_parts');
  requireScalar(ast, 'board_id', '=', deniedId);
  requireScalar(ast, 'part', '=', part);
  requireScalar(requirePageKeys(ast, ['board_id']), 'page_id', '=', pageId);
});

test('a page evidence batch selects its literal names once on the authorized board and version', async () => {
  const version = 'abcdef00-0000-4000-8000-0000000000aa';
  const boardId = '01234567-89ab-4cde-8fab-0123456789ab';
  const names = [`["pageEvidence", "${version}", "a"]`, `["pageEvidence", "${version}", "b"]`];
  const args = {page: {benchmarkId: taskId}, boardId: boardId.toUpperCase(), pageId: version.toUpperCase()};
  const response = await handleRequest(request('leaderboards.evidenceParts', {...args, parts: [...names, names[0]]}));
  assert.equal(response.status, 200);
  const ast: QueryAST = (await response.json()).queries[0].ast;
  requireScalar(ast, 'board_id', '=', boardId);
  requireScalar(ast, 'part', 'IN', names);
  requireScalar(requirePageKeys(ast, ['board_id']), 'page_id', '=', version);
  for (const other of [JSON.stringify(['pageEvidence', deniedId, taskId]), '["board"]', JSON.stringify(['pageEvidence', version, 1])]) {
    const invalid = await handleRequest(request('leaderboards.evidenceParts', {...args, parts: [...names, other]}), unread);
    assert.equal(invalid.status, 400);
  }
});

test('an evidence board and page version written in upper case match the lowercase replica ids', /** Upper-case ids in the request, lowercase ids in the query. */ async () => {
  const board = '01234567-89ab-4cde-8fab-0123456789ab';
  const version = 'abcdef00-0000-4000-8000-0000000000aa';
  const page = {benchmarkId: taskId, groupId: null, partitionId: null};
  const part = JSON.stringify(['pageEvidence', version, taskId]);
  const response = await handleRequest(request('leaderboards.evidence', {page, pageId: version.toUpperCase(), boardId: board.toUpperCase(), part}));
  const ast: QueryAST = (await response.json()).queries[0].ast;
  requireScalar(ast, 'board_id', '=', board);
  requireScalar(requirePageKeys(ast, ['board_id']), 'page_id', '=', version);
});

test('an evidence part cannot name another page version or a board document part', async () => {
  const page = {benchmarkId: taskId, groupId: null, partitionId: null};
  for (const part of [JSON.stringify(['pageEvidence', deniedId, taskId]), '["board"]']) {
    const response = await handleRequest(request('leaderboards.evidence', {page, pageId, boardId: deniedId, part}), unread);
    assert.equal(response.status, 400);
  }
});

test('each evidence query of a batch is matched on its own page version', /** Two evidence queries in one request, each with its own page id. */ async () => {
  const page = {benchmarkId: taskId, groupId: null, partitionId: null};
  const versions = [pageId, 'abcdef00-0000-4000-8000-0000000000bb'];
  const body = ['transform', versions.map(/** One evidence query per page version. */ (version, i) => ({id: `q${i}`, name: 'leaderboards.evidence',
    args: [{page, pageId: version, boardId: taskId, part: JSON.stringify(['pageEvidence', version, 'row'])}]}))];
  const input = new Request('http://localhost/query', {method: 'POST', headers: {Authorization: `Bearer ${TOKEN}`}, body: JSON.stringify(body)});
  const result = await (await handleRequest(input)).json();
  for (const [i, version] of versions.entries()) requireScalar(requirePageKeys(result.queries[i].ast, ['board_id']), 'page_id', '=', version);
});

test('a leaderboard page opens by its stored keys, for any viewer', /** A benchmark group's page row, key-matched. */ async () => {
  const response = await handleRequest(request('leaderboards.page', {benchmarkId: taskId}));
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
  const response = await handleRequest(request('leaderboards.page', {benchmarkId: taskId, groupId: deniedId, partitionId: 'sha256:x'}));
  const ast = (await response.json()).queries[0].ast;
  requireScalar(ast, 'group_id', '=', deniedId);
  requireScalar(ast, 'partition_id', '=', 'sha256:x');
  requirePageKeys(ast, ['board_id', 'page_id']);
});

test('an oversized leaderboard selection is refused before the stored list is read', async () => {
  const response = await handleRequest(request('leaderboards.page', {benchmarkId: taskId, partitionId: 'x'.repeat(257)}), unread);
  assert.equal(response.status, 400);
});

test('a client that still sends a comparison query is refused before the stored list is read', async () => {
  const response = await handleRequest(request('comparisons.page', {benchmarkId: taskId}), unread);
  assert.equal(response.status, 400);
});


/** The handler serves only a name with an arguments row, so a query missing its row would be refused for every viewer. */
test('every query has an arguments row, and no schema table is a grant or epoch table', async () => {
  const {schema} = await import('../src/schema.ts');
  assert.doesNotMatch(JSON.stringify(schema.tables), /sync_read_grants|sync_authorization_epoch|comparison_reads/);
  assert.deepEqual(Object.keys(KEYED_QUERIES).sort(), privateNames().sort());
});

/** One canonical member page: keyset, filters and the task-key gate, with no database. */
test('canonical member pages are keyset, filtered and task-keyed', /** The query AST carries the page contract. */ async () => {
  const datasetId = '00000000-0000-4000-8000-0000000000cc';
  const response = await handleRequest(request('canonicalBenchmarks.tasks', {
    datasetId, after: 2, limit: 3, q: 'two words', domain: 'commerce', category: 'analysis',
  }));
  assert.equal(response.status, 200);
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'canonical_dataset_task_members');
  requireScalar(ast, 'dataset_id', '=', datasetId);
  requireScalar(ast, 'ordinal', '>', 2);
  requireScalar(ast, 'domain', '=', 'commerce');
  requireScalar(ast, 'category', '=', 'analysis');
  const searches = conjuncts(ast.where).filter(/** One LIKE per search word. */ (condition) => condition.type === 'simple' && condition.op === 'LIKE');
  assert.deepEqual(searches.map(/** The word patterns. */ (condition) => condition.right?.value), ['%two%', '%words%']);
  requireExists(ast, 'task_keys', ['task_id'], ['task_id']);

  const count = await handleRequest(request('canonicalBenchmarks.taskCount', { datasetId, after: 2, limit: 3, q: 'two words' }));
  assert.equal(count.status, 200);
  const countAst: QueryAST = (await count.json()).queries[0].ast;
  assert.equal(countAst.table, 'canonical_dataset_task_members');
  assert.equal(conjuncts(countAst.where).some(condition => condition.left?.name === 'ordinal'), false);

  const attachedViewer = (ast as QueryAST & {related?: {subquery: QueryAST}[]}).related?.find(
    related => related.subquery.table === 'canonical_task_viewer_counts',
  )?.subquery;
  assert.ok(attachedViewer, 'canonicalBenchmarks.tasks must attach viewerCounts');
  requireScalar(attachedViewer, 'key', 'IN', [`user:${ACCOUNT}`]);

  const adminResponse = await handleRequest(request('canonicalBenchmarks.tasks', { datasetId, limit: 3 }),
    {secret: SECRET, held: async () => ({keys: ['audience:public', 'audience:evidence', `user:${ACCOUNT}`], role: 'admin'})});
  assert.equal(adminResponse.status, 200);
  const adminAst = (await adminResponse.json()).queries[0].ast as QueryAST & {related?: {subquery: QueryAST}[]};
  const adminViewer = adminAst.related?.find(related => related.subquery.table === 'canonical_task_viewer_counts')?.subquery;
  assert.ok(adminViewer);
  requireScalar(adminViewer, 'key', 'IN', ['audience:evidence', `user:${ACCOUNT}`]);
});

/** The member search splits and lowers `q` as `catalog_search.split_words` does, keeping punctuation-free U+FEFF. */
test('canonical member page and count match the pinned words literally, keyed and cursor-free', async () => {
  const datasetId = '00000000-0000-4000-8000-0000000000cd';
  const q = 'Ab\u0000ab\u0085﻿';
  for (const name of ['canonicalBenchmarks.tasks', 'canonicalBenchmarks.taskCount']) {
    const response = await handleRequest(request(name, {datasetId, after: 4, limit: 3, q}));
    assert.equal(response.status, 200);
    const ast: QueryAST = (await response.json()).queries[0].ast;
    const searches = conjuncts(ast.where).filter(/** Every comparison on the stored search text. */ (condition) =>
      condition.type === 'simple' && condition.left?.name === 'search_text');
    assert.deepEqual(searches.map(/** Operator and pattern. */ (condition) => [condition.op, condition.right?.value]),
      [['LIKE', '%ab%'], ['LIKE', '%﻿%']]);
    requireExists(ast, 'task_keys', ['task_id'], ['task_id']);
    const ordinal = conjuncts(ast.where).some(/** The keyset cursor. */ (condition) => condition.left?.name === 'ordinal');
    assert.equal(ordinal, name === 'canonicalBenchmarks.tasks');
  }
});

/** A page past REST's list maximum is not a page of the benchmark task view. */
test('a canonical member page past the list maximum is refused before the stored list is read', /** Refuse a page past the list maximum before the stored list is read. */ async () => {
  const datasetId = '00000000-0000-4000-8000-0000000000cc';
  let reads = 0;
  const held = /** Count a permission read and answer it, so a missed refusal returns 200. */ async () => {
    reads += 1;
    return {keys: KEYS, role: 'contributor'};
  };
  const over = await handleRequest(request('canonicalBenchmarks.tasks', {datasetId, limit: 501}), {secret: SECRET, held});
  assert.equal(over.status, 400);
  assert.equal(reads, 0);
  const counted = await handleRequest(request('canonicalBenchmarks.taskCount', {datasetId, limit: 501}), {secret: SECRET, held});
  assert.equal(counted.status, 400);
  assert.equal(reads, 0);
  const page = await handleRequest(request('canonicalBenchmarks.tasks', {datasetId, limit: 500}));
  assert.equal(page.status, 200);
});

/** A board's parts follow one of its `analyze_board_keys` rows the viewer holds, so each part is read and sent once. */
test('board parts open under one of the board\'s stored keys and nothing else, never its evidence parts', async () => {
  const response = await handleRequest(request('analyzeBoards.parts', {boardId: taskId}));
  assert.equal(response.status, 200);
  const ast = (await response.json()).queries[0].ast as QueryAST & {limit?: number; related?: NonNullable<Predicate['related']>[]};
  assert.equal(ast.table, 'analyze_board_keys');
  requireScalar(ast, 'board_id', '=', taskId);
  requireScalar(ast, 'key', 'IN', KEYS);
  assert.equal(ast.limit, 1, 'one key row carries the parts');
  assert.equal(conjuncts(ast.where).some(condition => condition.type === 'or'), false, 'a board opens by nothing else');
  const parts = ast.related?.find(related => related.subquery.table === 'analyze_board_parts');
  assert.ok(parts, 'the board\'s parts follow the key row');
  assert.deepEqual(parts.correlation, {parentField: ['board_id'], childField: ['board_id']});
  requireScalar(parts.subquery, 'part', 'NOT LIKE', '["pageEvidence"%');
  requireScalar(parts.subquery, 'part', 'NOT LIKE', '["task_values"%');
  const malformed = await handleRequest(request('analyzeBoards.parts', {boardId: 'not-a-board'}));
  assert.equal(malformed.status, 400);
});

/** The first view and the values are the whole reads with fewer parts: the same root row, guards and limit, sent to Zero alike. */
test('the first view and the values open exactly as the whole board and the shared answer do', async () => {
  for (const [whole, names, args] of [['parts', ['view', 'values'], {boardId: taskId}], ['publicSelection', ['publicView', 'publicValues'], {benchmarkId, groupId: taskId}],
    ['publicSelection', ['publicView', 'publicValues'], {benchmarkId, settingsId: taskId}]] as const) {
    /** The query's root, its parts left out. */
    const root = async (name: string) => {
      const response = await handleRequest(request(`analyzeBoards.${name}`, args));
      assert.equal(response.status, 200, name);
      const {related, ...rest} = (await response.json()).queries[0].ast as QueryAST & {related?: unknown[]};
      return rest;
    };
    const expected = await root(whole);
    requireScalar(expected, 'key', 'IN', KEYS);
    for (const name of names) assert.deepEqual(await root(name), expected, name);
  }
});

/** The selection's shared answer: its own row under a held key, both boards' parts beside it, never a board id from the caller. */
test('a public selection opens its shared answer and both boards\' parts under one held key', async () => {
  for (const [args, guards] of [
    [{benchmarkId, settingsId: taskId}, [['settings_id', '=', taskId]]],
    [{benchmarkId, groupId: taskId}, [['group_id', '=', taskId], ['is_default', '=', true]]],
    [{benchmarkId, groupId: taskId, partitionId: ''}, [['group_id', '=', taskId], ['is_default', '=', true]]],
    [{benchmarkId, groupId: taskId, partitionId: 'p-1'}, [['group_id', '=', taskId], ['partition_id', '=', 'p-1']]],
  ] as const) {
    const response = await handleRequest(request('analyzeBoards.publicSelection', args));
    assert.equal(response.status, 200);
    const ast = (await response.json()).queries[0].ast as QueryAST & {limit?: number; related?: NonNullable<Predicate['related']>[]};
    assert.equal(ast.table, 'public_analyze_boards');
    requireScalar(ast, 'benchmark_id', '=', benchmarkId);
    for (const [column, op, value] of guards) requireScalar(ast, column, op, value);
    requireScalar(ast, 'key', 'IN', KEYS);
    assert.equal(ast.limit, 1);
    assert.equal(conjuncts(ast.where).some(condition => condition.type === 'or'), false, 'a selection opens by nothing else');
    const related = (ast.related ?? []).filter(item => item.subquery.table === 'analyze_board_parts');
    assert.deepEqual(related.map(item => item.correlation).sort((a, b) => a.parentField[0].localeCompare(b.parentField[0])),
      [{parentField: ['board_id'], childField: ['board_id']}, {parentField: ['judge_board_id'], childField: ['board_id']}]);
    for (const parts of related) for (const hidden of ['["pageEvidence"%', '["task_values"%']) requireScalar(parts.subquery, 'part', 'NOT LIKE', hidden);
  }
});

test('a public selection\'s stored outcome opens by the same selection and a held key, with no parts', async () => {
  for (const [args, guards] of [
    [{benchmarkId, settingsId: taskId}, [['settings_id', '=', taskId]]],
    [{benchmarkId, groupId: taskId}, [['group_id', '=', taskId], ['is_default', '=', true]]],
    [{benchmarkId, groupId: taskId, partitionId: ''}, [['group_id', '=', taskId], ['is_default', '=', true]]],
    [{benchmarkId, groupId: taskId, partitionId: 'p-1'}, [['group_id', '=', taskId], ['partition_id', '=', 'p-1']]],
  ] as const) {
    const response = await handleRequest(request('analyzeBoards.publicState', args));
    assert.equal(response.status, 200);
    const ast = (await response.json()).queries[0].ast as QueryAST & {limit?: number; related?: unknown[]};
    assert.equal(ast.table, 'public_analyze_states');
    requireScalar(ast, 'benchmark_id', '=', benchmarkId);
    for (const [column, op, value] of guards) requireScalar(ast, column, op, value);
    requireScalar(ast, 'key', 'IN', KEYS);
    assert.equal(ast.limit, 1);
    assert.equal(conjuncts(ast.where).some(condition => condition.type === 'or'), false, 'a selection opens by nothing else');
    assert.equal(ast.related, undefined);
  }
});

test('a public selection naming a board, both a setup and a group, or neither is refused before the stored list is read', async () => {
  for (const name of ['analyzeBoards.publicSelection', 'analyzeBoards.publicView', 'analyzeBoards.publicValues', 'analyzeBoards.publicState']) {
    for (const args of [{benchmarkId, boardId: taskId}, {benchmarkId, settingsId: taskId, groupId: taskId}, {benchmarkId}, {settingsId: taskId},
      {benchmarkId: 'not-a-benchmark', settingsId: taskId}, {benchmarkId, settingsId: taskId, key: 'audience:signed_in'}]) {
      assert.equal((await handleRequest(request(name, args), unread)).status, 400, `${name} ${JSON.stringify(args)}`);
    }
  }
});

test('an authorized selection opens its grant and state in priority order with bench_owner exclusion', async () => {
  const ownerKeys = [...KEYS, `bench_owner:${benchmarkId}`, `bench:${benchmarkId}`, 'bench:other', 'org_member:org-1', 'audience:evidence'];
  const expectedKeys = ownerKeys.filter(/** Owner drops own share and org-member keys. */ key => key !== `bench:${benchmarkId}` && !key.startsWith('org_member:'));
  for (const [args, guards] of [
    [{ownerKind: 'benchmark', ownerId: benchmarkId, settingsId: taskId}, [['settings_id', '=', taskId]]],
    [{ownerKind: 'benchmark', ownerId: benchmarkId, groupId: taskId}, [['group_id', '=', taskId], ['is_default', '=', true]]],
    [{ownerKind: 'benchmark', ownerId: benchmarkId, groupId: taskId, partitionId: ''}, [['group_id', '=', taskId], ['is_default', '=', true]]],
    [{ownerKind: 'benchmark', ownerId: benchmarkId, groupId: taskId, partitionId: 'p-1'}, [['group_id', '=', taskId], ['partition_id', '=', 'p-1']]],
  ] as const) {
    for (const [name, table] of [['analyzeBoards.grantSelection', 'analyze_board_grants'], ['analyzeBoards.grantView', 'analyze_board_grants'],
      ['analyzeBoards.grantValues', 'analyze_board_grants'], ['analyzeBoards.grantState', 'analyze_board_states']] as const) {
      const response = await handleRequest(request(name, args), access(ownerKeys));
      assert.equal(response.status, 200, name);
      const ast = (await response.json()).queries[0].ast as QueryAST & {limit?: number; orderBy?: [string, string][]; related?: NonNullable<Predicate['related']>[]};
      assert.equal(ast.table, table, name);
      requireScalar(ast, 'owner_kind', '=', 'benchmark');
      requireScalar(ast, 'owner_id', '=', benchmarkId);
      for (const [column, op, value] of guards) requireScalar(ast, column, op, value);
      requireScalar(ast, 'key', 'IN', expectedKeys);
      assert.deepEqual(ast.orderBy?.slice(0, 2), [['priority', 'asc'], ['key', 'asc']], name);
      assert.equal(ast.limit, 1, name);
      if (name === 'analyzeBoards.grantState') assert.equal(ast.related, undefined);
      else assert.ok((ast.related ?? []).some(/** Parts follow the grant row. */ item => item.subquery.table === 'analyze_board_parts'), name);
    }
  }
  for (const name of ['analyzeBoards.grantSelection', 'analyzeBoards.grantView', 'analyzeBoards.grantValues', 'analyzeBoards.grantState']) {
    for (const bad of [
      {ownerKind: 'benchmark', ownerId: benchmarkId, boardId: taskId},
      {ownerKind: 'benchmark', ownerId: benchmarkId, settingsId: taskId, groupId: taskId},
      {ownerKind: 'other', ownerId: benchmarkId, settingsId: taskId},
      {ownerKind: 'benchmark', ownerId: benchmarkId, settingsId: taskId, key: 'user:x'},
    ]) {
      assert.equal((await handleRequest(request(name, bad), unread)).status, 400, `${name} ${JSON.stringify(bad)}`);
    }
  }
});

for (const [query, owner, table] of [['leaderboards.modelPage', 'benchmark', 'analyze_model_stats'], ['leaderboards.datasetModelPage', 'dataset', 'analyze_dataset_model_stats']] as const) {
  test(`${query} reads its ${owner} setup's stored page by the page's stored keys`, /** The setup's row in its owner kind's table, key-matched. */ async () => {
    const response = await handleRequest(request(query, {settingsId: taskId}));
    assert.equal(response.status, 200);
    const ast: QueryAST = (await response.json()).queries[0].ast;
    assert.equal(ast.table, table);
    requireScalar(ast, 'settings_id', '=', taskId);
    requirePageKeys(ast, ['board_id', 'page_id']);
  });
}

/** Both source queries filter their own table by the source and join `run_group_keys` on the viewer's stored keys. */
test('a source list and its id list open by the groups\' stored keys', async () => {
  const datasetId = '00000000-0000-4000-8000-0000000000aa';
  for (const [name, table] of [['runGroups.forSource', 'run_group_summaries'], ['runGroups.idsForSource', 'run_groups']] as const) {
    const response = await handleRequest(request(name, {datasetId}));
    assert.equal(response.status, 200);
    const ast: QueryAST = (await response.json()).queries[0].ast;
    assert.equal(ast.table, table);
    requireScalar(ast, 'dataset_id', '=', datasetId);
    requireScalar(requireExists(ast, 'run_group_keys', ['group_id'], ['group_id']), 'key', 'IN', KEYS);
    assert.equal(conjuncts(ast.where).some(condition => condition.type === 'or'), false, `${name} opens by nothing else`);
  }
});

/** The child row is reached only through a listed group, so its columns open by that group's keys and by nothing else. */
test('a benchmark\'s activity list opens by the groups\' stored keys and attaches each group\'s activity row', async () => {
  const customBenchmarkId = '00000000-0000-4000-8000-0000000000bb';
  const response = await handleRequest(request('runGroups.activityForSource', {customBenchmarkId}));
  assert.equal(response.status, 200);
  const ast: QueryAST & {related?: Predicate['related'][]} = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'run_groups');
  requireScalar(ast, 'custom_benchmark_id', '=', customBenchmarkId);
  requireScalar(requireExists(ast, 'run_group_keys', ['group_id'], ['group_id']), 'key', 'IN', KEYS);
  assert.equal(conjuncts(ast.where).length, 2, 'a group with no activity row stays listed');
  assert.equal(ast.related?.length, 1);
  assert.equal(ast.related[0]!.subquery.table, 'run_group_activity');
  assert.deepEqual(ast.related[0]!.correlation, {parentField: ['group_id'], childField: ['group_id']});
});

/** Only a custom benchmark has activity rows, so any other argument is refused before the list is read. */
test('the activity list refuses a dataset, an extra argument and an id that is no UUID', async () => {
  const customBenchmarkId = '00000000-0000-4000-8000-0000000000bb';
  for (const args of [{datasetId: customBenchmarkId}, {customBenchmarkId, datasetId: customBenchmarkId}, {customBenchmarkId, keys: ['audience:evidence']}, {customBenchmarkId: 'all'}, {}]) {
    assert.equal((await handleRequest(request('runGroups.activityForSource', args), unread)).status, 400, JSON.stringify(args));
  }
});

/** A share or the operator audience opens another person's group, so the own list matches the submitter's key alone. */
test('an own list opens only by the viewer\'s own key, whatever else the stored list holds', async () => {
  const customBenchmarkId = '00000000-0000-4000-8000-0000000000bb';
  const keys = [...KEYS, 'audience:evidence', `bench:${customBenchmarkId}`, 'user:someone-else'];
  const response = await handleRequest(request('runGroups.ownForSource', {customBenchmarkId}), access(keys));
  assert.equal(response.status, 200);
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'run_group_summaries');
  requireScalar(ast, 'custom_benchmark_id', '=', customBenchmarkId);
  requireScalar(requireExists(ast, 'run_group_keys', ['group_id'], ['group_id']), 'key', 'IN', [`user:${ACCOUNT}`]);
});

/** The owner's own rows are the token's account: no argument names another, and no stored key opens them. */
test('the profile, keys and repositories open by the token subject alone', async () => {
  const {asts} = await runsAsts([{name: 'viewer.profile', args: {}}, {name: 'apiKeys.own', args: {}}, {name: 'repoSources.own', args: {}}, {name: 'gatewayCallDeletions.own', args: {}}]);
  for (const [ast, column] of [[asts[0], 'user_id'], [asts[1], 'user_id'], [asts[2], 'owner_id'], [asts[3], 'user_id']] as const) {
    requireScalar(ast, column, '=', ACCOUNT);
    assert.equal(keyTests(ast, 'IN').length, 0, `${ast.table} opens by no stored key`);
  }
  assert.equal(asts[2].related?.find(related => related.subquery.table === 'repo_benchmarks') !== undefined, true, 'the repository links follow their own source');
  assert.equal(asts[2].limit, undefined, 'the repository list carries no limit');
  assert.equal(asts[3].table, 'gateway_call_deletions');
  assert.equal((await handleRequest(request('gatewayCallDeletions.own', {userId: 'someone-else'}), unread)).status, 400);
  assert.equal((await handleRequest(request('gatewayCallDeletions.own', {}, ''))).status, 401);
});

test('vault queries use the token account and refuse a caller-supplied owner', /** Authorize the owner lists and deployment options without an owner argument. */ async () => {
  const {asts} = await runsAsts([{name: 'vault.credentials', args: {}}, {name: 'vault.options', args: {}}, {name: 'vault.endpoints', args: {}}]);
  assert.equal(asts[0].table, 'user_credentials');
  requireScalar(asts[0], 'user_id', '=', ACCOUNT);
  requireScalar(asts[0], 'revoked_at', 'IS', null);
  assert.equal(asts[1].table, 'credential_vault_options');
  requireScalar(asts[1], 'id', '=', 'deployment');
  assert.equal(asts[2].table, 'vault_endpoint_rows');
  requireScalar(asts[2], 'user_id', '=', ACCOUNT);
  requireScalar(asts[2], 'revoked_at', 'IS', null);
  for (const name of ['vault.credentials', 'vault.options', 'vault.endpoints']) {
    assert.equal((await handleRequest(request(name, {userId: 'someone-else'}), unread)).status, 400);
    assert.equal((await handleRequest(request(name, {}, ''))).status, 401);
  }
});

test('a dataset page, named by its dataset and group, opens by its stored keys', /** A dataset group's page row, key-matched. */ async () => {
  const response = await handleRequest(request('leaderboards.datasetPage', {datasetId: taskId, groupId: deniedId}));
  assert.equal(response.status, 200);
  const ast = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'analyze_dataset_stats');
  requireScalar(ast, 'dataset_id', '=', taskId);
  requireScalar(ast, 'group_id', '=', deniedId);
  requirePageKeys(ast, ['board_id', 'page_id']);
});

test('a dataset page without its group is refused before the stored list is read', async () => {
  const response = await handleRequest(request('leaderboards.datasetPage', {datasetId: taskId}), unread);
  assert.equal(response.status, 400);
});

test('a source list naming both sources, or neither, is refused before the stored list is read', async () => {
  for (const args of [{}, {datasetId: taskId, customBenchmarkId: taskId}]) {
    const response = await handleRequest(request('runGroups.forSource', args), unread);
    assert.equal(response.status, 400);
  }
});

const benchmarkId = '00000000-0000-4000-8000-0000000000b1';
const runCursor = {jobId: deniedId, submittedAt: 5, statusRank: 1, hasReward: true, bestReward: 0.5};
type RunAST = QueryAST & {orderBy?: [string, string][]; limit?: number; start?: {row: Record<string, unknown>; exclusive: boolean};
  related?: {subquery: QueryAST}[]};

/** Transform queries the stored list answers, as Zero posts them for a viewer holding *keys* (or *viewer*); as one request. */
async function runsAsts(asked: {name: string; args: unknown}[], keys: string[] = KEYS, viewer = access(keys)) {
  const response = await handleRequest(new Request('http://localhost/query', {method: 'POST', headers: {Authorization: `Bearer ${TOKEN}`},
    body: JSON.stringify(['transform', asked.map(({name, args}, i) => ({id: `q${i}`, name, args: [args]}))])}), viewer);
  assert.equal(response.status, 200);
  return {asts: (await response.json()).queries.map((query: {ast: RunAST}) => query.ast) as RunAST[]};
}

const KEY_TABLES = ['run_list_keys', 'run_group_keys', 'task_keys', 'trial_keys', 'analyze_board_keys', 'analyze_page_keys', 'analyze_reader_page_grants', 'campaign_keys', 'custom_benchmark_keys'];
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

/** Every list a row's own `key` is tested against, whichever alternative holds the test. */
const keyLists = (condition?: Predicate): unknown[] => condition?.type === 'simple'
  ? condition.op === 'IN' && condition.left?.name === 'key' ? [condition.right?.value] : [] : (condition?.conditions ?? []).flatMap(keyLists);

const everyRunsQuery = [{name: 'runs.list', args: {}}, {name: 'runs.active', args: {}}, {name: 'runs.byIds', args: {jobIds: [taskId]}},
  {name: 'runs.byFamily', args: {family: 'acme/sort'}}];
const everyGroupQuery = [{name: 'runGroups.reviewEvents', args: {groupId: taskId}}, {name: 'runGroups.forSource', args: {datasetId: taskId}},
  {name: 'runGroups.idsForSource', args: {customBenchmarkId: benchmarkId}}, {name: 'runGroups.ownForSource', args: {customBenchmarkId: benchmarkId}},
  {name: 'runGroups.activityForSource', args: {customBenchmarkId: benchmarkId}}];

test('the stored role reaches the org queries, so a lab viewer gets none', /** The handler passes the role it read, not a client gate. */ async () => {
  const {asts: [lab]} = await runsAsts([{name: 'organizations.named', args: {}}], KEYS, access(KEYS, 'lab'));
  assert.equal(lab.table, 'orgs');
  assert.ok(conjuncts(lab.where).some(/** The impossible name condition the denied query adds. */ condition =>
    condition.left?.name === 'name' && condition.right?.value === ''), 'a lab viewer must get the empty org query');
  const {asts: [member]} = await runsAsts([{name: 'organizations.named', args: {}}], KEYS, access(KEYS, 'contributor'));
  assert.equal(member.table, 'orgs');
  assert.ok(conjuncts(member.where).some(/** The viewer's own membership EXISTS. */ condition =>
    condition.type === 'correlatedSubquery' && condition.related?.subquery.table === 'org_members'), 'a contributor must get the membership query');
});

test('own and shared benchmark lists keep the authenticated audience and REST order', async () => {
  const own = 'customBenchmarks.own';
  const shared = 'customBenchmarks.shared';
  const ask = [own, shared].map(/** Request each list without a client-supplied identity. */ name => ({name, args: {}}));
  for (const [role, keys] of [['contributor', [...KEYS, `bench:${benchmarkId}`]], ['admin', ['audience:evidence', `user:${ACCOUNT}`]]] as const) {
    const held = [...keys];
    const {asts: [owned, received]} = await runsAsts(ask, held, access(held, role));
    for (const ast of [owned, received]) {
      assert.equal(ast.table, 'custom_benchmarks');
      requireScalar(ast, 'archived_at', 'IS', null);
      requireScalar(requireExists(ast, 'custom_benchmark_keys', ['benchmark_id'], ['benchmark_id']), 'key', 'IN', held);
      assert.deepEqual(ast.orderBy?.slice(0, 2), [['updated_at', 'desc'], ['name', 'asc']]);
      assert.ok(!conjuncts(ast.where).some(/** A deleting row still belongs to the REST list until it is archived or removed. */ condition =>
        condition.left?.name === 'deletion_started_at'));
    }
    requireScalar(owned, 'owner_id', '=', ACCOUNT);
    requireScalar(received, 'owner_id', '!=', ACCOUNT);
    requireScalar(requireExists(received, 'custom_benchmark_shares', ['benchmark_id'], ['benchmark_id']), 'user_id', '=', ACCOUNT);
  }
  for (const name of [own, shared]) {
    assert.equal((await handleRequest(request(name, {userId: 'someone-else'}), unread)).status, 400);
  }
});

/** The stored list is the whole grant: no runs query opens a row by anything else. */
test('a runs query is open to the viewer\'s stored keys and nothing else', async () => {
  const keys = ['audience:public', `user:${ACCOUNT}`, `bench:${benchmarkId}`];
  const {asts} = await runsAsts(everyRunsQuery, keys);
  for (const ast of asts) {
    assert.equal(ast.table, 'run_list_rows');
    requireOpenTo(ast, keys);
  }
});

const readerPages = [
  {name: 'leaderboards.readerPage', args: {benchmarkId}},
  {name: 'leaderboards.readerModelPage', args: {benchmarkId, settingsId: taskId}},
];
const readerVersion = ['board_id', 'page_id', 'benchmark_id'];
const readerKey = `bench:${benchmarkId}`;
const memberKey = `org_member:${deniedId}`;

/** Transform the pages, a Standard panel and a Model batch for the same account. */
async function readerAsts(keys: string[]) {
  const part = JSON.stringify(['pageEvidence', pageId, 'row']);
  const ref = {readerBenchmarkId: benchmarkId, boardId: deniedId, pageId};
  const {asts} = await runsAsts([...readerPages,
    {name: 'leaderboards.evidence', args: {...ref, page: {benchmarkId}, part}},
    {name: 'leaderboards.evidenceParts', args: {...ref, page: {settingsId: taskId, owner: 'benchmark'}, parts: [part]}},
  ], keys, {secret: SECRET, held: /** A generation captured with this permission list. */ async () => ({keys, role: 'contributor', permissionsGeneration: 17})});
  return asts;
}

test('reader pages and evidence require a live direct share outside the shared organization', /** Check the exact version and the viewer on every path. */ async () => {
  const asts = await readerAsts([...KEYS, readerKey, memberKey]);
  assert.deepEqual(asts.map(/** The table for each query. */ ast => ast.table),
    ['analyze_reader_group_stats', 'analyze_reader_model_stats', 'analyze_board_parts', 'analyze_board_parts']);
  const partition = ['benchmark_id', 'group_id', 'partition_id'];
  const stamp = asts[0].related?.find(/** The owner contributes its build time alone. */ relation => relation.subquery.table === 'analyze_group_stats');
  assert.deepEqual(stamp, {correlation: {parentField: partition, childField: partition}, system: 'client',
    subquery: {table: 'analyze_group_stats', alias: 'ownerComputedAt', where: {type: 'simple', op: 'IS NOT',
      left: {type: 'column', name: 'page_id'}, right: {type: 'literal', value: null}}}, aggregate: {fn: 'max', field: 'computed_at'}});
  for (const [i, ast] of asts.entries()) {
    const join = i < 2 ? readerVersion : ['board_id'];
    const grant = requireExists(ast, 'analyze_reader_page_grants', join, join);
    requireScalar(grant, 'benchmark_id', '=', benchmarkId);
    requireScalar(grant, 'key', 'IN', [readerKey]);
    const share = requireExists(grant, 'custom_benchmark_shares', ['benchmark_id'], ['benchmark_id']);
    requireScalar(share, 'user_id', '=', ACCOUNT);
    requireScalar(requireExists(share, 'users', ['user_id'], ['user_id']), 'permissions_generation', '=', 17);
    const benchmark = requireExists(grant, 'custom_benchmarks', ['benchmark_id'], ['benchmark_id']);
    requireScalar(benchmark, 'owner_id', '!=', ACCOUNT);
    requireScalar(benchmark, 'visibility', '!=', 'public');
    requireScalar(benchmark, 'archived_at', 'IS', null);
    requireScalar(benchmark, 'deletion_started_at', 'IS', null);
    const excluded = conjuncts(benchmark.where).find(/** Only matching shared organizations close the reader path. */
      c => c.op === 'NOT EXISTS' && c.related?.subquery.table === 'custom_benchmark_keys');
    assert.deepEqual(excluded?.related?.correlation, {parentField: ['benchmark_id'], childField: ['benchmark_id']});
    requireScalar(excluded!.related!.subquery, 'key', 'IN', [memberKey]);
    if (i < 2) {
      const related = ast.related?.find(/** The updating flag comes from the same grant. */ relation => relation.subquery.table === 'analyze_reader_page_grants');
      assert.deepEqual(related?.subquery.where, grant.where);
    } else {
      requireScalar(ast, 'board_id', '=', deniedId);
      requireScalar(grant, 'page_id', '=', pageId);
      requireExists(grant, asts[i - 2].table, readerVersion, readerVersion);
    }
  }
});

test('owners, operators and unrelated sharees cannot open reader pages or evidence', /** Owner key order must never change the result. */ async () => {
  const owner = `bench_owner:${benchmarkId}`;
  for (const extra of [[owner, readerKey], [readerKey, owner], [readerKey, 'audience:evidence'], [`bench:${taskId}`]]) {
    for (const ast of await readerAsts([...KEYS, ...extra])) {
      const join = ast.table === 'analyze_board_parts' ? ['board_id'] : readerVersion;
      requireScalar(requireExists(ast, 'analyze_reader_page_grants', join, join), 'key', 'IN', []);
    }
  }
});

/** The list is read for every transform, so a transform that kept an earlier one's keys would leave a revoked share readable. */
test('a key taken from the stored list between two transforms is gone from the second, for every keyed query', async () => {
  const asked = [...everyRunsQuery, {name: 'jobs.viewport', args: {jobIds: [taskId]}}, ...everyGroupQuery, {name: 'tasks.display', args: {taskId}},
    {name: 'trials.display', args: {trialId: taskId}}, {name: 'trials.seatScores', args: {trialId: taskId}}, {name: 'analyzeBoards.parts', args: {boardId: taskId}},
    {name: 'analyzeBoards.view', args: {boardId: taskId}}, {name: 'analyzeBoards.values', args: {boardId: taskId}},
    {name: 'analyzeBoards.publicView', args: {benchmarkId, settingsId: taskId}}, {name: 'analyzeBoards.publicValues', args: {benchmarkId, settingsId: taskId}},
    {name: 'analyzeBoards.publicSelection', args: {benchmarkId, settingsId: taskId}}, {name: 'analyzeBoards.publicState', args: {benchmarkId, groupId: taskId}},
    {name: 'analyzeBoards.grantView', args: {ownerKind: 'benchmark', ownerId: benchmarkId, settingsId: taskId}}, {name: 'analyzeBoards.grantValues', args: {ownerKind: 'benchmark', ownerId: benchmarkId, settingsId: taskId}},
    {name: 'analyzeBoards.grantSelection', args: {ownerKind: 'benchmark', ownerId: benchmarkId, settingsId: taskId}}, {name: 'analyzeBoards.grantState', args: {ownerKind: 'benchmark', ownerId: benchmarkId, groupId: taskId}}, {name: 'viewer.generation', args: {}},
    {name: 'viewer.profile', args: {}}, {name: 'apiKeys.own', args: {}}, {name: 'apiKeys.runs', args: {prefix: 'key-a'}}, {name: 'gatewayCallDeletions.own', args: {}}, {name: 'repoSources.own', args: {}}, {name: 'repoSources.imports', args: {sourceId: taskId}}, {name: 'agentVerdicts.list', args: {plugin: false}}, {name: 'agentPickCards.own', args: {}}, {name: 'judgeSources.own', args: {}},
    {name: 'vault.credentials', args: {}}, {name: 'vault.options', args: {}}, {name: 'vault.endpoints', args: {}},
    {name: 'plugins.sources', args: {plugin: 'alert-triage'}}, {name: 'plugins.cards', args: {}}, {name: 'plugins.picks', args: {}},
    {name: 'plugins.serviceCredentials', args: {}}, {name: 'plugins.settings', args: {}}, {name: 'plugins.roleSettings', args: {}},
    {name: 'plugins.runs', args: {plugin: 'run-analysis'}}, {name: 'plugins.conversations', args: {plugin: 'run-analysis'}},
    {name: 'harnesses.catalog', args: {}},
    ...readerPages, {name: 'leaderboards.page', args: {benchmarkId}}, {name: 'leaderboards.datasetPage', args: {datasetId: taskId, groupId: deniedId}},
    {name: 'leaderboards.modelPage', args: {settingsId: taskId}}, {name: 'leaderboards.datasetModelPage', args: {settingsId: taskId}},
    {name: 'leaderboards.evidenceParts', args: {page: {benchmarkId}, pageId, boardId: taskId, parts: [JSON.stringify(['pageEvidence', pageId, 'row'])]}},
    {name: 'leaderboards.evidence', args: {page: {benchmarkId, groupId: null, partitionId: null}, pageId, boardId: taskId, part: JSON.stringify(['pageEvidence', pageId, 'row'])}},
    {name: 'campaigns.get', args: {campaignId: taskId}}, {name: 'campaigns.viewport', args: {campaignIds: [taskId, deniedId]}},
    {name: 'campaigns.tasks', args: {campaignId: taskId}}, {name: 'campaigns.comparison', args: {campaignId: taskId}}, {name: 'campaigns.list', args: {}},
    {name: 'people.names', args: {userIds: [ACCOUNT]}},
    {name: 'organizations.named', args: {}}, {name: 'organizations.github', args: {}}, {name: 'githubOrganizations.own', args: {}},
    {name: 'billingOrganizations.usable', args: {}}, {name: 'billingOrganizations.detail', args: {organizationId: taskId}},
    {name: 'activity.inFlight', args: {}}, {name: 'activity.inFlightDeltas', args: {}}, {name: 'activity.launches', args: {}},
    {name: 'datasetPipelines.definitions', args: {limit: 50}}, {name: 'datasetPipelines.definitionCount', args: {}},
    {name: 'datasetPipelines.runs', args: {limit: 25}}, {name: 'datasetPipelines.runCount', args: {}},
    {name: 'customBenchmarks.rounds', args: {benchmarkId}}, {name: 'customBenchmarks.authorizedRounds', args: {benchmarkId}},
    {name: 'customBenchmarks.get', args: {benchmarkId}}, {name: 'customBenchmarks.community', args: {}},
    {name: 'customBenchmarks.own', args: {}}, {name: 'customBenchmarks.shared', args: {}},
    {name: 'customBenchmarks.members', args: {benchmarkId, limit: 50}},
    {name: 'customBenchmarks.memberCount', args: {benchmarkId}},
    {name: 'customBenchmarks.memberForkFacts', args: {benchmarkId, taskIds: [taskId]}},
    {name: 'customBenchmarks.memberDocuments', args: {benchmarkId, taskIds: [taskId]}},
    {name: 'search.word', args: {word: 'finance'}}, {name: 'search.facets', args: {axes: ['app', 'domain']}},
    {name: 'search.keyedTasks', args: {}}, {name: 'search.members', args: {members: [{datasetId: taskId, ordinal: 0}]}},
    {name: 'search.tasks', args: {ids: [taskId]}}, {name: 'search.benchmarks', args: {ids: [taskId]}},
    {name: 'datasets.list', args: {}}, {name: 'datasets.get', args: {datasetId: taskId}},
    {name: 'datasets.facets', args: {}}, {name: 'datasets.facetSummaries', args: {}},
    {name: 'datasets.facetCounts', args: {domainKey: 'finance_accounting', capabilityKey: null}},
    {name: 'datasets.facetState', args: {}},
    {name: 'datasets.viewerOnlyFacetMemberCount', args: {}}, {name: 'datasets.searchWord', args: {word: 'playwright'}},
    {name: 'datasets.rounds', args: {datasetId: taskId}},
    {name: 'canonicalBenchmarks.tasks', args: {datasetId: taskId, limit: 50}}, {name: 'canonicalBenchmarks.taskCount', args: {datasetId: taskId}},
    {name: 'canonicalBenchmarks.taskFacets', args: {datasetId: taskId, field: 'domain'}},
    {name: 'canonicalBenchmarks.membersByOrdinals', args: {datasetId: taskId, ordinals: [1]}}];
  assert.deepEqual(asked.map(query => query.name).sort(), Object.keys(KEYED_QUERIES).sort());
  // The own run-group list uses the viewer's own key. The reads below need no permission keys.
  // The Activity tables filter `owner_key` directly; that test is elsewhere, not an EXISTS on a key table.
  const noKeys = ['viewer.generation', 'viewer.profile', 'apiKeys.own', 'apiKeys.runs', 'gatewayCallDeletions.own', 'repoSources.own', 'repoSources.imports', 'people.names', 'agentVerdicts.list', 'agentPickCards.own', 'judgeSources.own',
    'vault.credentials', 'vault.options', 'vault.endpoints', 'plugins.sources', 'plugins.cards', 'plugins.picks',
    'plugins.serviceCredentials', 'plugins.settings', 'plugins.roleSettings',
    'plugins.runs', 'plugins.conversations', 'harnesses.catalog', 'datasets.list', 'datasets.get', 'search.benchmarks', 'search.word', 'search.facets',
    'datasets.facets', 'datasets.facetSummaries', 'datasets.facetCounts', 'datasets.facetState', 'datasets.searchWord', 'datasets.rounds',
    'organizations.named', 'organizations.github', 'githubOrganizations.own',
    'billingOrganizations.usable', 'billingOrganizations.detail',
    'activity.inFlight', 'activity.inFlightDeltas', 'activity.launches',
    'datasetPipelines.definitions', 'datasetPipelines.definitionCount', 'datasetPipelines.runs', 'datasetPipelines.runCount'];
  const dualKeyQueries = new Set(['customBenchmarks.members', 'customBenchmarks.memberCount', 'customBenchmarks.memberForkFacts', 'customBenchmarks.memberDocuments']);
  const expected = /** The keys each query opens to while the stored list is *held*. */ (held: string[]) =>
    asked.map(query => {
      if (noKeys.includes(query.name)) return [];
      if (held.includes('audience:signed_in')) {
        if (query.name === 'canonicalBenchmarks.taskFacets') return [];
      } else {
        if (query.name === 'search.keyedTasks') return [[]];
        if (query.name === 'search.members') return [];
      }
      if (readerPages.some(/** Reader pages narrow the list to this benchmark. */ page => page.name === query.name)) return [held.filter(/** The matching direct share. */ key => key === readerKey)];
      if (dualKeyQueries.has(query.name)) return [held, held];
      // The root's keys for the activity, the root's and the grade's for the score, the subject's and the root's for the link.
      if (query.name === 'trials.seatScores') return Array(5).fill(held);
      if (query.name === 'runGroups.ownForSource') return [[`user:${ACCOUNT}`]];
      if (query.name === 'customBenchmarks.authorizedRounds') return [`user:${ACCOUNT}`, `bench:${benchmarkId}`].filter(key => held.includes(key)).map(key => [key]);
      return [held];
    });
  const kept = ['audience:public', `user:${ACCOUNT}`];
  let stored: string[];
  const viewer = {secret: SECRET, held: /** The list as it is stored when a transform reads it. */ async () => ({keys: stored, role: 'contributor', permissionsGeneration: 17})};
  const opened = /** The keys each keyed query opens its rows to, in one transform. */ async () =>
    (await runsAsts(asked, undefined, viewer)).asts.map((ast, index) => {
      if (asked[index]?.name === 'plugins.serviceCredentials') {
        assert.equal(ast.table, 'user_plugin_credentials');
        requireScalar(ast, 'user_id', '=', ACCOUNT);
      }
      if (ast.table === 'authorized_benchmark_rounds') return keyLists(ast.where);
      // Each seat-score part is its own alternative, and every trial it names is tested inside it.
      if (ast.table === 'trial_seat_score_parts') return conjuncts(ast.where).filter(c => c.type === 'or').flatMap(parts => parts.conditions ?? [])
        .flatMap(where => keyTests({...ast, where}, 'IN')).map(condition => keyTest(condition)!.right?.value);
      const viaExists = keyTests(ast, 'IN').map(condition => keyTest(condition)!.right?.value);
      if (viaExists.length > 0) return viaExists;
      return ['benchmark_facet_viewer_only_counts', 'public_benchmark_rounds', 'analyze_board_keys', 'public_analyze_boards', 'public_analyze_states', 'analyze_board_grants', 'analyze_board_states'].includes(ast.table)
        ? conjuncts(ast.where)
          .filter(/** Match a direct root `key IN` filter on a key-rooted read. */ c => c.type === 'simple' && c.op === 'IN' && c.left?.name === 'key')
          .map(/** Extract the viewer key list tested on the root table. */ c => c.right?.value)
        : [];
    });
  for (const base of [kept, [...kept, 'audience:signed_in']]) {
    stored = [...base, `bench:${benchmarkId}`];
    assert.deepEqual(await opened(), expected(stored));
    stored = base;
    assert.deepEqual(await opened(), expected(base));
  }
  stored = [];
  const revoked = await handleRequest(request('plugins.serviceCredentials', {}), viewer);
  assert.equal(revoked.status, 401);
  assert.deepEqual(await revoked.json(), {error: 'Unauthorized'});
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
test('a batch of runs and jobs queries makes no network call', async t => {
  const fetched = t.mock.method(globalThis, 'fetch', /** Any call is counted. */ async () => Response.error());
  const {asts} = await runsAsts([{name: 'runs.list', args: {scope: {customBenchmarkId: benchmarkId}}},
    {name: 'runs.active', args: {scope: {customBenchmarkId: benchmarkId.toUpperCase()}}}, {name: 'runs.byIds', args: {jobIds: [taskId]}},
    {name: 'jobs.viewport', args: {jobIds: [taskId]}}]);
  assert.deepEqual(asts.map(ast => ast.table), ['run_list_rows', 'run_list_rows', 'run_list_rows', 'job_submissions']);
  assert.equal(fetched.mock.callCount(), 0);
});

/** The acceptance target of STA-72: a page's run group queries cost no call to Python. */
test('a batch of run group queries makes no network call', async t => {
  const fetched = t.mock.method(globalThis, 'fetch', /** Any call is counted. */ async () => Response.error());
  const {asts} = await runsAsts(everyGroupQuery);
  assert.deepEqual(asts.map(ast => ast.table), ['run_group_review_events', 'run_group_summaries', 'run_groups', 'run_group_summaries', 'run_groups']);
  assert.equal(fetched.mock.callCount(), 0);
});

/** The row a tab watches to learn its list changed: the token's own account, whatever a client asks for. */
test('the viewer generation query reads the signed-in account\'s own counter row', async () => {
  const {asts} = await runsAsts([{name: 'viewer.generation', args: {}}]);
  assert.equal(asts.length, 1);
  assert.equal(asts[0].table, 'users');
  assert.deepEqual(conjuncts(asts[0].where).map(condition => [condition.left?.name, condition.op, condition.right?.value]), [['user_id', '=', ACCOUNT]]);
  assert.equal(asts[0].limit, 1);
  const named = await handleRequest(new Request('http://localhost/query', {method: 'POST', headers: {Authorization: `Bearer ${TOKEN}`},
    body: JSON.stringify(['transform', [{id: 'q0', name: 'viewer.generation', args: [{userId: 'someone-else'}]}]])}), access(KEYS));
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
    (await handleRequest(request('people.names', args, token), viewer)).status;
  for (const args of [{}, {userIds: []}, {userIds: ['']}, {userIds: [7]}, {userIds: 'dev-admin'}, {userIds: ['dev-admin'], role: 'admin'}]) {
    assert.equal(await ask(args), 400, JSON.stringify(args));
  }
  // A visitor with no token, and a deactivated account, whose stored list is empty.
  assert.equal(await ask({userIds: ['dev-admin']}, ''), 401);
  assert.equal(await ask({userIds: ['dev-admin']}, TOKEN, access([])), 401);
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

test('Run scores use the current stored keys and one benchmark', /** Exercise the registered transform across key loss. */ async () => {
  const name = 'customBenchmarks.rounds';
  const args = {benchmarkId};
  assert.equal((await handleRequest(request(name, args, ''))).status, 401);
  assert.equal((await handleRequest(request(name, args), access([]))).status, 401);
  assert.equal((await handleRequest(request(name, {...args, keys: KEYS}))).status, 400);
  assert.equal((await handleRequest(request(name, {benchmarkId: 'bad'}))).status, 400);
  for (const keys of [KEYS, [`user:${ACCOUNT}`]]) {
    const {asts: [ast]} = await runsAsts([{name, args}], keys);
    assert.equal(ast.table, 'public_benchmark_rounds');
    requireScalar(ast, 'benchmark_id', '=', benchmarkId);
    requireScalar(ast, 'key', 'IN', keys);
    assert.equal(ast.limit, 1);
    assert.deepEqual(ast.related ?? [], []);
  }
});

type StoredRow = Record<string, unknown>;
/** Whether *row* passes *condition*, following each EXISTS into the replicated *tables*. */
function passes(row: StoredRow, condition: Predicate | undefined, tables: Record<string, StoredRow[]>): boolean {
  if (!condition) return true;
  if (condition.type === 'and') return condition.conditions!.every(inner => passes(row, inner, tables));
  if (condition.type === 'or') return condition.conditions!.some(inner => passes(row, inner, tables));
  if (condition.type === 'simple') {
    const value = row[condition.left!.name], wanted = condition.right!.value;
    if (condition.op === 'IN') return (wanted as unknown[]).includes(value);
    assert.equal(condition.op, '=');
    return value === wanted;
  }
  assert.equal(condition.op, 'EXISTS');
  const {correlation, subquery} = condition.related!;
  return tables[subquery.table]!.some(child => correlation.parentField.every((field, index) => row[field] != null && row[field] === child[correlation.childField[index]!])
    && passes(child, subquery.where, tables));
}

test('authorized Run scores serve each reader their own highest grant while its share or membership stands', /** Evaluate the server's own filter over stored rows. */ async () => {
  const name = 'customBenchmarks.authorizedRounds';
  const args = {benchmarkId};
  assert.equal((await handleRequest(request(name, args, ''))).status, 401);
  assert.equal((await handleRequest(request(name, args), access([]))).status, 401);
  assert.equal((await handleRequest(request(name, {...args, keys: KEYS}))).status, 400);
  assert.equal((await handleRequest(request(name, {benchmarkId: 'bad'}))).status, 400);
  const [own, share, member, foreign, evidence] = [`user:${ACCOUNT}`, `bench:${benchmarkId}`, `org_member:${taskId}`, `org_member:${deniedId}`, 'audience:evidence'];
  /** One stored grant of this benchmark. */
  const grant = (priority: number, key: string, organization_id: string | null = null): StoredRow => ({benchmark_id: benchmarkId, priority, key, organization_id});
  const grants = [grant(1, 'user:someone-else'), grant(1, own), grant(2, evidence), grant(3, share), grant(4, member, taskId), grant(4, foreign, deniedId)];
  const shares = [{benchmark_id: benchmarkId, user_id: ACCOUNT}, {benchmark_id: taskId, user_id: ACCOUNT}, {benchmark_id: benchmarkId, user_id: 'someone-else'}];
  const memberships = [{organization_id: taskId, user_id: ACCOUNT}, {organization_id: deniedId, user_id: 'someone-else'}];
  /** The grants a viewer holding *keys* may match, in served order. */
  const served = async (keys: string[], custom_benchmark_shares: StoredRow[] = shares, organization_members: StoredRow[] = memberships) => {
    const {asts: [ast]} = await runsAsts([{name, args}], keys);
    assert.equal(ast.table, 'authorized_benchmark_rounds');
    requireScalar(ast, 'benchmark_id', '=', benchmarkId);
    assert.equal(ast.limit, 1);
    assert.deepEqual((ast as unknown as {orderBy: unknown[]}).orderBy.slice(0, 2), [['priority', 'asc'], ['key', 'asc']]);
    assert.deepEqual(ast.related ?? [], []);
    return grants.filter(row => passes(row, ast.where, {custom_benchmark_shares, organization_members})).map(row => row.key);
  };
  const reader = ['audience:signed_in', own, share, member, foreign];
  assert.deepEqual(await served(reader), [own, share, member], 'a membership opens only its own organization\'s grant');
  assert.deepEqual(await served(reader, shares.slice(1)), [own, member], 'a revoked share closes before the keys refresh');
  assert.deepEqual(await served(reader, shares, memberships.slice(1)), [own, share], 'a removed member closes before the keys refresh');
  assert.deepEqual(await served([...reader, `bench_owner:${benchmarkId}`]), [own], 'an owner never reads a sharee\'s or a member\'s page');
  assert.deepEqual(await served([...reader, `bench_owner:${taskId}`]), [own, share, member], 'owning another benchmark changes nothing');
  assert.deepEqual(await served([own, evidence, share, member]), [own, evidence], 'an operator reads their own page or the evidence page');
  assert.deepEqual(await served(['user:someone-else', 'bench:someone-else']), [], 'a key that names nobody here opens nothing');
});

/** The client holds no keys, so its own evaluation must not drop rows the server already authorized. */
test('a client evaluating without the server keys keeps the rows the server synced', async () => {
  const {mustGetQuery} = await import('@rocicorp/zero');
  const {handleQueryRequest} = await import('@rocicorp/zero/server');
  const {schema} = await import('../src/schema.ts');
  const result = await handleQueryRequest({schema, userID: 'verified-account', query: new URLSearchParams(),
    body: ['transform', [{id: 'q1', name: 'runs.list', args: [{scope: {customBenchmarkId: benchmarkId}}]},
      {id: 'q2', name: 'jobs.viewport', args: [{jobIds: [taskId]}]}, {id: 'q3', name: 'runGroups.forSource', args: [{datasetId: taskId}]},
      {id: 'q4', name: 'analyzeBoards.parts', args: [{boardId: taskId}]},
      {id: 'q5', name: 'customBenchmarks.rounds', args: [{benchmarkId}]}, {id: 'q6', name: 'customBenchmarks.authorizedRounds', args: [{benchmarkId}]}]],
    handler: (name, args) => mustGetQuery(queries, name).fn({args, ctx: {userId: 'verified-account'}})});
  const [ast, jobs, groups, board, rounds, authorized] = (result as unknown as {queries: {ast: QueryAST}[]}).queries.map(query => query.ast);
  // No viewer keys, so the one key test left is the scope's, under any key the server may have synced the row by.
  assert.deepEqual(keyTests(ast, 'IN'), []);
  const scopes = conjuncts(ast.where).filter(condition => condition.related?.subquery.table === 'run_list_keys');
  assert.deepEqual(scopes.map(condition => [condition.related!.subquery.where!.type, condition.related!.subquery.where!.conditions!.map(inner => [inner.op, inner.right?.value])]),
    [['or', [['IN', [`cb:${benchmarkId}`, `cb:open:${benchmarkId}`]], ['LIKE', `cb:org_member:%:${benchmarkId}`]]]]);
  assert.deepEqual(requiredKeys(ast), []);
  assert.deepEqual(keyTests(jobs, 'IN'), []);
  assert.deepEqual(keyTests(groups, 'IN'), []);
  assert.deepEqual(keyTests(board, 'IN'), []);
  for (const page of [rounds, authorized]) {
    requireScalar(page, 'benchmark_id', '=', benchmarkId);
    assert.equal(conjuncts(page.where).length, 1);
  }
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

/** The few runs in flight drive each key check, scoped or not, rather than one key driving through every run it holds. */
test('the runs in flight read by their status rank, both ends, and drive every key check', async () => {
  const {asts} = await runsAsts([{name: 'runs.active', args: {}}, {name: 'runs.active', args: {scope: {customBenchmarkId: benchmarkId}}},
    {name: 'runs.active', args: {scope: {datasetId: benchmarkId}, submittedBy: 'someone'}}]);
  for (const active of asts) {
    requireScalar(active, 'status_rank', '>=', 1);
    requireScalar(active, 'status_rank', '<=', 2);
    const checks = [...keyTests(active, 'IN'), ...keyTests(active, '=')];
    assert.ok(checks.length > 0, 'the strip checks the stored keys');
    assert.deepEqual(checks.map(check => check.flip), checks.map(() => false));
  }
});

/** Each key check of a runs list, as the key or keys it tests and how it joins. */
const keyJoinsOf = (ast: QueryAST) => [...keyTests(ast, '='), ...keyTests(ast, 'IN')].map(check => [keyTest(check)!.right?.value, check.flip]);

/** On 2026-12-09 the planner started RandomBench's list from its 7,693-run key, and an estimate from each key's share of the runs missed that Apex V1.1's were older. */
test('a runs list starts from its key holding fewest runs unless reading in window order fills a window within that many', async () => {
  const asked: string[][] = [], walked: [RunWalk, number][] = [], dataset = '00000000-0000-4000-8000-0000000000d1';
  const counts: RunCountReader = {
    keys: /** The benchmark holds 9,000 runs, the dataset 3,000 and the submitter 3. */ async keys => {
      asked.push(keys);
      return {[`cb:open:${benchmarkId}`]: 9000, [`dataset:${dataset}`]: 3000, [`user:${ACCOUNT}`]: 3};
    },
    fills: /** The benchmark's runs fill a window read newest first; the dataset's, all older, do not. */ async (walks, keys) => {
      assert.deepEqual(keys, KEYS);
      walked.push(...walks.map(({walk, within}): [RunWalk, number] => [walk, within]));
      return walks.map(({walk}) => walk.sets[0][0] !== `dataset:${dataset}`);
    },
  };
  const scope = {customBenchmarkId: benchmarkId};
  const unsized = [{statuses: ['failed']}, {gradedOnly: true}, {scope: {...scope, taskId: benchmarkId}}, {sort: 'status'}];
  const {asts: [mine, all, recent, old, plain, ...filtered]} = await runsAsts([{name: 'runs.list', args: {scope, submittedBy: ACCOUNT}},
    {name: 'runs.list', args: {scope}}, {name: 'runs.list', args: {scope, since: 1}}, {name: 'runs.list', args: {scope: {datasetId: dataset, grouped: false}}},
    {name: 'runs.list', args: {}}, ...unsized.map(args => ({name: 'runs.list', args: {scope, ...args}}))], KEYS, {...access(), counts});
  assert.deepEqual(asked, [[`cb:open:${benchmarkId}`, `user:${ACCOUNT}`, `dataset:${dataset}`]], 'every list\'s keys are counted in one read');
  const walk = {order: 'desc', since: undefined, start: undefined, grouped: undefined, includePurged: false};
  assert.deepEqual(walked, [[{...walk, sets: [[`cb:open:${benchmarkId}`]]}, 9000], [{...walk, sets: [[`cb:open:${benchmarkId}`]], since: 1}, 9000],
    [{...walk, sets: [[`dataset:${dataset}`]], grouped: false}, 3000]], 'each walk stops at its fewest key\'s count, and a key holding under a window needs none');
  assert.deepEqual(keyJoinsOf(mine), [[`cb:open:${benchmarkId}`, false], [`user:${ACCOUNT}`, true], [KEYS, false]]);
  assert.deepEqual(keyJoinsOf(all), [[`cb:open:${benchmarkId}`, false], [KEYS, false]], 'the runs, read newest first, start the whole benchmark');
  assert.deepEqual(keyJoinsOf(recent), keyJoinsOf(all));
  assert.deepEqual(keyJoinsOf(old), [[`dataset:${dataset}`, true], [KEYS, false]], 'the key starts a dataset tab whose ungrouped runs are older than a window\'s walk');
  assert.deepEqual(keyJoinsOf(plain), [[KEYS, undefined]], 'a list naming no key of its own leaves the planner to choose');
  for (const [n, ast] of filtered.entries()) {
    assert.deepEqual(keyJoinsOf(ast), [[`cb:open:${benchmarkId}`, undefined], [KEYS, undefined]], `${JSON.stringify(unsized[n])} is not the walk's to size`);
  }
});

/** A request can name one list twice, or lists whose arguments parse alike, and each distinct walk is read once however many share it. */
test('lists that share a walk read it once', async () => {
  const walked: number[] = [], scope = {customBenchmarkId: benchmarkId};
  const counts: RunCountReader = {
    keys: /** The benchmark holds more than a window. */ async () => ({[`cb:open:${benchmarkId}`]: 9000}),
    fills: /** Every walk fills a window. */ async walks => walks.map(({within}) => (walked.push(within), true)),
  };
  const chosen = await runDrivers(counts, [{scope}, {scope, sort: 'submittedAt'}, {scope}, {scope, since: 1}], {userId: 'someone', keys: KEYS});
  assert.deepEqual(walked, [9000, 9000], 'the three lists with no since share one walk, and the one with since reads its own');
  assert.deepEqual(Object.values(chosen ?? {}), [null, null]);
});

/** A count takes as long as its key's runs, the viewer's or not, so a list filtered by a submitter or agent key the viewer does not hold
 *  is left to the planner and no count sizes it; the viewer's own submitter key and the scope's are still counted. */
test('only keys the viewer holds size a list by its submitter or agent', async () => {
  const asked: string[][] = [], scope = {customBenchmarkId: benchmarkId};
  const counts: RunCountReader = {
    keys: /** Record the keys asked, each holding more than a window. */ async keys => (asked.push(keys), Object.fromEntries(keys.map(key => [key, 9000]))),
    fills: /** No walk fills a window. */ async walks => walks.map(() => false),
  };
  const lists = [{scope, submittedBy: ACCOUNT}, {scope, submittedBy: 'someone-else'}, {scope, agent: 'codex'}];
  const chosen = await runDrivers(counts, lists, {userId: ACCOUNT, keys: KEYS});
  assert.deepEqual(asked, [[`cb:open:${benchmarkId}`, `user:${ACCOUNT}`]], 'another submitter\'s key and an agent\'s key are never counted');
  assert.equal(Object.keys(chosen ?? {}).length, 1, 'only the viewer\'s own list is sized');
});

/** When a read fails, the list sends the query it sent before any count was read. */
test('a count or walk read that fails sends the planner\'s query, with no retry and one log line naming only the error', async t => {
  const logged = t.mock.method(console, 'error', () => {});
  const args = {scope: {customBenchmarkId: benchmarkId}, submittedBy: ACCOUNT};
  const asked = [{name: 'runs.list', args}, {name: 'runs.list', args: {...args, since: 1}}];
  const {asts: uncounted} = await runsAsts(asked);
  let reads = 0;
  const timedOut = Object.assign(new Error('canceling statement due to statement timeout'), {name: 'PostgresError', code: '57014'});
  /** A read the database ends. */
  const ended = async (): Promise<never> => {reads++; throw timedOut;};
  const held = /** Both keys hold more than a window, so the walk is read. */ async () => ({[`cb:open:${benchmarkId}`]: 9000, [`user:${ACCOUNT}`]: 900});
  const filled: RunCountReader['fills'] = /** Every walk fills a window. */ async walks => walks.map(() => true);
  for (const counts of [{keys: ended, fills: filled}, {keys: held, fills: ended}]) {
    const {asts: listed} = await runsAsts(asked, KEYS, {...access(), counts});
    assert.deepEqual(listed, uncounted);
  }
  assert.equal(reads, 2);
  assert.deepEqual(logged.mock.calls.map(call => call.arguments), Array(2).fill(['run count read failed:', '57014', 'PostgresError']));
});

/** On 2026-12-09 an Apex Runs load waited 8-9 s before Zero built any query; the `query request ms` line names the phase it waited in, with no id, key or account. */
test('a request logs one line of its phase times and counts, and a refused one only the phases it reached', async t => {
  const logged = t.mock.method(console, 'log', () => {});
  t.mock.method(console, 'error', () => {});
  const scope = {customBenchmarkId: benchmarkId};
  const counts: RunCountReader = {
    keys: /** The benchmark holds more than a window. */ async () => ({[`cb:open:${benchmarkId}`]: 9000}),
    fills: /** A walk that takes 30 ms and fills a window. */ () => new Promise(resolve => setTimeout(resolve, 30, [true])),
  };
  await runsAsts([{name: 'runs.list', args: {scope}}, {name: 'runs.active', args: {scope}}], KEYS, {...access(), counts});
  await handleRequest(request('runs.list', {scope}), {secret: SECRET, held: async () => {throw new Error('database unreachable');}, counts});
  const lines = logged.mock.calls.map(call => call.arguments);
  assert.deepEqual(lines.map(([label]) => label), ['query request ms', 'query request ms']);
  const [served, refused] = lines.map(([, times]) => JSON.parse(times as string));
  assert.deepEqual(Object.keys(served), ['queries', 'lists', 'walks', 'permission', 'count', 'walk', 'build', 'total']);
  assert.deepEqual([served.queries, served.lists, served.walks], [2, 1, 1]);
  // Review finding (a 30 ms timer against a 25 ms floor may flake) shown invalid: the floor leaves 5 ms below the timer for early
  // firing and rounding, and 40 repeated runs passed every time.
  assert.ok(served.walk >= 25 && served.total >= served.walk, `the walk's 30 ms is in walk and total: ${JSON.stringify(served)}`);
  assert.deepEqual(Object.keys(refused), ['queries', 'lists', 'walks', 'permission', 'total'], 'a 503 is built from no query');
  for (const line of lines.map(String)) {
    for (const name of [ACCOUNT, benchmarkId, ...KEYS]) assert.ok(!line.includes(name), `${name} stays out of the log`);
  }
});

/** Code rule 12: no cap without a recorded incident, so no id or value a caller names is cut. */
test('runs queries hold no size bound of their own: every id and every value a caller names is read', async () => {
  const {asts: [byIds, listed]} = await runsAsts([{name: 'runs.byIds', args: {jobIds: Array.from({length: 150}, () => taskId)}},
    {name: 'runs.list', args: {submittedBy: 's'.repeat(300), agent: 'a'.repeat(300)}}]);
  assert.equal(byIds.limit, undefined);
  assert.deepEqual(requiredKeys(listed), [`agent:${'a'.repeat(300)}`]);
  requireScalar(listed, 'submitted_by', '=', 's'.repeat(300));
});

/** A malformed query is refused before the stored list is read, so it can widen nothing. */
test('runs queries outside the expected shape are refused before the stored list is read', async () => {
  const bad: [string, unknown][] = [['runs.list', {sort: 'name'}], ['runs.list', {scope: {datasetId: 'x'}}], ['runs.list', {unknown: 1}],
    ['runs.list', {scope: {datasetId: taskId, customBenchmarkId: deniedId}}], ['runs.active', {scope: {datasetId: taskId, customBenchmarkId: deniedId}}],
    ['runs.list', {start: {jobId: taskId}}], ['runs.list', {statuses: []}], ['runs.active', {scope: {family: 'org/name'}}],
    ['runs.list', {scope: {family: 'org/name'}}],
    ['runs.byIds', {jobIds: []}], ['runs.byIds', {jobIds: ['x']}], ['jobs.viewport', {jobIds: []}], ['jobs.viewport', {jobIds: ['x']}]];
  for (const [name, args] of bad) {
    const response = await handleRequest(request(name, args), unread);
    assert.equal(response.status, 400, `${name} ${JSON.stringify(args)}`);
  }
});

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
  const response = await handleRequest(new Request('http://localhost/query', {method: 'POST', body: JSON.stringify(body)}));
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
    const response = await handleRequest(request('publicBenchmark.bytask', args, SIGNED_OUT));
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

test('every private query is refused signed out', async () => {
  const names = privateNames();
  assert.ok(names.length >= 10, 'the private tree must be read, not empty');
  for (const name of names) {
    const response = await handleRequest(request(name, {taskId}, SIGNED_OUT));
    assert.equal(response.status, 401, name);
  }
});

test('a signed-out request naming a public and a private query is refused whole', async () => {
  const body = ['transform', [{id: 'q1', name: 'publicBenchmark.page', args: []},
    {id: 'q2', name: 'tasks.display', args: [{taskId}]}]];
  const response = await handleRequest(new Request('http://localhost/query', {method: 'POST', body: JSON.stringify(body)}));
  assert.equal(response.status, 401);
});

test('an empty transform stays connected, so revalidation does not drop a visitor', async () => {
  const response = await handleRequest(new Request('http://localhost/query', {method: 'POST', body: '["transform",[]]'}));
  assert.equal(response.status, 200);
});

/** One transform request of *asked*, as Zero posts it, signed in with *token* or signed out with none. */
function transformBatch(asked: {id: string; name: string; args: unknown[]}[], token: string | null = TOKEN): Request {
  return new Request('http://localhost/query', {method: 'POST', headers: token ? {Authorization: `Bearer ${token}`} : {},
    body: JSON.stringify(['transform', asked])});
}
/** Signed-in `people.names` queries, one named account each. */
const namesBatch = (count: number, start = 0) => Array.from({length: count},
  (_, i) => ({id: `n${start + i}`, name: 'people.names', args: [{userIds: [`account-${start + i}`]}]}));
/** Signed-out `publicBenchmark.runs` queries, one chunk each. */
const publicRunsBatch = (count: number) => Array.from({length: count},
  (_, i) => ({id: `p${i}`, name: 'publicBenchmark.runs', args: [{listing, chunk: i}]}));

/** A signed-in transform above 100 named queries is answered: no count cap exists (Code rule 12, STA-888), and each query is still transformed on its own. */
test('a signed-in transform of 101 named queries is answered', async () => {
  const asked = namesBatch(101);
  const response = await handleRequest(transformBatch(asked));
  assert.equal(response.status, 200);
  const answered: {id: string; name: string; ast: QueryAST}[] = (await response.json()).queries;
  assert.deepEqual(answered.map(query => query.id), asked.map(query => query.id));
  for (const [i, query] of answered.entries()) {
    assert.equal(query.name, 'people.names');
    assert.equal(query.ast.table, 'users');
    requireScalar(query.ast, 'user_id', 'IN', [`account-${i}`]);
  }
});

/** The public path answers a transform above 100 named queries too: it had the same count cap (STA-888). */
test('a signed-out transform of 101 named queries is answered', async () => {
  const asked = publicRunsBatch(101);
  const response = await handleRequest(transformBatch(asked, null));
  assert.equal(response.status, 200);
  const answered: {id: string; name: string; ast: QueryAST}[] = (await response.json()).queries;
  assert.deepEqual(answered.map(query => query.id), asked.map(query => query.id));
  for (const [i, query] of answered.entries()) {
    assert.equal(query.name, 'publicBenchmark.runs');
    assert.equal(query.ast.table, 'public_benchmark_parts');
    requireScalar(query.ast, 'part', '=', `runs:${i}`);
  }
});

/** Past 100 queries the body bound, per-query argument checks and access handling are unchanged: no count cap stands in for them. */
test('a 101-query batch keeps its body bound, argument checks and access handling', async () => {
  const malformed = [...namesBatch(100), {id: 'bad', name: 'people.names', args: [{userIds: []}]}];
  const signedIn = await handleRequest(transformBatch(malformed));
  assert.equal(signedIn.status, 400);
  assert.deepEqual(await signedIn.json(), {error: 'Invalid query arguments'});
  const badPublicArgs = [...publicRunsBatch(100), {id: 'bad', name: 'publicBenchmark.runs', args: [{listing, chunk: 'x'}]}];
  const publicRefused = await handleRequest(transformBatch(badPublicArgs, null));
  assert.equal(publicRefused.status, 400);
  assert.deepEqual(await publicRefused.json(), {error: 'Invalid query arguments'});
  const privateLast = [...publicRunsBatch(100), {id: 'bad', name: 'tasks.display', args: [{taskId}]}];
  const signedOut = await handleRequest(transformBatch(privateLast, null));
  assert.equal(signedOut.status, 401);
  assert.deepEqual(await signedOut.json(), {error: 'Unauthorized'});
  const oversized = await handleRequest(new Request('http://localhost/query', {method: 'POST', body: 'x'.repeat(MAX_REQUEST_BYTES + 1)}));
  assert.equal(oversized.status, 413);
});

test('a runs chunk outside the expected shape is refused', async () => {
  for (const args of [{}, {chunk: 0}, {listing: 'x', chunk: 0}, {listing, chunk: -1}, {listing, chunk: 1.5}, {listing, chunk: '1'}, {listing, chunk: 1, extra: true}, {listing, chunk: 2 ** 60}]) {
    const response = await handleRequest(request('publicBenchmark.runs', args, SIGNED_OUT));
    assert.equal(response.status, 400, JSON.stringify(args));
  }
});

test('a page query outside the expected shape is refused', async () => {
  for (const args of [{}, {part: 'runs:0'}, {listing: 'x'}, {listing, extra: true}]) {
    const response = await handleRequest(request('publicBenchmark.page', args, SIGNED_OUT));
    assert.equal(response.status, 400, JSON.stringify(args));
  }
});

test('a cards query carrying arguments is refused', async () => {
  const response = await handleRequest(request('publicBenchmark.cards', {listing}, SIGNED_OUT));
  assert.equal(response.status, 400);
});

test('a signed-out body that is not a query request is refused as unauthorized', async () => {
  for (const body of ['not json', '{}', '["other",[]]']) {
    const response = await handleRequest(new Request('http://localhost/query', {method: 'POST', body}));
    assert.equal(response.status, 401, body);
  }
});

test('a signed-out body over the limit is refused before it is parsed', async () => {
  const response = await handleRequest(new Request('http://localhost/query', {method: 'POST', body: 'x'.repeat(MAX_REQUEST_BYTES + 1)}));
  assert.equal(response.status, 413);
});

test('a signed-in request cannot name a public query', async () => {
  const response = await handleRequest(request('publicBenchmark.page', {}));
  assert.equal(response.status, 400);
});

test('a trial\'s seat scores are refused to a visitor, a bad token and a deactivated account', async () => {
  const args = {trialId: taskId};
  assert.equal((await handleRequest(request('trials.seatScores', args, ''), unread)).status, 401);
  assert.equal((await handleRequest(request('trials.seatScores', args, 'not-a-token'), unread)).status, 401);
  assert.equal((await handleRequest(request('trials.seatScores', args), {secret: SECRET, held: async () => ({keys: [], role: ''})})).status, 401);
  assert.equal((await handleRequest(request('trials.seatScores', args), access(KEYS))).status, 200);
});

/** Pipeline lists have REST's signed-in audience; neither an anonymous nor a deactivated account can open them. */
test('pipeline windows and counts require a current signed-in account without an admin-only key', async () => {
  for (const [name, args] of [['datasetPipelines.definitions', {limit: 50}], ['datasetPipelines.runs', {limit: 25}],
    ['datasetPipelines.definitionCount', {}], ['datasetPipelines.runCount', {}]] as const) {
    assert.equal((await handleRequest(request(name, args, ''), unread)).status, 401, `${name} anonymous`);
    assert.equal((await handleRequest(request(name, args), {secret: SECRET, held: async () => ({keys: [], role: ''})})).status, 401, `${name} deactivated`);
    assert.equal((await handleRequest(request(name, args), {secret: SECRET, held: async () => ({keys: ['audience:public'], role: 'contributor'})})).status, 200, `${name} contributor`);
    assert.equal((await handleRequest(request(name, args), {secret: SECRET, held: async () => ({keys: ['audience:evidence'], role: 'admin'})})).status, 200, `${name} admin`);
  }
});

for (const [name, start, invalidCursors] of [
  ['datasetPipelines.definitions', {catalogDatasetId: 'Alpha', manifestPath: 'dataset.toml', definitionId: taskId}, [
    {catalogDatasetId: 'Alpha', manifestPath: 'dataset.toml'},
    {catalogDatasetId: 'Alpha', manifestPath: 'dataset.toml', definitionId: 'not-a-uuid'},
    {catalogDatasetId: 7, manifestPath: 'dataset.toml', definitionId: taskId},
    {catalogDatasetId: 'Alpha', manifestPath: 7, definitionId: taskId},
  ]],
  ['datasetPipelines.runs', {createdAt: 1000, runId: taskId}, [
    {createdAt: 1000}, {createdAt: 1000, runId: 'not-a-uuid'}, {createdAt: '1000', runId: taskId},
  ]],
] as const) {
  /** Malformed window arguments must be refused before consulting the signed-in viewer's permissions. */
  test(`${name} rejects malformed windows before permission lookup`, async () => {
    let permissionReads = 0;
    const access: Access = {secret: SECRET, held: /** Detect any permission lookup for malformed arguments. */ async () => {
      permissionReads += 1;
      throw new Error('malformed window reached permission lookup');
    }};
    const bad = [
      {}, {limit: 0}, {limit: -1}, {limit: 1.5}, {limit: '25'}, {limit: 25, unexpected: true},
      {limit: 25, start: null}, {limit: 25, start: {}}, {limit: 25, start: {...start, unexpected: true}},
      ...invalidCursors.map(/** Supply each malformed cursor in an otherwise valid window. */ cursor => ({limit: 25, start: cursor})),
    ];
    for (const args of bad) {
      const response = await handleRequest(request(name, args), access);
      const label = `${name} ${JSON.stringify(args)}`;
      assert.equal(permissionReads, 0, `${label} must not read permissions`);
      assert.equal(response.status, 400, label);
    }
  });
}

test('activity queries require owner keys, bound launch history to 30 days, and refuse arguments', /** Pin owner-key scoping and 30-day server cutoff on Activity count queries. */ async () => {
  const ownerAccess: Access = {secret: SECRET, held: async () => ({keys: [...KEYS, 'audience:owner'], role: 'admin'})};
  const nonOwnerAccess: Access = {secret: SECRET, held: async () => ({keys: ['audience:public', 'audience:signed_in', 'audience:evidence'], role: 'dev'})};
  for (const [name, table] of [
    ['activity.inFlight', 'activity_in_flight_counts'],
    ['activity.inFlightDeltas', 'activity_in_flight_deltas'],
    ['activity.launches', 'activity_launch_buckets'],
  ] as const) {
    assert.equal((await handleRequest(request(name, {days: 7}), unread)).status, 400, `${name} rejects args`);
    const ownerRes = await handleRequest(request(name, {}), ownerAccess);
    assert.equal(ownerRes.status, 200, `${name} owner`);
    const ownerAst: QueryAST = (await ownerRes.json()).queries[0].ast;
    assert.equal(ownerAst.table, table);
    requireScalar(ownerAst, 'owner_key', 'IN', [...KEYS, 'audience:owner']);

    const devRes = await handleRequest(request(name, {}), nonOwnerAccess);
    assert.equal(devRes.status, 200, `${name} non-owner`);
    const devAst: QueryAST = (await devRes.json()).queries[0].ast;
    requireScalar(devAst, 'owner_key', 'IN', ['audience:public', 'audience:signed_in', 'audience:evidence']);
    if (name === 'activity.launches') {
      const gePred = conjuncts(ownerAst.where).find(c => c.type === 'simple' && c.op === '>=' && c.left?.name === 'bucket_at');
      assert.ok(gePred && typeof gePred.right?.value === 'number', 'activity.launches must constrain bucket_at >= cutoff');
    }
  }
});

test('repoSources.imports validates args, refuses inactive viewers, and gates non-admins on owner_id', /** Verify arg bounds, 401 on empty keys, and role-based owner_id filtering including demotion. */ async () => {
  const sourceId = '11111111-1111-4111-8111-111111111111';
  for (const bad of [{}, {sourceId: 'not-a-uuid'}, {sourceId, manifestPath: ''}, {sourceId, limit: 0}, {sourceId, limit: 51}, {sourceId, extra: 1}]) {
    assert.equal((await handleRequest(request('repoSources.imports', bad), unread)).status, 400, JSON.stringify(bad));
  }
  const inactive: Access = {secret: SECRET, held: /** Deactivated user has empty keys. */ async () => ({keys: [], role: 'contributor'})};
  assert.equal((await handleRequest(request('repoSources.imports', {sourceId}), inactive)).status, 401);
  let currentRole = 'admin';
  const switching: Access = {secret: SECRET, held: /** Viewer whose stored role can be demoted. */ async () => ({keys: KEYS, role: currentRole})};
  /** Whether the AST constrains `repo_sources.owner_id` via correlated EXISTS. */
  const hasOwnerCheck = (ast: QueryAST): boolean => conjuncts(ast.where).some(
    /** Detect the owner_id EXISTS predicate on repo_sources. */ c => c.type === 'correlatedSubquery'
      && c.op === 'EXISTS' && c.related?.subquery.table === 'repo_sources'
      && conjuncts(c.related.subquery.where).some(/** Check owner_id equals the token account. */ p => p.type === 'simple' && p.left?.name === 'owner_id' && p.right?.value === ACCOUNT),
  );
  const adminRes = await handleRequest(request('repoSources.imports', {sourceId, manifestPath: 'se.toml'}), switching);
  assert.equal(adminRes.status, 200);
  const adminAst: QueryAST = (await adminRes.json()).queries[0].ast;
  assert.equal(adminAst.table, 'repo_imports');
  requireScalar(adminAst, 'source_id', '=', sourceId);
  requireScalar(adminAst, 'manifest_path', '=', 'se.toml');
  assert.equal(hasOwnerCheck(adminAst), false);
  // Demoting admin to contributor restores the repo_sources owner_id EXISTS gate.
  currentRole = 'contributor';
  const demotedRes = await handleRequest(request('repoSources.imports', {sourceId}), switching);
  assert.equal(demotedRes.status, 200);
  assert.equal(hasOwnerCheck((await demotedRes.json()).queries[0].ast), true);
  // Lab role is also non-admin and requires owner_id match.
  currentRole = 'lab';
  const labRes = await handleRequest(request('repoSources.imports', {sourceId}), switching);
  assert.equal(labRes.status, 200);
  assert.equal(hasOwnerCheck((await labRes.json()).queries[0].ast), true);
});

test('ranked search limits summaries to visible versions and current publications for the signed-in audience',
  /** Inspect the server transform sent to zero-cache for each surface. */
  async () => {
    const other = 'abcdef00-0000-0000-0000-000000000001';
    for (const [name, table, id, fields, metrics] of [
      ['search.tasks', 'tasks', 'task_id', ['task_id', 'digest'], 'task_search_metrics'],
      ['search.benchmarks', 'canonical_dataset_publications', 'dataset_id', ['dataset_id'], 'benchmark_search_metrics'],
    ] as const) {
      const args = {ids: [taskId, other.toUpperCase()]};
      const response = await handleRequest(request(name, args));
      assert.equal(response.status, 200, name);
      const ast: QueryAST & {related?: NonNullable<Predicate['related']>[]} = (await response.json()).queries[0].ast;
      assert.equal(ast.table, table);
      requireScalar(ast, id, 'IN', [taskId, other]);
      if (table === 'tasks') requireScalar(requireExists(ast, 'task_keys', ['task_id'], ['task_id']), 'key', 'IN', KEYS);
      else requireScalar(ast, 'is_current', '=', true);
      const expected = table === 'tasks' ? [metrics, 'task_search_mcps'] : [metrics];
      assert.deepEqual(ast.related?.map(/** Compare each published child. */ child => child.subquery.table).sort(), expected.sort());
      for (const child of ast.related!) {
        assert.deepEqual(child.correlation, {parentField: fields, childField: fields});
        if (child.subquery.table === metrics) requireScalar(child.subquery, 'audience', '=', 'signed_in');
      }

      assert.equal((await handleRequest(request(name, args, SIGNED_OUT))).status, 401);
      for (const forged of [{...args, audience: 'public'}, {...args, userId: ACCOUNT}, {ids: []}, {ids: ['malformed']}]) {
        assert.equal((await handleRequest(request(name, forged), unread)).status, 400);
      }
      const denied = await handleRequest(request(name, args), access(['audience:public']));
      requireScalar((await denied.json()).queries[0].ast, id, 'IN', []);
    }
  });

test('packed search takes canonical arguments and rejects viewer overrides', /** Exercise the authenticated wire validators. */ async () => {
  const member = {datasetId: taskId, ordinal: 0};
  for (const [name, valid, invalid] of [
    ['search.word', {word: 'δ2'}, [{word: ''}, {word: 'Finance'}, {word: 'two words'}, {word: 'two_words'}]],
    ['search.facets', {axes: ['app', 'band', 'capability', 'difficulty', 'domain', 'mcp', 'runtime', 'shared', 'superseded']},
      [{axes: []}, {axes: ['unknown']}, {axes: ['app', 'app']}, {axes: ['domain', 'app']}]],
    ['search.keyedTasks', {}, [{keys: ['audience:evidence']}]],
    ['search.members', {members: [member]}, [{members: []}, {members: [member, member]},
      {members: [{...member, ordinal: 1}, member]}, {members: [{...member, ordinal: -1}]},
      {members: [{...member, datasetId: 'bad'}]}, {members: [{...member, datasetId: benchmarkId.toUpperCase()}]},
      {members: [{...member, datasetId: benchmarkId}, member]}, {members: [{...member, taskId}]}]],
  ] as const) {
    const result = await handleRequest(request(name, valid));
    assert.equal(result.status, 200, name);
    if (name === 'search.members') {
      requireExists((await result.json()).queries[0].ast, 'tasks', ['task_id', 'task_digest'], ['task_id', 'digest']);
    }
    assert.equal((await handleRequest(request(name, valid, SIGNED_OUT))).status, 401, name);
    for (const args of [...invalid, {...valid, userId: ACCOUNT}, {...valid, audience: 'public'}]) {
      assert.equal((await handleRequest(request(name, args), unread)).status, 400, JSON.stringify(args));
    }
  }
});
