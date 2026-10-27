// Draft review helpers: block ids that follow the text, and the grouping, filters and links the layer shows.
// Test and hook callbacks (test, it, afterEach) take no docstring: the test title, or the hook, says what they do.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { test } from "node:test";
import { blockIds, normalize } from "../src/lib/review-blocks.ts";
import { byBlock, exportHref, filtered, liveFilter, onLaterVersion, openRound, parseAddresses, resolvedNote, reviewLink, reviewerLabel, roundReading } from "../src/lib/review-view.ts";

const blocks = [
  { kind: "h2", text: "Why loops" },
  { kind: "p", text: "Evaluation is a loop." },
  { kind: "li", text: "Grade, then refine." },
];

test("a block id is its tag and the first ten hex of its text's SHA-256", async () => {
  const hex = createHash("sha256").update("Evaluation is a loop.").digest("hex").slice(0, 10);
  assert.equal((await blockIds(blocks))[1], `p-${hex}`);
});

test("ids ignore reflowed whitespace and stay put when a block is inserted above", async () => {
  const before = await blockIds(blocks);
  const reflowed = await blockIds(blocks.map((b) => ({ ...b, text: `  ${b.text.replace(/ /g, "\n  ")} ` })));
  assert.deepEqual(reflowed, before);
  const inserted = await blockIds([blocks[0], { kind: "p", text: "A new opening." }, ...blocks.slice(1)]);
  assert.deepEqual([inserted[0], ...inserted.slice(2)], before);
});

test("repeated text gets -2, -3 in page order, and an edit moves only that block's id", async () => {
  const ids = await blockIds([{ kind: "p", text: "Same." }, { kind: "p", text: "Same." }, { kind: "li", text: "Same." }, { kind: "p", text: "Same." }]);
  assert.equal(ids[1], `${ids[0]}-2`);
  assert.equal(ids[3], `${ids[0]}-3`);
  assert.match(ids[2], /^li-[0-9a-f]{10}$/);
  const edited = await blockIds([blocks[0], { kind: "p", text: "Evaluation is a loop, refined." }, blocks[2]]);
  const original = await blockIds(blocks);
  assert.deepEqual([edited[0] === original[0], edited[1] === original[1], edited[2] === original[2]], [true, false, true]);
  assert.equal(normalize(" a \n\t b "), "a b");
});

// Comments shaped as GET /blog/reviews returns them (ge_api.services.blog_reviews.ReviewCommentOut).
const comment = (id, block_id, reviewer_id, round_id, source = "a".repeat(64)) => ({
  id, round_id, reviewer_id, block_id, block_kind: "p", block_order: 1, block_text: "Evaluation is a loop.", source_sha256: source, body: `Comment ${id}`, created_at: "2026-10-25T20:00:00Z",
  resolved_at: null, resolution: null,
});
const rounds = [
  { id: "r1", number: 1, source_sha256: "a".repeat(64), closed_at: "2026-10-25T21:00:00Z" },
  { id: "r2", number: 2, source_sha256: "b".repeat(64), closed_at: null },
];

test("comments sit beside blocks on the page, the rest are on earlier text, and filters narrow both", () => {
  const all = [comment("c1", "p-1", "ann", "r1"), comment("c2", "p-1", "bob", "r2"), comment("c3", "p-gone", "ann", "r2")];
  const { placed, earlier } = byBlock(all, new Set(["p-1"]));
  assert.deepEqual(placed.get("p-1").map((c) => c.id), ["c1", "c2"]);
  assert.deepEqual(earlier.map((c) => c.id), ["c3"]);
  assert.deepEqual(filtered(all, { reviewer: "ann", round: "" }).map((c) => c.id), ["c1", "c3"]);
  assert.deepEqual(filtered(all, { reviewer: "ann", round: "r2" }).map((c) => c.id), ["c3"]);
  assert.equal(filtered(all, { reviewer: "", round: "" }).length, 3);
});

test("a comment made on a deploy after its round's pin is on a later version", () => {
  assert.equal(onLaterVersion(comment("c1", "p-1", "ann", "r1"), rounds), false);
  assert.equal(onLaterVersion(comment("c2", "p-1", "ann", "r1", "c".repeat(64)), rounds), true);
  assert.equal(openRound(rounds).number, 2);
});

