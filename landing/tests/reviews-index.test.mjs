import { test } from "node:test";
import assert from "node:assert/strict";
import { registerHooks } from "node:module";

// The page scripts name modules without `.ts`, as Astro resolves them; node needs the extension.
registerHooks({
  resolve(specifier, context, next) {
    try {
      return next(specifier, context);
    } catch (error) {
      if (!specifier.startsWith(".") || /\.[cm]?[jt]s$/.test(specifier)) throw error;
      return next(`${specifier}.ts`, context);
    }
  },
});
const { moderation } = await import("../src/lib/reviews-index.ts");

/** A stand-in element: attributes, children, listeners and its parent, enough for the index script. */
function element(tag) {
  return {
    tag, attributes: {}, children: [], listeners: {}, textContent: "", parent: null, disabled: false,
    setAttribute(name, value) { this.attributes[name] = value; },
    append(...items) { for (const item of items) { if (typeof item === "object") item.parent = this; this.children.push(item); } },
    replaceChildren(...items) { this.children = []; this.append(...items); },
    addEventListener(type, listener) { this.listeners[type] = listener; },
    remove() { if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this); },
  };
}

/** Every element under `node`, depth first. */
const all = (node) => node.children.filter((c) => typeof c === "object").flatMap((c) => [c, ...all(c)]);
/** The comment texts the panel lists. */
const listed = (holder) => all(holder).filter((n) => n.attributes.class === "reviewCommentBody").map((n) => n.children[0]);
/** A public comment as the API returns it. */
const stored = (id, body) => ({ id, post_path: "/blog/evaluation-refinement-loops/", name: null, body, created_at: "2026-10-26T07:00:00Z" });
const settle = () => new Promise((resolve) => setImmediate(resolve));

/** Fakes the page globals the panel uses; `deletes` collects the DELETE URLs sent. */
function page(t, fetch) {
  globalThis.document = { createElement: element };
  globalThis.confirm = () => true;
  t.after(() => { delete globalThis.document; delete globalThis.confirm; });
  t.mock.method(globalThis, "fetch", fetch);
}

test("a comment deleted while the list reloads does not come back with the reload", async (t) => {
  const deletes = [];
  let gets = 0;
  let answerReload;
  page(t, (url, init) => {
    if (init?.method === "DELETE") {
      deletes.push(url);
      return Promise.resolve(Response.json({ deleted: "c1" }));
    }
    gets += 1;
    const snapshot = Response.json([stored("c1", "First"), stored("c2", "Second")]);
    return gets === 1 ? Promise.resolve(snapshot) : new Promise((resolve) => { answerReload = () => resolve(snapshot); });
  });
  const [show, holder] = moderation("/blog/evaluation-refinement-loops/");
  show.listeners.click();
  await settle();
  show.listeners.click();
  await settle();
  await all(holder).find((n) => n.tag === "button").listeners.click();
  answerReload();
  await settle();
  assert.equal(deletes.length, 0, "a Delete clicked while the reload ran was sent alongside it");
  await all(holder).find((n) => n.tag === "button").listeners.click();
  assert.equal(deletes.length, 1);
  assert.deepEqual(listed(holder), ["Second"]);
});

/** Confirms a pending next-page read refuses deletion and leaves it available for retry. */
test("deletion during a next-page load is refused and can be retried", async (t) => {
  const deletes = [];
  const gets = [];
  let answerNext;
  page(t, /** Holds page two while recording page reads and deletions. */ (url, init) => {
    if (init?.method === "DELETE") {
      deletes.push(url);
      return Promise.resolve(Response.json({ deleted: "c1" }));
    }
    gets.push(url);
    return gets.length === 1 ? Promise.resolve(Response.json([stored("c1", "First")], { headers: { "x-next-cursor": "page2" } }))
      : new Promise(/** Holds the next page until the refused delete is checked. */ (resolve) => {
        answerNext = /** Resolves the pending next page. */ () => resolve(Response.json([stored("c2", "Second")]));
      });
  });
  const [show, holder] = moderation("/blog/evaluation-refinement-loops/");
  show.listeners.click();
  await settle();
  const more = all(holder).find(/** Finds the paging button. */ (n) => n.tag === "button" && n.children[0] === "Load more comments");
  const remove = all(holder).find(/** Finds the first comment's Delete button. */ (n) => n.tag === "button" && n.attributes.class === "reviewDanger");
  const loading = more.listeners.click();
  await settle();
  await remove.listeners.click();
  assert.equal(deletes.length, 0, "a Delete clicked during paging was refused");
  assert.match(all(holder).find(/** Finds the moderation status line. */ (n) => n.attributes.role === "status").textContent, /Another change is still saving/);
  answerNext();
  await loading;
  assert.deepEqual(listed(holder), ["First", "Second"]);
  await remove.listeners.click();
  assert.equal(deletes.length, 1);
  assert.deepEqual(listed(holder), ["Second"]);
});

