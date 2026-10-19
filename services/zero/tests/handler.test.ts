import assert from 'node:assert/strict';
import test from 'node:test';
import {handleRequest} from '../src/handler.ts';

const taskId = '00000000-0000-4000-8000-000000000001';
const deniedId = '00000000-0000-4000-8000-000000000002';

/** Build the real Zero 1.9 transform wire request. */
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

test('named task queries carry server identity, live epoch, and allowed subset', async () => {
  const response = await handleRequest(request('tasks.viewport', {taskIds: [taskId, deniedId]}),
    'https://api.example.test', authorize());
  assert.equal(response.status, 200);
  const result = await response.json();
  assert.equal(result.userID, 'verified-account');
  const ast = JSON.stringify(result.queries[0].ast);
  assert.ok(ast.includes('sync_read_grants'));
  assert.ok(ast.includes('sync_authorization_epoch'));
  assert.ok(ast.includes('verified-account'));
  assert.ok(ast.includes('resource_kind'));
  assert.ok(ast.includes('"value":["' + taskId + '"]'));
});

test('prepared documents require the supported projector and scrub versions', async () => {
  const response = await handleRequest(request('trials.display', {trialId: taskId}),
    'https://api.example.test', authorize([{kind: 'trial', id: taskId}]));
  const result = await response.json();
  const ast = JSON.stringify(result.queries[0].ast);
  assert.ok(ast.includes('projector_version'));
  assert.ok(ast.includes('scrub_version'));
  assert.ok(ast.includes('scrub_generation'));
  assert.ok(ast.includes('display_scrub_generation'));
  assert.ok(ast.includes('scrub_owner_id'));
  assert.ok(ast.includes('ready'));
  assert.ok(ast.includes('sync_authorization_epoch'));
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
  assert.ok(JSON.stringify(result.queries[0].ast).includes('"value":[]'));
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
