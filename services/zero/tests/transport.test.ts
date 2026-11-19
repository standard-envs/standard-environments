import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import ts from 'typescript';
import {transportEnvironment} from '../src/config.ts';

test('zero-cache deflates its WebSocket frames at level 3 unless the operator says otherwise', () => {
  const environment = transportEnvironment({});
  assert.equal(environment.ZERO_WEBSOCKET_COMPRESSION, 'true');
  assert.deepEqual(JSON.parse(environment.ZERO_WEBSOCKET_COMPRESSION_OPTIONS!), {zlibDeflateOptions: {level: 3}});
});

test('an operator value for compression or its options wins over the default', () => {
  const off = transportEnvironment({ZERO_WEBSOCKET_COMPRESSION: 'false'});
  assert.equal(off.ZERO_WEBSOCKET_COMPRESSION, 'false');
  const tuned = transportEnvironment({ZERO_WEBSOCKET_COMPRESSION_OPTIONS: '{"zlibDeflateOptions":{"level":1}}'});
  assert.equal(tuned.ZERO_WEBSOCKET_COMPRESSION_OPTIONS, '{"zlibDeflateOptions":{"level":1}}');
  assert.equal(tuned.ZERO_WEBSOCKET_COMPRESSION, 'true');
});

/** Whether the launcher's `env` object literal spreads `transportEnvironment(process.env)`, whatever the comments or layout. */
function spreadsTransportEnvironment(source: string): boolean {
  const tree = ts.createSourceFile('launcher.ts', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TS);
  let found = false;
  /** Find the `env` declaration and look for the transport spread among its properties. */
  function visit(node: ts.Node): void {
    if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name) && node.name.text === 'env' &&
        node.initializer && ts.isObjectLiteralExpression(node.initializer)) {
      found = node.initializer.properties.some(property => ts.isSpreadAssignment(property) &&
        ts.isCallExpression(property.expression) && ts.isIdentifier(property.expression.expression) &&
        property.expression.expression.text === 'transportEnvironment');
    }
    ts.forEachChild(node, visit);
  }
  visit(tree);
  return found;
}

test('the launcher gives zero-cache the transport environment', () => {
  const source = readFileSync(new URL('../src/launcher.ts', import.meta.url), 'utf8');
  assert.equal(spreadsTransportEnvironment(source), true);
  assert.equal(spreadsTransportEnvironment(source.replace('...transportEnvironment(process.env),', '/* ...transportEnvironment(process.env), */')), false);
});
