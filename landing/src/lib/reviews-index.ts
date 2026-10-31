// The drafts list's reviews: every reviewed post, a round read against the text it was pinned to,
// and a published post's public comments with delete. Every call goes through the Worker.
import { call, h, nodes } from "./review-page";
import {
  exportHref, NOT_SENT, oneAtATime, postState, resolvedNote, reviewerLabel, roundReading, unreviewedPublished, when,
  type BuiltPost, type PostReview, type ReviewComment, type ReviewedPost, type RoundDetail,
} from "./review-view";

import { commentPage, type PublicComment } from "./post-comments";

/** A short hash for display, e.g. "a1b2c3d4e5f6". */
const short = (value: string) => value.slice(0, 12);

/** One pinned block as its kind reads: headings bold, list items bulleted, code in monospace. */
function pinnedBlock(kind: string, text: string): HTMLElement {
  if (kind === "h2" || kind === "h3") return h(kind, { class: "reviewPinned" }, text);
  if (kind === "pre") return h("pre", { class: "reviewPinned" }, text);
  if (kind === "li") return h("p", { class: "reviewPinned reviewPinnedItem" }, `• ${text}`);
  return h("p", { class: `reviewPinned${kind === "figcaption" ? " reviewPinnedCaption" : ""}` }, text);
}

/** A comment under a pinned block, labelled with its reviewer and time, and how it was resolved. */
function readerComment(comment: ReviewComment, detail: RoundDetail): HTMLLIElement {
  const who = detail.reviewers.find((r) => r.id === comment.reviewer_id);
  const later = comment.source_sha256 !== detail.round.source_sha256 ? " · on a later version" : "";
  return h("li", { class: comment.resolved_at ? "reviewComment resolved" : "reviewComment" },
    h("p", { class: "reviewCommentMeta" }, `${who ? reviewerLabel(who) : "Deleted reviewer"} · ${when(comment.created_at)}${later}`),
    h("p", { class: "reviewCommentBody" }, comment.body),
    comment.resolved_at && h("p", { class: "reviewResolution" }, resolvedNote(comment)));
}

/** The round reader: the round's pinned text in order, each block followed by its comments. */
async function readRound(body: HTMLElement, roundId: string, built: Record<string, BuiltPost>): Promise<void> {
  const detail = await call<RoundDetail>(`/blog/drafts/_api/reviews/rounds/${encodeURIComponent(roundId)}`);
  const state = postState(built, detail.post_path);
  let reviewer = "";
  const list = h("div", { class: "reviewReading" });
  /** Redraws the pinned text and comments for the chosen reviewer. */
  const draw = () => {
    const { rows, other } = roundReading(detail, reviewer);
    list.replaceChildren(...nodes(...rows.map(({ block, comments }) => h("div", { class: comments.length ? "reviewRow hasComments" : "reviewRow" },
      pinnedBlock(block.block_kind, block.text),
      comments.length > 0 && h("ol", { class: "reviewComments" }, ...comments.map((c) => readerComment(c, detail))))),
    other.length > 0 && h("section", { class: "reviewEarlier" }, h("h3", {}, "On text added after this round was sent"),
      h("ol", { class: "reviewComments" }, ...other.map((c) => h("li", { class: "reviewComment" },
        h("blockquote", { class: "reviewQuote" }, c.block_text), readerComment(c, detail)))))));
  };
  const select = h("select", { "aria-label": "Reviewer" }, h("option", { value: "" }, "Every reviewer"),
    ...detail.reviewers.map((r) => h("option", { value: r.id }, reviewerLabel(r))));
  select.addEventListener("change", () => { reviewer = select.value; draw(); });
  const scope = { post: "", reviewer: "", round: roundId };
  body.replaceChildren(
    h("p", {}, h("a", { href: "#reviews" }, "All reviews")),
    h("h3", {}, `${detail.round.post_title}: round ${detail.round.number}`),
    h("p", { class: "reviewCommentMeta" },
      `Sent ${when(detail.round.created_at)} · ${detail.round.closed_at ? `closed ${when(detail.round.closed_at)}` : "open"} · ${state.label} · source ${short(detail.round.source_sha256)} · build ${short(detail.round.build_commit)}`),
    h("p", { class: "reviewExports" }, state.href && h("a", { href: state.href }, "Open the post"), state.href && " · ", "Download ",
      h("a", { href: exportHref(scope, "csv"), download: "" }, "CSV"), " or ", h("a", { href: exportHref(scope, "json"), target: "_blank" }, "JSON")),
    h("div", { class: "reviewFilters" }, select),
    list,
  );
  draw();
}

