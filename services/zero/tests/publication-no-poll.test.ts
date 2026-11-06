import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import ts from 'typescript';

/** Refuse scheduled publication rereads at any interval in the launcher or watcher. */
function verifyNoPublicationTimers() {
  for (const file of ['launcher.ts', 'publication-fingerprint.ts']) {
    const source = readFileSync(new URL(`../src/${file}`, import.meta.url), 'utf8');
    const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TS);
    const timers: string[] = [];
    /** Inspect executable identifiers and computed timer property access. */
    function visit(node: ts.Node): void {
      if (ts.isIdentifier(node) && ['setInterval', 'setTimeout'].includes(node.text)) timers.push(node.text);
      if (ts.isElementAccessExpression(node) && ts.isStringLiteral(node.argumentExpression) &&
          ['setInterval', 'setTimeout'].includes(node.argumentExpression.text)) timers.push(node.argumentExpression.text);
      ts.forEachChild(node, visit);
    }
    visit(tree);
    assert.deepEqual(timers, [], `${file} must not schedule publication polling`);
  }
}
test('publication launcher and watcher schedule no polling timer', verifyNoPublicationTimers);