test("a second click on Delete while the first is running sends nothing", async (t) => {
  const deletes = [];
  const answers = [];
  page(t, (url, init) => {
    if (init?.method !== "DELETE") return Promise.resolve(Response.json([stored("c1", "First")]));
    deletes.push(url);
    return new Promise((resolve) => answers.push(() => resolve(Response.json({ deleted: "c1" }))));
  });
  const [show, holder] = moderation("/blog/evaluation-refinement-loops/");
  show.listeners.click();
  await settle();
  const remove = all(holder).find((n) => n.tag === "button");
  const clicks = [remove.listeners.click(), remove.listeners.click()];
  for (const answer of answers) answer();
  await Promise.all(clicks);
  assert.equal(deletes.length, 1);
  assert.deepEqual(listed(holder), []);
});

/** Confirms a refused page load is explained and can be retried after deletion. */
test("Load more during deletion explains the refusal and can be retried", async (t) => {
  const gets = [];
  let finishDelete;
  page(t, /** Holds deletion while recording comment-page reads. */ (url, init) => {
    if (init?.method === "DELETE") return new Promise(/** Delays deletion until the test releases it. */ (resolve) => {
      finishDelete = /** Resolves the held deletion response. */ () => resolve(Response.json({ deleted: "c1" }));
    });
    gets.push(url);
    return Promise.resolve(gets.length === 1
      ? Response.json([stored("c1", "First")], { headers: { "x-next-cursor": "page2" } })
      : Response.json([stored("c2", "Second")]));
  });
  const [show, holder] = moderation("/blog/evaluation-refinement-loops/");
  show.listeners.click();
  await settle();
  const remove = all(holder).find(/** Finds the first comment's Delete button. */ (n) => n.tag === "button" && n.attributes.class === "reviewDanger");
  const more = all(holder).find(/** Finds the paging button. */ (n) => n.tag === "button" && n.children[0] === "Load more comments");
  const deleting = remove.listeners.click();
  await settle();
  more.listeners.click();
  await settle();
  assert.equal(gets.length, 1);
  assert.match(all(holder).find(/** Finds the moderation status line. */ (n) => n.attributes.role === "status").textContent, /Another change is still saving/);
  finishDelete();
  await deleting;
  more.listeners.click();
  await settle();
  assert.equal(new URL(gets[1], "https://site.test").searchParams.get("cursor"), "page2");
  assert.deepEqual(listed(holder), ["Second"]);
});

/** Confirms later moderation pages keep prior comments and preserve their delete actions. */
test("moderation pages retain previous comments and delete a comment loaded from a later page", async (t) => {
  const deletes = [];
  const gets = [];
  page(t, /** Records deletes and returns the requested public-comment page. */ (url, init) => {
    if (init?.method === "DELETE") { deletes.push(url); return Promise.resolve(Response.json({ deleted: "c2" })); }
    gets.push(url);
    return Promise.resolve(new URL(url, "https://site.test").searchParams.has("cursor")
      ? Response.json([stored("c2", "Second")])
      : Response.json([stored("c1", "First")], { headers: { "x-next-cursor": "page2" } }));
  });
  const [show, holder] = moderation("/blog/evaluation-refinement-loops/");
  show.listeners.click();
  await settle();
  const more = all(holder).find(/** Finds the paging button. */ (n) => n.tag === "button" && n.children[0] === "Load more comments");
  more.listeners.click();
  await settle();
  assert.deepEqual(listed(holder), ["First", "Second"]);
  assert.equal(new URL(gets[0], "https://site.test").searchParams.get("limit"), "50");
  assert.equal(new URL(gets[1], "https://site.test").searchParams.get("cursor"), "page2");
  assert.equal(more.hidden, true);
  const remove = all(holder).filter(/** Selects each comment's Delete button. */ (n) => n.tag === "button" && n.attributes.class === "reviewDanger")[1];
  await remove.listeners.click();
  assert.deepEqual(listed(holder), ["First"]);
  assert.equal(deletes[0], "/blog/drafts/_api/comments/c2");
});

/** A skipped stored comment stays reported while later comments load. */
async function checkSkippedCommentNotice(t) {
  const notice = "A stored comment is too large to display.";
  page(t, /** Returns the skipped comment, then two visible pages. */ (url) => {
    const cursor = new URL(url, "https://site.test").searchParams.get("cursor");
    return Promise.resolve(cursor === "after-large" ? Response.json([stored("c2", "Later")], { headers: { "x-next-cursor": "page3" } })
      : cursor === "page3" ? Response.json([stored("c3", "Latest")])
        : Response.json({ detail: notice }, { status: 413, headers: { "x-next-cursor": "after-large" } }));
  });
  const [show, holder] = moderation("/blog/evaluation-refinement-loops/");
  show.listeners.click();
  await settle();
  const status = all(holder).find(/** Finds the moderation status line. */ (n) => n.attributes.role === "status");
  const more = all(holder).find(/** Finds the paging button. */ (n) => n.tag === "button");
  assert.equal(status.textContent, notice);
  more.listeners.click();
  await settle();
  assert.deepEqual(listed(holder), ["Later"]);
  assert.equal(status.textContent, notice);
  assert.equal(more.hidden, false);
  more.listeners.click();
  await settle();
  assert.deepEqual(listed(holder), ["Later", "Latest"]);
  assert.equal(status.textContent, notice);
  assert.equal(more.hidden, true);
}
test("moderation retains the oversized-comment notice across later non-empty pages", checkSkippedCommentNotice);
