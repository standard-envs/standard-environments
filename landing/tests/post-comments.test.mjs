// A published post's comment script, run against a minimal stand-in for its markup.
import assert from "node:assert/strict";
import { test } from "node:test";
import { startComments } from "../src/lib/post-comments.ts";

/** A stand-in element: records children, text and listeners, enough for the comment script. */
function element() {
  return {
    children: [], listeners: {}, hidden: false, textContent: "", className: "", disabled: false,
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = nodes; },
    addEventListener(type, listener) { this.listeners[type] = listener; },
    querySelector() { return this.button; },
    reset() {},
  };
}

/** The comment section's parts, wired the way PostComments.astro marks them up. */
function section() {
  const parts = { list: element(), empty: element(), form: element(), status: element(), more: element() };
  parts.form.button = element();
  const selectors = { "[data-comment-list]": parts.list, "[data-comment-empty]": parts.empty, form: parts.form, "[data-comment-status]": parts.status, "[data-comment-more]": parts.more };
  return { parts, root: { dataset: { post: "/blog/evaluation-refinement-loops/" }, querySelector: (selector) => selectors[selector] } };
}

/** A stored comment as the API returns it. */
const stored = (id, body) => ({ id, name: null, body, created_at: "2026-10-26T07:00:00Z" });

test("the comment form takes over its submit before the comment list has loaded", async (t) => {
  // A native submit before then would reload the page with the comment in the address bar.
  t.mock.method(globalThis, "fetch", () => new Promise(() => {}));
  t.mock.method(globalThis, "FormData", function () { return { get: () => "" }; });
  const { parts, root } = section();
  void startComments(root);
  await new Promise((resolve) => setImmediate(resolve));
  const event = { preventDefault: t.mock.fn() };
  void parts.form.listeners.submit(event);
  assert.equal(event.preventDefault.mock.callCount(), 1);
});

/** Confirms a form result survives the comment read that was already pending. */
test("a comment posted while the list is still loading stays listed when the list arrives", async (t) => {
  globalThis.document = { createElement: /** Builds a stand-in element for the comment renderer. */ () => element() };
  t.after(/** Removes the mocked document after the test. */ () => { delete globalThis.document; });
  t.mock.method(globalThis, "FormData", /** Supplies the comment text for the form submission. */ function () { return { get: /** Returns the submitted body. */ () => "Second" }; });
  let answerList;
  t.mock.method(globalThis, "fetch", /** Returns the post result and holds the first page. */ (_url, init) => init?.method === "POST"
    ? Promise.resolve(Response.json(stored("c2", "Second")))
    : new Promise(/** Holds the first page until the post completes. */ (resolve) => {
      answerList = /** Resolves the pending first page. */ () => resolve(Response.json([stored("c1", "First")]));
    }));
  const { parts, root } = section();
  const started = startComments(root);
  await new Promise(/** Lets the initial read start before the post. */ (resolve) => setImmediate(resolve));
  await parts.form.listeners.submit({ /** Prevents native form navigation in the test. */ preventDefault() {} });
  answerList();
  await started;
  assert.deepEqual(parts.list.children.map(/** Reads each rendered comment body. */ (li) => li.children[1].textContent), ["First", "Second"]);
  assert.equal(parts.status.textContent, "Posted.");
});

/** Confirms a post result and skipped-row notice remain visible together. */
test("a successful post and skipped-comment notice survive a pending read", async (t) => {
  globalThis.document = { createElement: /** Builds a stand-in element for the comment renderer. */ () => element() };
  t.after(/** Removes the mocked document after the test. */ () => { delete globalThis.document; });
  t.mock.method(globalThis, "FormData", /** Supplies the comment text for the form submission. */ function () { return { get: /** Returns the submitted body. */ () => "Second" }; });
  let answerList;
  t.mock.method(globalThis, "fetch", /** Returns a post result and holds the oversized-comment response. */ (_url, init) => init?.method === "POST"
    ? Promise.resolve(Response.json(stored("c2", "Second")))
    : new Promise(/** Holds the list response until after the post completes. */ (resolve) => {
      answerList = /** Resolves the pending oversized-row response. */ () => resolve(Response.json({ detail: "Stored comment c1 exceeds the display limit. It remains stored." }, {
        status: 413, headers: { "x-next-cursor": "after-c1" },
      }));
    }));
  const { parts, root } = section();
  const started = startComments(root);
  await new Promise(/** Lets the initial read start before the post. */ (resolve) => setImmediate(resolve));
  await parts.form.listeners.submit({ /** Prevents native form navigation in the test. */ preventDefault() {} });
  answerList();
  await started;
  assert.deepEqual(parts.list.children.map(/** Reads each rendered comment body. */ (li) => li.children[1].textContent), ["Second"]);
  assert.match(parts.status.textContent, /Stored comment c1/);
  assert.match(parts.status.textContent, /Posted\./);
});