test("addresses parse one per line, named or bare, and a bad line is returned", () => {
  assert.deepEqual(parseAddresses("ann@example.com\n\n  Bob Lee <bob@example.com>  "), {
    people: [{ email: "ann@example.com" }, { email: "bob@example.com", name: "Bob Lee" }], bad: null,
  });
  assert.equal(parseAddresses("ann@example.com\nnot an address").bad, "not an address");
});

test("the link keeps the token after the #, and exports name the filters", () => {
  assert.equal(reviewLink("https://general-environments.ai", "a.b.c"), "https://general-environments.ai/blog/drafts/_review#t=a.b.c");
  assert.equal(exportHref({ post: "/blog/drafts/x/", reviewer: "", round: "r2" }, "csv"),
    "/blog/drafts/_api/reviews/comments?format=csv&post_path=%2Fblog%2Fdrafts%2Fx%2F&round_id=r2");
  assert.equal(reviewerLabel({ email: "ann@example.com", name: null }), "ann@example.com");
  assert.equal(reviewerLabel({ email: "ann@example.com", name: "Ann" }), "Ann (ann@example.com)");
});

// A round as GET /blog/reviews/rounds/{id} returns it (RoundDetailOut).
const detail = {
  post_path: "/blog/drafts/x/",
  round: { id: "r1", number: 1, source_sha256: "a".repeat(64) },
  blocks: [{ position: 0, block_id: "h2-1", block_kind: "h2", text: "Why" }, { position: 1, block_id: "p-1", block_kind: "p", text: "Body." }],
  reviewers: [],
  comments: [comment("c1", "p-1", "ann", "r1"), comment("c2", "p-1", "bob", "r1"), comment("c3", "p-new", "ann", "r1", "b".repeat(64))],
};

test("the round reader puts each comment under its pinned block, the rest after", async () => {
  const { roundReading, postState } = await import("../src/lib/review-view.ts");
  const all = roundReading(detail, "");
  assert.deepEqual(all.rows.map((r) => [r.block.block_id, r.comments.map((c) => c.id)]), [["h2-1", []], ["p-1", ["c1", "c2"]]]);
  assert.deepEqual(all.other.map((c) => c.id), ["c3"]);
  assert.deepEqual(roundReading(detail, "bob").rows[1].comments.map((c) => c.id), ["c2"]);
  const built = { "/blog/drafts/x/": { title: "X", status: "published", href: "/blog/x/" }, "/blog/drafts/y/": { title: "Y", status: "draft", href: "/blog/drafts/y/" } };
  assert.deepEqual(postState(built, "/blog/drafts/x/"), { label: "Published, review closed", href: "/blog/x/", published: true });
  assert.equal(postState(built, "/blog/drafts/y/").label, "Draft, under review");
  assert.equal(postState(built, "/blog/drafts/gone/").href, null);
});

test("an author action started while one is running is dropped and says so, and the next one after it runs", async () => {
  const { oneAtATime } = await import("../src/lib/review-view.ts");
  const calls = [];
  const gates = [];
  const act = oneAtATime(async (n) => {
    calls.push(n);
    await new Promise((resolve) => gates.push(resolve));
  });
  const first = act(1);
  assert.equal(await act(2), false, "a dropped call answers false, so the page can say it was not sent");
  gates[0]();
  assert.equal(await first, true);
  const third = act(3);
  gates[1]();
  assert.equal(await third, true);
  assert.deepEqual(calls, [1, 3]);
});

test("a published post with no review round still gets a row, so its public comments can be moderated", async () => {
  const { unreviewedPublished } = await import("../src/lib/review-view.ts");
  const built = {
    "/blog/drafts/reviewed/": { title: "Reviewed", status: "published", href: "/blog/reviewed/" },
    "/blog/drafts/never-reviewed/": { title: "Never reviewed", status: "published", href: "/blog/never-reviewed/" },
    "/blog/drafts/still-a-draft/": { title: "Still a draft", status: "draft", href: "/blog/drafts/still-a-draft/" },
  };
  const reviewed = [{ post_path: "/blog/drafts/reviewed/", post_title: "Reviewed", rounds: 1, comments: 0, last_round_at: "2026-10-26T07:00:00Z" }];
  assert.deepEqual(unreviewedPublished(built, reviewed), [{ post_path: "/blog/drafts/never-reviewed/", title: "Never reviewed", href: "/blog/never-reviewed/" }]);
});