/** A published post's public comments, each with a permanent delete run through the panel's `turn`. */
async function publicComments(holder: HTMLElement, href: string, turn: (run: () => Promise<void>) => Promise<boolean>): Promise<void> {
  const status = h("p", { class: "reviewStatus", role: "status" });
  const list = h("ol", { class: "reviewComments" });
  const more = h("button", { type: "button" }, "Load more comments");
  let cursor: string | null = null;
  let skippedNotice: string | undefined;
  const seen = new Set<string>();
  /** One public comment with an author-only delete action. */
  const item = (c: PublicComment) => {
    const remove = h("button", { type: "button", class: "reviewDanger" }, "Delete");
    const item = h("li", { class: "reviewComment" },
      h("p", { class: "reviewCommentMeta" }, `${c.name ?? "Anonymous"} · ${when(c.created_at)}`), h("p", { class: "reviewCommentBody" }, c.body), remove);
    /** Deletes the comment after confirmation, reporting refusal or request errors in the status line. */
    const removeComment = async () => {
      /** Sends the confirmed deletion and updates the panel when the request succeeds or fails. */
      const deleteComment = async () => {
        if (!confirm("Delete this comment for good?")) return;
        try {
          await call(`/blog/drafts/_api/comments/${c.id}`, { method: "DELETE" });
          item.remove();
          status.textContent = "Comment deleted.";
        } catch (error) {
          status.textContent = (error as Error).message;
        }
      };
      const sent = await turn(deleteComment);
      if (!sent) status.textContent = NOT_SENT;
    };
    remove.addEventListener("click", removeComment);
    return item;
  };
  /** Load the next page without dropping previously listed or deletable comments. */
  const load = async () => {
    more.disabled = true;
    try {
      const page = await commentPage(href, cursor);
      for (const comment of page.comments) {
        if (!seen.has(comment.id)) list.append(item(comment));
        seen.add(comment.id);
      }
      cursor = page.next;
      if (page.notice) skippedNotice = page.notice;
      more.hidden = !cursor;
      more.textContent = page.notice ? "Continue after oversized comment" : "Load more comments";
      status.textContent = page.notice ?? skippedNotice ?? (seen.size ? "" : "No public comments yet.");
    } catch (error) {
      status.textContent = (error as Error).message;
      more.hidden = false;
    } finally {
      more.disabled = false;
    }
  };
  /** Loads the next page or explains that another moderation action is still running. */
  const loadNext = async () => {
    const sent = await turn(load);
    if (!sent) status.textContent = NOT_SENT;
  };
  more.addEventListener("click", loadNext);
  holder.replaceChildren(status, list, more);
  await load();
}

/** A published post's "Public comments" button and the holder it fills with them. */
export function moderation(href: string): [HTMLButtonElement, HTMLElement] {
  const audience = h("div", { class: "reviewRounds" });
  const show = h("button", { type: "button" }, "Public comments");
  // Loads and deletes take turns, so a load answered before a delete cannot bring the comment back.
  const turn = oneAtATime((run: () => Promise<void>) => run());
  show.addEventListener("click", () => void turn(() => publicComments(audience, href, turn).catch((error) => {
    audience.replaceChildren(h("p", { class: "reviewStatus" }, (error as Error).message));
  })));
  return [show, audience];
}

