// The public /benchmarks/ catalog: the Worker writes the stored cards into the built page, and the live client adopts them.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { parseHTML } from "linkedom";
import { mountCards } from "../src/lib/public-benchmark/render.ts";
import { benchmarksPage, fillBenchmarks, readCards } from "../worker/benchmarks.ts";
import worker from "../worker/index.ts";

const SITE = "https://standardenvs.com";
const PAGE = '<!doctype html><html><body><main id="main" class="benchmarkPage" data-public-benchmark="https://zero-dev.standardenvs.com"></main></body></html>';
const RANDOM = "8f0e2c1a-5b7d-4c3e-9a11-2d6f7e8a9b0c";
const ALPHA = "11111111-2222-4333-8444-555555555555";
/** The `site-benchmarks` value as the API writes it. */
const ROW = {
  cards: [
    { listing_id: RANDOM, name: "RandomBench", owner: "David Bednarczyk", task_count: 275 },
    { listing_id: ALPHA, name: "Alpha", owner: null, task_count: 1 },
  ],
};

/** A KV binding holding `value` under `site-benchmarks`, recording each key and type it was asked for. */
function kvWith(value) {
  const reads = [];
  return {
    reads,
    /** Records the read and answers the stored value, or null for any other key. */
    async get(key, type) {
      reads.push([key, type]);
      if (value instanceof Error) throw value;
      return key === "site-benchmarks" ? value : null;
    },
  };
}

/** An env whose assets binding answers the built catalog page and records each request it was given. */
function envWith(kv = kvWith(ROW)) {
  const requests = [];
  return {
    requests,
    kv,
    env: {
      ASSETS: {
        /** Records the request and answers the built catalog page. */
        async fetch(request) {
          requests.push(request);
          return new Response(PAGE, { headers: { "content-type": "text/html; charset=utf-8", "content-length": String(new TextEncoder().encode(PAGE).length), "last-modified": "Tue, 01 Dec 2026 00:00:00 GMT", etag: '"built"' } });
        },
      },
      COUNTS: kv,
    },
  };
}

/** The cards list and the page's `<main>` in a parsed copy of `html`. */
function parsed(html) {
  const { document } = parseHTML(html);
  return { document, main: document.querySelector("main"), list: document.querySelector(".benchmarkCards") };
}

/** A node as its tag, sorted attributes and children, so markup that differs only in attribute order compares equal. */
function shape(node) {
  if (node.nodeType === 3) return node.textContent;
  const attributes = [...node.attributes].map(/** Writes one attribute as name=value. */ attribute => `${attribute.name}=${attribute.value}`).sort().join(" ");
  return `<${node.localName} ${attributes}>${[...node.childNodes].map(shape).join("")}</${node.localName}>`;
}

/** Checks the filled page lists each stored card once, sorted by name, under the live page's heading. */
test("the catalog page holds one link per stored card, sorted by name, under the live page's heading", async () => {
  const { env } = envWith();
  const { main, list } = parsed(await (await benchmarksPage(new Request(`${SITE}/benchmarks/`), env)).text());
  assert.equal(main.querySelector("h1").textContent, "Benchmarks");
  assert.match(main.textContent, /Some examples from the lab/);
  const links = [...list.querySelectorAll("a.benchmarkCard")];
  assert.deepEqual(links.map(/** Reads one card link's address. */ link => link.getAttribute("href")),[`/benchmarks/?listing=${ALPHA}`, `/benchmarks/?listing=${RANDOM}`]);
  assert.equal(links[1].querySelector(".cardName").textContent, "RandomBench");
  assert.equal(links[1].querySelector(".cardChip").textContent, "community");
  assert.equal(links[1].querySelector(".cardOwner").textContent, "by David Bednarczyk");
  assert.equal(links[1].querySelector(".cardCount").textContent, "275 tasks");
  assert.equal(links[0].querySelector(".cardCount").textContent, "1 task");
  assert.equal(links[0].querySelector(".cardOwner"), null);
  assert.equal(main.querySelector('[role="status"]').hidden, true);
});

