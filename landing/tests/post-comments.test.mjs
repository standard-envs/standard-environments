// A published post's comment script, run against a minimal stand-in for its markup.
// Test and hook callbacks (test, it, afterEach) take no docstring: the test title, or the hook, says what they do.
import assert from "node:assert/strict";
import { test } from "node:test";
import { startComments } from "../src/lib/post-comments.ts";

test("the comment form takes over its submit before the comment list has loaded", async (t) => {
  // A native submit before then would reload the page with the comment in the address bar.
  t.mock.method(globalThis, "fetch", () => new Promise(() => {}));
  const form = { listeners: {}, addEventListener(type, listener) { this.listeners[type] = listener; } };
  const parts = { "[data-comment-list]": {}, "[data-comment-empty]": {}, form, "[data-comment-status]": {} };
  void startComments({ dataset: { post: "/blog/evaluation-refinement-loops/" }, querySelector: (selector) => parts[selector] });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(typeof form.listeners.submit, "function");
});