/** The index: each reviewed post with its rounds, opened on demand, then published posts never reviewed. */
async function listPosts(body: HTMLElement, built: Record<string, BuiltPost>): Promise<void> {
  const posts = await call<ReviewedPost[]>("/blog/drafts/_api/reviews/posts");
  const unreviewed = unreviewedPublished(built, posts).map((post) => {
    const [showPublic, audience] = moderation(post.href);
    return h("li", { class: "reviewPerson" },
      h("p", {}, h("a", { href: post.href }, h("strong", {}, post.title))),
      h("p", { class: "reviewCommentMeta" }, "Published · no review rounds"),
      h("div", { class: "reviewActions" }, showPublic), audience);
  });
  if (!posts.length && !unreviewed.length) {
    body.replaceChildren(h("p", {}, "No reviews yet. Open a draft and use its Review button to start one."));
    return;
  }
  body.replaceChildren(h("ul", { class: "reviewList" }, ...posts.map((post) => {
    const state = postState(built, post.post_path);
    const rounds = h("div", { class: "reviewRounds" });
    const open = h("button", { type: "button" }, "Rounds");
    open.addEventListener("click", async () => {
      open.disabled = true;
      try {
        const review = await call<PostReview>(`/blog/drafts/_api/reviews?post_path=${encodeURIComponent(post.post_path)}`);
        rounds.replaceChildren(h("ul", { class: "reviewList" }, ...review.rounds.slice().reverse().map((r) => h("li", {},
          h("a", { href: `#round=${r.id}` }, `Round ${r.number}`), ` · ${when(r.created_at)} · ${r.comment_count} comment${r.comment_count === 1 ? "" : "s"}`))),
        h("p", { class: "reviewExports" }, "Download every round: ", h("a", { href: exportHref({ post: post.post_path, reviewer: "", round: "" }, "csv"), download: "" }, "CSV"),
          " or ", h("a", { href: exportHref({ post: post.post_path, reviewer: "", round: "" }, "json"), target: "_blank" }, "JSON")));
      } catch (error) {
        rounds.replaceChildren(h("p", { class: "reviewStatus" }, (error as Error).message));
        open.disabled = false;
      }
    });
    const [showPublic, audience] = state.published && state.href ? moderation(state.href) : [null, null];
    return h("li", { class: "reviewPerson" },
      h("p", {}, state.href ? h("a", { href: state.href }, h("strong", {}, post.post_title)) : h("strong", {}, post.post_title)),
      h("p", { class: "reviewCommentMeta" }, `${state.label} · ${post.rounds} round${post.rounds === 1 ? "" : "s"} · ${post.comments} comment${post.comments === 1 ? "" : "s"} · last sent ${when(post.last_round_at)}`),
      h("div", { class: "reviewActions" }, open, showPublic), rounds, audience);
  }), ...unreviewed));
}

/** Shows the index, or the round the URL's `#round=<id>` names, and follows the hash. */
export async function startIndex(root: HTMLElement): Promise<void> {
  const status = root.querySelector<HTMLElement>("[data-reviews-status]")!;
  const body = root.querySelector<HTMLElement>("[data-reviews-body]")!;
  const built = JSON.parse(root.querySelector("[data-built-posts]")?.textContent ?? "{}") as Record<string, BuiltPost>;
  let shown = 0;
  /** Draws whatever the hash names, unless the hash has moved on while it loaded. */
  const show = async () => {
    const mine = ++shown;
    status.textContent = "Loading reviews…";
    const next = document.createElement("div");
    try {
      const round = /^#round=([0-9a-f-]+)$/.exec(location.hash)?.[1];
      if (round) await readRound(next, round, built);
      else await listPosts(next, built);
      if (mine !== shown) return;
      body.replaceChildren(...next.childNodes);
      status.textContent = "";
      if (round) root.scrollIntoView();
    } catch (error) {
      if (mine === shown) status.textContent = `Reviews could not load: ${(error as Error).message}`;
    }
  };
  window.addEventListener("hashchange", () => void show());
  await show();
}