/** Checks a name or owner holding markup reaches the page as text, never as elements. */
test("a name or owner with markup in it is written as text, never as markup", async () => {
  const kv = kvWith({ cards: [{ listing_id: ALPHA, name: '<img src=x onerror="alert(1)">&"', owner: "<b>Eve</b>", task_count: 2 }] });
  const { env } = envWith(kv);
  const html = await (await benchmarksPage(new Request(`${SITE}/benchmarks/`), env)).text();
  const { list } = parsed(html);
  assert.equal(list.querySelector("img"), null);
  assert.equal(list.querySelector("b"), null);
  assert.equal(list.querySelector(".cardName").textContent, '<img src=x onerror="alert(1)">&"');
  assert.equal(list.querySelector(".cardOwner").textContent, "by <b>Eve</b>");
});

/** Checks the filled page is `no-store` and drops the built page's etag, last-modified and length. */
test("the filled page is never cached and carries none of the built page's validators", async () => {
  const { env } = envWith();
  const response = await benchmarksPage(new Request(`${SITE}/benchmarks/`), env);
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.equal(response.headers.get("etag"), null);
  assert.equal(response.headers.get("content-length"), null);
  assert.equal(response.headers.get("last-modified"), null);
});

/** Checks the cards come from the one `site-benchmarks` key, read as JSON. */
test("the cards are read as JSON from the one key the API writes", async () => {
  const { env, kv } = envWith();
  await benchmarksPage(new Request(`${SITE}/benchmarks/`), env);
  assert.deepEqual(kv.reads, [["site-benchmarks", "json"]]);
});

for (const [title, value] of [
  ["nothing is stored yet", null],
  ["the read fails", new Error("kv down")],
  ["the value is not an object with cards", "text"],
  ["no benchmark is listed", { cards: [] }],
  ["cards is not a list", { cards: "RandomBench" }],
  ["a card has no name", { cards: [{ ...ROW.cards[0], name: undefined }] }],
  ["a card's name is not text", { cards: [{ ...ROW.cards[0], name: 7 }] }],
  ["a card's listing id is empty", { cards: [{ ...ROW.cards[0], listing_id: "" }] }],
  ["a card's task count is not a whole number", { cards: [{ ...ROW.cards[0], task_count: 1.5 }] }],
  ["a card's task count is negative", { cards: [{ ...ROW.cards[0], task_count: -1 }] }],
  ["a card's owner is neither text nor null", { cards: [{ ...ROW.cards[0], owner: 3 }] }],
  ["one of several cards is malformed", { cards: [ROW.cards[0], { ...ROW.cards[1], task_count: "1" }] }],
]) {
  /** Checks a missing, unreadable, empty or malformed value leaves the built page and its etag as they were. */
  test(`the page is served as built when ${title}`, async () => {
    const { env } = envWith(kvWith(value));
    const response = await benchmarksPage(new Request(`${SITE}/benchmarks/`), env);
    assert.equal(await response.text(), PAGE);
    assert.equal(response.headers.get("etag"), '"built"');
  });
}

/** Checks a `?listing=` results page is served as built and reads nothing from KV. */
test("one benchmark's results page is served as built and reads nothing from KV", async () => {
  const { env, kv, requests } = envWith();
  const response = await benchmarksPage(new Request(`${SITE}/benchmarks/?listing=${RANDOM}`), env);
  assert.equal(await response.text(), PAGE);
  assert.deepEqual(kv.reads, []);
  assert.equal(requests.length, 1);
});

/** Checks an absent KV binding reads as no cards, so the page is served as built. */
test("a missing KV binding serves the page as built", async () => {
  const { env } = envWith();
  assert.equal(await readCards({ ...env, COUNTS: undefined }), null);
});

/** Checks the catalog is filled from KV alone, without a request to the app. */
test("the catalog never calls the app", async () => {
  const realFetch = globalThis.fetch;
  globalThis.fetch = /** Fails the test if the page asks the app for anything. */ () => { throw new Error("the catalog page must not call the app"); };
  try {
    const { env } = envWith();
    assert.match(await (await benchmarksPage(new Request(`${SITE}/benchmarks/`), env)).text(), /benchmarkCard/);
  } finally {
    globalThis.fetch = realFetch;
  }
});