test("a code block is pinned with its lines and indentation, every other block with its spacing collapsed", async () => {
  const { pinnedText } = await import("../src/lib/review-blocks.ts");
  assert.equal(pinnedText("pre", "\nif x:\n    print(x)\n"), "if x:\n    print(x)");
  assert.equal(pinnedText("p", "  Evaluation\n  is a loop. "), "Evaluation is a loop.");
});

test("a code block whose indentation or line breaks change gets a new id, so its comments move to earlier text", async () => {
  const [before] = await blockIds([{ kind: "pre", text: "if x:\n    print(x)" }]);
  const [dedented] = await blockIds([{ kind: "pre", text: "if x:\nprint(x)" }]);
  const [joined] = await blockIds([{ kind: "pre", text: "if x: print(x)" }]);
  assert.notEqual(before, dedented);
  assert.notEqual(before, joined);
});

test("a filter on a reviewer or round the review no longer has falls back to every one", async () => {
  const { liveFilter } = await import("../src/lib/review-view.ts");
  const review = { reviewers: [{ id: "r1" }], rounds: [{ id: "n1" }] };
  assert.deepEqual(liveFilter({ reviewer: "r1", round: "n1" }, review), { reviewer: "r1", round: "n1" });
  assert.deepEqual(liveFilter({ reviewer: "deleted", round: "n1" }, review), { reviewer: "", round: "n1" });
  assert.deepEqual(liveFilter({ reviewer: "", round: "gone" }, review), { reviewer: "", round: "" });
});

test("adding many reviewers adds each in order, and a failure keeps the review so far and who is left", async () => {
  const { addEach } = await import("../src/lib/review-view.ts");
  const people = [{ email: "a@example.com" }, { email: "b@example.com" }, { email: "c@example.com" }];
  const seen = [];
  // The callbacks handed to addEach stand in for the members call, inline like test callbacks,
  // so they take no docstring; the test title says what each one models.
  const all = await addEach(people, async (p) => { seen.push(p.email); return { added: seen.length }; });
  assert.deepEqual(seen, ["a@example.com", "b@example.com", "c@example.com"]);
  assert.deepEqual(all, { last: { added: 3 }, left: [], error: null });
  const part = await addEach(people, async (p) => {
    if (p.email === "b@example.com") throw new Error("offline");
    return { added: 1 };
  });
  assert.deepEqual(part, { last: { added: 1 }, left: [people[1], people[2]], error: "offline" });
});

test("a resolved comment leaves the author's page until Show resolved is on, and says how it was handled", () => {
  const open = comment("c1", "p-1", "ann", "r1");
  const done = { ...comment("c2", "p-1", "ann", "r1"), resolved_at: "2026-10-26T21:00:00Z", resolution: "Done in #1211." };
  assert.deepEqual(filtered([open, done], { reviewer: "", round: "", resolved: false }).map((c) => c.id), ["c1"]);
  assert.deepEqual(filtered([open, done], { reviewer: "", round: "", resolved: true }).map((c) => c.id), ["c1", "c2"]);
  assert.equal(resolvedNote(done), "Resolved: Done in #1211.");
  assert.equal(resolvedNote({ ...done, resolution: null }), "Resolved");
  assert.equal(resolvedNote(open), "");
  assert.deepEqual(liveFilter({ reviewer: "gone", round: "", resolved: true }, { reviewers: [], rounds: [] }), { reviewer: "", round: "", resolved: true });
  const detail = { post_path: "/blog/drafts/x/", round: rounds[0], blocks: [{ position: 0, block_id: "p-1", block_kind: "p", text: "Evaluation is a loop." }], reviewers: [], comments: [open, done] };
  assert.deepEqual(roundReading(detail, "").rows[0].comments.map((c) => c.id), ["c1", "c2"], "the round reader keeps the whole record");
});

test("a session or reviewer with no version reads the live draft, as an API from before versions sends none", async () => {
  const { pinnedVersion } = await import("../src/lib/review-view.ts");
  assert.equal(pinnedVersion(2), 2);
  assert.equal(pinnedVersion(null), null);
  assert.equal(pinnedVersion(undefined), null, "landing deploys minutes before the API, whose answer has no version yet");
});
