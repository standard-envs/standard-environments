import assert from 'node:assert/strict';
import test from 'node:test';
import {KEYS, access, handleRequest, signedToken, TOKEN} from './access.ts';

const datasetId = '00000000-0000-4000-8000-000000000001';
const benchmarkId = '00000000-0000-4000-8000-000000000003';
const taskId = '00000000-0000-4000-8000-000000000004';
type Predicate = {type: string; conditions?: Predicate[]};

/** Transform *asked* as a viewer of *role* and return each query's top-level conjuncts. */
async function conjunctsFor(role: string, asked: {name: string; args: unknown}[], token = TOKEN): Promise<Predicate[][]> {
  const response = await handleRequest(new Request('http://localhost/query', {method: 'POST', headers: {Authorization: `Bearer ${token}`},
    body: JSON.stringify(['transform', asked.map(({name, args}, i) => ({id: `q${i}`, name, args: [args]}))])}), access(KEYS, role));
  assert.equal(response.status, 200);
  const flatten = /** The conjuncts under an AND, or the one predicate. */ (where?: Predicate): Predicate[] =>
    where?.type === 'and' ? where.conditions!.flatMap(flatten) : where ? [where] : [];
  return (await response.json()).queries.map(/** One transformed query. */ (query: {ast: {where?: Predicate}}) => flatten(query.ast.where));
}

/** Whether a query carries the impossible condition that opens no row. */
const opensNothing = (conjuncts: Predicate[]): boolean => conjuncts.some(/** An OR with no branch. */ condition => condition.type === 'or' && condition.conditions!.length === 0);

const unscoped = [{name: 'runs.list', args: {}}, {name: 'runs.active', args: {}},
  {name: 'runs.list', args: {scope: {taskId}}}, {name: 'runs.active', args: {scope: {taskId, grouped: false}}}];
const scoped = [{name: 'runs.list', args: {scope: {datasetId}}}, {name: 'runs.active', args: {scope: {datasetId}}},
  {name: 'runs.list', args: {scope: {customBenchmarkId: benchmarkId}}}, {name: 'runs.active', args: {scope: {customBenchmarkId: benchmarkId, taskId}}}];

test('a viewer with no admin role is given no runs by a list or in-flight read naming no benchmark', /** The page's own read, and a task's alone, open nothing. */ async () => {
  for (const role of ['contributor', 'lab']) {
    for (const conjuncts of await conjunctsFor(role, unscoped)) assert.ok(opensNothing(conjuncts), `${role} reads no unscoped run`);
  }
});

test('an admin and a dev read the unscoped runs, as their stored role says', /** The all-runs list stays for operators. */ async () => {
  for (const role of ['admin', 'dev']) {
    for (const conjuncts of await conjunctsFor(role, unscoped)) assert.equal(opensNothing(conjuncts), false, `${role} reads every unscoped run`);
  }
});

test('a benchmark scope keeps a non-admin viewer on that benchmark runs', /** A benchmark Runs tab reads its own dataset or custom benchmark. */ async () => {
  for (const role of ['contributor', 'lab', 'admin']) {
    for (const conjuncts of await conjunctsFor(role, scoped)) assert.equal(opensNothing(conjuncts), false, `${role} reads a benchmark's runs`);
  }
});

test('search results and a task family stay readable to a non-admin viewer', /** Only the list and in-flight reads are admin-only. */ async () => {
  const asked = [{name: 'runs.byIds', args: {jobIds: [datasetId]}}, {name: 'runs.byFamily', args: {family: 'acme/sort'}}];
  for (const conjuncts of await conjunctsFor('contributor', asked)) assert.equal(opensNothing(conjuncts), false);
});

test('token claims cannot lift a stored non-admin role', /** The handler reads the role from storage, not from the token. */ async () => {
  const forged = signedToken({role: 'admin', keys: ['audience:evidence']});
  for (const conjuncts of await conjunctsFor('contributor', unscoped, forged)) assert.ok(opensNothing(conjuncts));
});