/** Checks the Worker fills `/benchmarks/` for GET and HEAD and hands every other method to the assets. */
test("the Worker routes GET and HEAD of /benchmarks/ to the catalog and leaves other methods to the assets", async () => {
  const get = envWith();
  assert.match(await (await worker.fetch(new Request(`${SITE}/benchmarks/`), get.env)).text(), /benchmarkCard/);
  const head = envWith();
  const response = await worker.fetch(new Request(`${SITE}/benchmarks/`, { method: "HEAD" }), head.env);
  assert.equal(response.body, null);
  assert.equal(response.headers.get("cache-control"), "no-store");
  const post = envWith();
  assert.equal(await (await worker.fetch(new Request(`${SITE}/benchmarks/`, { method: "POST" }), post.env)).text(), PAGE);
  assert.deepEqual(post.kv.reads, []);
});

/** Checks wrangler sends `/benchmarks/` through the Worker, since a path outside `run_worker_first` is served as built. */
test("wrangler runs the Worker first for /benchmarks/, so the assets never bypass the fill", () => {
  const config = JSON.parse(readFileSync(new URL("../wrangler.jsonc", import.meta.url), "utf8").replace(/^\s*\/\/.*$/gm, ""));
  assert.ok(config.assets.run_worker_first.includes("/benchmarks/"));
});

/** Checks the server-written heading, cards, name line and status line match what the live client draws. */
test("the server-written cards are the markup the live client draws for the same rows", () => {
  const rows = ROW.cards.map(/** Shapes one stored card as the row Zero delivers. */ card => ({ listingId: card.listing_id, part: "card", content: { name: card.name, owner: card.owner, task_count: card.task_count } }));
  const live = parsed(PAGE);
  mountCards(live.main).setCards(rows, true);
  const server = parsed(fillBenchmarks(PAGE, ROW.cards));
  assert.equal(shape(server.list), shape(live.document.querySelector(".benchmarkCards")));
  assert.equal(shape(server.main.querySelector("h1")), shape(live.main.querySelector("h1")));
  assert.equal(shape(server.main.querySelector(".benchmarkName")), shape(live.main.querySelector(".benchmarkName")));
  assert.equal(shape(server.main.querySelector(".benchmarkStatus")), shape(live.main.querySelector(".benchmarkStatus")));
});

/** Checks a browser locale that sorts differently leaves the Worker's and the client's card order unchanged. */
test("cards keep one order under any browser locale: the Worker and the live client both sort as English", () => {
  const ids = { "Ärlig": ALPHA, Bench: RANDOM, Zed: "99999999-2222-4333-8444-555555555555" };
  const cards = Object.entries(ids).map(/** Builds one stored card from a name and its listing id. */ ([name, listing_id]) => ({ listing_id, name, owner: null, task_count: 1 }));
  const rows = cards.map(/** Shapes one stored card as the row Zero delivers. */ card => ({ listingId: card.listing_id, part: "card", content: { name: card.name, owner: null, task_count: 1 } }));
  const compare = String.prototype.localeCompare;
  // A Swedish browser: a call that names no locale answers as `sv`, which sorts "Ä" after "Z".
  // Review finding shown invalid: the body is synchronous, so nothing else runs while the patch
  // is set, and `finally` restores it. Node reads its default locale once at start (a runtime
  // LC_ALL change left it `en-US`), so the patch is how this test gives the sort a Swedish default.
  String.prototype.localeCompare = /** Answers a call that names no locale as Swedish, which a Swedish browser does. */ function (that, locales, options) { return compare.call(this, that, locales ?? "sv", options); };
  try {
    const order = /** Reads the listing ids of the drawn cards, in order. */ list => [...list.querySelectorAll(".benchmarkCard")].map(/** Reads one card link's listing id. */ link => link.getAttribute("href").split("=")[1]);
    const live = parsed(PAGE);
    mountCards(live.main).setCards(rows, true);
    assert.deepEqual(order(parsed(fillBenchmarks(PAGE, cards)).list), [ALPHA, RANDOM, ids.Zed]);
    assert.deepEqual(order(live.document.querySelector(".benchmarkCards")), [ALPHA, RANDOM, ids.Zed]);
  } finally {
    String.prototype.localeCompare = compare;
  }
});