test("a comment the list already shows is not listed again when its own post answers late", async (t) => {
  globalThis.document = { createElement: () => element() };
  t.after(() => { delete globalThis.document; });
  t.mock.method(globalThis, "FormData", function () { return { get: () => "Second" }; });
  let answerPost;
  t.mock.method(globalThis, "fetch", (_url, init) => init?.method === "POST"
    ? new Promise((resolve) => { answerPost = () => resolve(Response.json(stored("c2", "Second"))); })
    : Promise.resolve(Response.json([stored("c1", "First"), stored("c2", "Second")])));
  const { parts, root } = section();
  const started = startComments(root);
  await new Promise((resolve) => setImmediate(resolve));
  const posting = parts.form.listeners.submit({ preventDefault() {} });
  await started;
  answerPost();
  await posting;
  assert.deepEqual(parts.list.children.map((li) => li.children[1].textContent), ["First", "Second"]);
});

test("the post button, off in the markup so a page without the script cannot send a GET, comes on once the form is wired", async (t) => {
  t.mock.method(globalThis, "fetch", () => new Promise(() => {}));
  const { parts, root } = section();
  parts.form.button.disabled = true;
  void startComments(root);
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(parts.form.button.disabled, false);
});

/** Confirms loading another page merges older comments with comments posted meanwhile. */
test("Load more merges older pages with a newly posted comment in chronological order", async (t) => {
  globalThis.document = { createElement: /** Builds a stand-in element for the comment renderer. */ () => element() };
  t.after(/** Removes the mocked document after the test. */ () => { delete globalThis.document; });
  t.mock.method(globalThis, "FormData", /** Supplies the commenter's name for the form submission. */ function () { return { get: () => "Newest" }; });
  const urls = [];
  t.mock.method(globalThis, "fetch", /** Answers the post and both comment-page requests. */ (url, init) => {
    urls.push(url);
    if (init?.method === "POST") return Promise.resolve(Response.json(stored("c3", "Newest")));
    return Promise.resolve(new URL(url, "https://site.test").searchParams.has("cursor")
      ? Response.json([stored("c2", "Second"), stored("c3", "Newest")])
      : Response.json([stored("c1", "First")], { headers: { "x-next-cursor": "page2" } }));
  });
  const { parts, root } = section();
  await startComments(root);
  assert.equal(new URL(urls[0], "https://site.test").searchParams.get("limit"), "50");
  assert.equal(parts.more.hidden, false);
  await parts.form.listeners.submit({ preventDefault() {} });
  parts.more.listeners.click();
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(parts.list.children.map((li) => li.children[1].textContent), ["First", "Second", "Newest"]);
  assert.equal(new URL(urls.at(-1), "https://site.test").searchParams.get("cursor"), "page2");
  assert.equal(parts.more.hidden, true);
});

/** Confirms a failed page leaves its cursor and existing comments available for retry. */
test("a failed next page keeps comments and can be retried from the same cursor", async (t) => {
  globalThis.document = { createElement: /** Builds a stand-in element for the comment renderer. */ () => element() };
  t.after(/** Removes the mocked document after the test. */ () => { delete globalThis.document; });
  let gets = 0;
  t.mock.method(globalThis, "fetch", /** Returns one page, a failure, then the retry page. */ () => {
    gets += 1;
    return Promise.resolve(gets === 1 ? Response.json([stored("c1", "First")], { headers: { "x-next-cursor": "page2" } })
      : gets === 2 ? Response.json({ detail: "Unavailable" }, { status: 503 }) : Response.json([stored("c2", "Second")]));
  });
  const { parts, root } = section();
  await startComments(root);
  parts.more.listeners.click();
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(parts.list.children.map((li) => li.children[1].textContent), ["First"]);
  assert.equal(parts.more.hidden, false);
  parts.more.listeners.click();
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(parts.list.children.map((li) => li.children[1].textContent), ["First", "Second"]);
});

