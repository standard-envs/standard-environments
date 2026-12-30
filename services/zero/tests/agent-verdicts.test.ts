import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {handleQueryRequest} from '@rocicorp/zero/server';
import {queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';

// Review finding (PR #3475): the test title documents its callback, as in handler.test.ts.
test('verdict queries bind the viewer and join only their requested context', async () => {
  for (const userId of ['alice', 'bob']) for (const plugin of [false, true]) {
    const result = await handleQueryRequest({schema, userID: userId, query: new URLSearchParams(),
      body: ['transform', [{id: 'verdicts', name: 'agentVerdicts.list', args: [{plugin}]}]],
      handler: (query, args) => mustGetQuery(queries, query).fn({args, ctx: {userId}})});
    assert.ok(!Array.isArray(result) && 'queries' in result);
    const query = result.queries[0];
    assert.ok('ast' in query);
    const ast = query.ast;
    assert.equal(ast.table, 'agent_verdict_viewers');
    assert.deepEqual(ast.where, {type: 'simple', op: '=', left: {type: 'column', name: 'user_id'}, right: {type: 'literal', value: userId}});
    // One relation: an open page asks for this query by name, and its schema has no other table here.
    assert.equal(ast.related?.length, 1);
    const related = ast.related?.[0];
    assert.ok(related);
    assert.deepEqual(related.correlation, {parentField: ['user_id'], childField: ['user_id']});
    assert.equal(related.subquery.table, 'agent_verdicts');
    assert.deepEqual(related.subquery.where, {type: 'simple', op: '=', left: {type: 'column', name: 'context'}, right: {type: 'literal', value: plugin ? 'plugin' : 'trial'}});
    assert.deepEqual(related.subquery.orderBy, [['position', 'asc'], ['harness', 'asc']]);
  }
});

test('pick cards are read only through the viewer\'s own clean marker', async () => {
  for (const userId of ['alice', 'bob']) {
    const result = await handleQueryRequest({schema, userID: userId, query: new URLSearchParams(),
      body: ['transform', [{id: 'cards', name: 'agentPickCards.own', args: [{}]}]],
      handler: (query, args) => mustGetQuery(queries, query).fn({args, ctx: {userId}})});
    assert.ok(!Array.isArray(result) && 'queries' in result);
    const query = result.queries[0];
    assert.ok('ast' in query);
    const ast = query.ast;
    assert.equal(ast.table, 'agent_verdict_viewers');
    assert.deepEqual(ast.where, {type: 'and', conditions: [
      {type: 'simple', op: 'IS', left: {type: 'column', name: 'dirty_version'}, right: {type: 'literal', value: null}},
      {type: 'simple', op: '=', left: {type: 'column', name: 'user_id'}, right: {type: 'literal', value: userId}},
    ]});
    assert.deepEqual(ast.related?.map(related => [related.correlation, related.subquery.table]),
      [[{parentField: ['user_id'], childField: ['user_id']}, 'agent_pick_cards']]);
  }
});

test('judge sources are read only through the viewer\'s own marker with both marks clear', async () => {
  for (const userId of ['alice', 'bob']) {
    const result = await handleQueryRequest({schema, userID: userId, query: new URLSearchParams(),
      body: ['transform', [{id: 'judges', name: 'judgeSources.own', args: [{}]}]],
      handler: (query, args) => mustGetQuery(queries, query).fn({args, ctx: {userId}})});
    assert.ok(!Array.isArray(result) && 'queries' in result);
    const query = result.queries[0];
    assert.ok('ast' in query);
    const ast = query.ast;
    assert.equal(ast.table, 'agent_verdict_viewers');
    assert.deepEqual(ast.where, {type: 'and', conditions: [
      {type: 'simple', op: 'IS', left: {type: 'column', name: 'cards_version'}, right: {type: 'literal', value: null}},
      {type: 'simple', op: 'IS', left: {type: 'column', name: 'dirty_version'}, right: {type: 'literal', value: null}},
      {type: 'simple', op: '=', left: {type: 'column', name: 'user_id'}, right: {type: 'literal', value: userId}},
    ]});
    const own = {parentField: ['user_id'], childField: ['user_id']};
    assert.deepEqual(ast.related?.map(related => [related.correlation, related.subquery.table]), [[own, 'judge_sources'], [own, 'agent_verdicts']]);
    const [sources, stale] = ast.related!.map(related => related.subquery);
    assert.deepEqual(sources!.orderBy?.slice(0, 2), [['credential_key', 'asc'], ['position', 'asc']]);
    // A shared list has no owner column, so the viewer's own source row is its only way in.
    assert.deepEqual(sources!.related?.map(related => [related.correlation, related.subquery.table]),
      [[{parentField: ['shared_provider_id'], childField: ['provider_id']}, 'judge_shared_models']]);
    assert.deepEqual(stale!.where, {type: 'and', conditions: [
      {type: 'simple', op: '=', left: {type: 'column', name: 'context'}, right: {type: 'literal', value: 'trial'}},
      {type: 'simple', op: '=', left: {type: 'column', name: 'reprobe_due'}, right: {type: 'literal', value: true}},
    ]});
  }
});

test('a caller cannot name another viewer in the judge source query', () => {
  const query = mustGetQuery(queries, 'judgeSources.own');
  assert.throws(() => query.fn({args: {userId: 'bob'}, ctx: {userId: 'alice'}}), /Unrecognized key/);
});