/** Checks the live client keeps the server's heading and cards, then replaces the cards once Zero's rows arrive. */
test("the live client adopts the server-written page: one heading, the cards kept until rows arrive, then replaced", () => {
  const { main } = parsed(fillBenchmarks(PAGE, ROW.cards));
  const view = mountCards(main);
  assert.equal(main.querySelectorAll("h1").length, 1);
  assert.equal(main.querySelectorAll(".benchmarkCards").length, 1);
  assert.equal(main.querySelectorAll(".benchmarkCard").length, 2);
  assert.equal(main.querySelector('[role="status"]').hidden, true);
  view.setCards([{ listingId: ALPHA, part: "card", content: { name: "Alpha", owner: null, task_count: 3 } }], true);
  assert.deepEqual([...main.querySelectorAll(".cardCount")].map(/** Reads one card's task-count text. */ count => count.textContent), ["3 tasks"]);
});

/** Checks a partial first batch from Zero leaves the server cards in place until the complete batch replaces them. */
test("a partial first batch from Zero leaves the server-written cards until the complete batch replaces them", () => {
  const { main } = parsed(fillBenchmarks(PAGE, ROW.cards));
  const view = mountCards(main);
  const rows = [{ listingId: ALPHA, part: "card", content: { name: "Alpha", owner: null, task_count: 3 } }];
  view.setCards(rows, false);
  assert.equal(main.querySelectorAll(".benchmarkCard").length, 2);
  view.setCards(rows, true);
  assert.equal(main.querySelectorAll(".benchmarkCard").length, 1);
});

/** Checks an empty partial batch keeps the server cards, and an empty complete batch removes them and says none are listed. */
test("an empty partial batch keeps the server-written cards, and an empty complete batch removes them and says none are listed", () => {
  const { main } = parsed(fillBenchmarks(PAGE, ROW.cards));
  const view = mountCards(main);
  view.setCards([], false);
  assert.equal(main.querySelectorAll(".benchmarkCard").length, 2);
  assert.equal(main.querySelector('[role="status"]').hidden, true);
  view.setCards([], true);
  assert.equal(main.querySelectorAll(".benchmarkCard").length, 0);
  assert.equal(main.querySelector('[role="status"]').textContent, "No benchmark is listed right now.");
});

/** Checks two cards with one name sort by listing id on the Worker and on the live client. */
test("two cards with one name keep one order on the Worker and the live client: by listing id", () => {
  const later = "99999999-2222-4333-8444-555555555555";
  const cards = [later, ALPHA].map(/** Builds one stored card from a listing id. */ listing_id => ({ listing_id, name: "Same", owner: null, task_count: 1 }));
  const rows = cards.map(/** Shapes one stored card as the row Zero delivers. */ card => ({ listingId: card.listing_id, part: "card", content: { name: card.name, owner: null, task_count: 1 } }));
  const order = /** Reads the listing ids of the drawn cards, in order. */ list => [...list.querySelectorAll(".benchmarkCard")].map(/** Reads one card link's listing id. */ link => link.getAttribute("href").split("=")[1]);
  const live = parsed(PAGE);
  mountCards(live.main).setCards(rows, true);
  assert.deepEqual(order(parsed(fillBenchmarks(PAGE, cards)).list), [ALPHA, later]);
  assert.deepEqual(order(live.document.querySelector(".benchmarkCards")), [ALPHA, later]);
});

/** Checks the live client says results are unavailable when the socket is down and keeps the server cards. */
test("the live client keeps the server-written cards when the socket is unavailable and says so", () => {
  const { main } = parsed(fillBenchmarks(PAGE, ROW.cards));
  const view = mountCards(main);
  view.setConnection("unavailable");
  assert.equal(main.querySelector('[role="status"]').textContent, "Results are unavailable right now.");
  assert.equal(main.querySelectorAll(".benchmarkCard").length, 2);
});