/** Confirms a rejected post and a failed pending read remain visible together. */
test("rate-limit feedback and a pending read error both remain visible", async (t) => {
  let resets = 0;
  t.mock.method(globalThis, "FormData", /** Supplies the draft text for the rejected post. */ function () { return { get: () => "Keep this" }; });
  let answerList;
  t.mock.method(globalThis, "fetch", /** Refuses the post and holds a failing comment read. */ (_url, init) => init?.method === "POST"
    ? Promise.resolve(Response.json({ detail: "Too many comments." }, { status: 429, headers: { "retry-after": "45" } }))
    : new Promise(/** Holds the list failure until after the post refusal. */ (resolve) => {
      answerList = /** Resolves the pending failure response. */ () => resolve(Response.json({ detail: "Unavailable" }, { status: 503 }));
    }));
  const { parts, root } = section();
  parts.form.reset = /** Counts resets so the test can ensure the draft remains. */ () => { resets += 1; };
  const started = startComments(root);
  await new Promise(/** Lets the initial read start before the post. */ (resolve) => setImmediate(resolve));
  await parts.form.listeners.submit({ /** Prevents native form navigation in the test. */ preventDefault() {} });
  answerList();
  await started;
  assert.equal(resets, 0);
  assert.match(parts.status.textContent, /Retry in 45 seconds/);
  assert.match(parts.status.textContent, /Comments could not load/);
});

/** Confirms a skipped oversized comment stays explained as later pages load. */
test("an oversized historical comment remains reported across later non-empty pages", async (t) => {
  globalThis.document = { createElement: /** Builds a stand-in element for the comment renderer. */ () => element() };
  t.after(/** Removes the mocked document after the test. */ () => { delete globalThis.document; });
  t.mock.method(globalThis, "fetch", /** Returns the skipped comment, then two visible pages. */ (url) => {
    const cursor = new URL(url, "https://site.test").searchParams.get("cursor");
    return Promise.resolve(cursor === "after-c1" ? Response.json([stored("c2", "Later")], { headers: { "x-next-cursor": "page3" } })
      : cursor === "page3" ? Response.json([stored("c3", "Latest")])
        : Response.json({ detail: "Stored comment c1 exceeds the display limit. It remains stored." }, { status: 413, headers: { "x-next-cursor": "after-c1" } }));
  });
  const { parts, root } = section();
  await startComments(root);
  assert.match(parts.status.textContent, /Stored comment c1/);
  assert.equal(parts.empty.hidden, true);
  assert.equal(parts.more.textContent, "Continue after oversized comment");
  parts.more.listeners.click();
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(parts.list.children.map((li) => li.children[1].textContent), ["Later"]);
  assert.match(parts.status.textContent, /Stored comment c1/);
  assert.equal(parts.more.hidden, false);
  parts.more.listeners.click();
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(parts.list.children.map((li) => li.children[1].textContent), ["Later", "Latest"]);
  assert.match(parts.status.textContent, /Stored comment c1/);
});
/** Keeps the empty-thread notice hidden until a successful empty page arrives. */
test("the empty notice waits for a successful genuinely empty page", async (t) => {
  let answer;
  t.mock.method(globalThis, "fetch", /** Holds the first page until the empty-state assertion is made. */ () => new Promise(
    /** Saves the response resolver for the test to release. */ (resolve) => { answer = resolve; }));
  const { parts, root } = section();
  const started = startComments(root);
  assert.equal(parts.empty.hidden, true, "an unresolved read cannot establish an empty thread");
  answer(Response.json([]));
  await started;
  assert.equal(parts.empty.hidden, false);
});

for (const failure of ["network", "http"]) {
  /** Confirms either kind of first-page failure can be retried without claiming the thread is empty. */
  test(`an initial ${failure} failure hides the empty notice until a successful retry`, async (t) => {
    let calls = 0;
    t.mock.method(globalThis, "fetch", /** Fails once, then answers the retry with an empty page. */ () => {
      calls += 1;
      if (calls > 1) return Promise.resolve(Response.json([]));
      return failure === "network" ? Promise.reject(new Error("Disconnected"))
        : Promise.resolve(Response.json({ detail: "Unavailable" }, { status: 503 }));
    });
    const { parts, root } = section();
    await startComments(root);
    assert.equal(parts.empty.hidden, true);
    assert.match(parts.status.textContent, /could not load/);
    parts.more.listeners.click();
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(parts.empty.hidden, false);
  });
}

/** Confirms a skipped oversized comment prevents an empty-thread notice after the final page. */
test("skipping an oversized comment never labels the thread empty even after an empty final page", async (t) => {
  t.mock.method(globalThis, "fetch", /** Returns a 413 cursor response followed by the empty final page. */ (url) => Promise.resolve(new URL(url, "https://site.test").searchParams.has("cursor")
    ? Response.json([])
    : Response.json({ detail: "Stored comment c1 cannot be displayed. It remains stored." }, { status: 413, headers: { "x-next-cursor": "after-c1" } })));
  const { parts, root } = section();
  await startComments(root);
  assert.equal(parts.empty.hidden, true);
  parts.more.listeners.click();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(parts.more.hidden, true);
  assert.equal(parts.empty.hidden, true);
  assert.match(parts.status.textContent, /Stored comment c1/);
});
