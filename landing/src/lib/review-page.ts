// The review layer on a draft page. A reviewer comments beside blocks; an author reads every
// comment in place and runs rounds from the review panel. Every call goes through the Worker.
import { BLOCK_SELECTOR, blockIds, normalize, pinnedText } from "./review-blocks";
import {
  addEach, byBlock, exportHref, filtered, liveFilter, NOT_SENT, oneAtATime, onLaterVersion, openRound, parseAddresses, pinnedVersion, resolvedNote, reviewLink, reviewerLabel, when,
  type Filter, type PostReview, type ReviewComment,
} from "./review-view";

interface PageBlock {
  el: HTMLElement;
  id: string;
  kind: string;
  text: string;
  order: number;
}

interface ReviewerSession {
  email: string;
  name: string | null;
  open_round: number | null;
  can_comment: boolean;
  version: number | null;
}

type Child = Node | string | null | false | undefined;

/** The children worth appending: drops the null and false that conditional parts leave. */
export const nodes = (...children: Child[]) => children.filter((c): c is Node | string => Boolean(c));

/** An element with attributes and children; text is always set as text, never as markup. */
export function h<K extends keyof HTMLElementTagNameMap>(tag: K, attrs: Record<string, string> = {}, ...children: Child[]): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
  for (const child of children) if (child) node.append(child);
  return node;
}

/** The message an API refusal carries, or a plain one for its status. */
async function problem(response: Response): Promise<string> {
  const body = await response.json().catch(() => null);
  if (typeof body?.detail === "string") return body.detail;
  return response.status === 422 ? "Check what you typed and try again." : `That did not work (${response.status}). Try again.`;
}

/** A JSON call through the Worker; a refusal throws its message. */
export async function call<T>(url: string, init: RequestInit = {}): Promise<T> {
  const headers: Record<string, string> = { accept: "application/json" };
  if (init.body) headers["content-type"] = "application/json";
  const response = await fetch(url, { ...init, headers, credentials: "same-origin" });
  if (!response.ok) throw new Error(await problem(response));
  return (await response.json()) as T;
}

const SKIP = ".anchor, .copyCode, [data-review-ui]";
const SPACED = new Set(["TD", "TH", "TR", "LI", "P", "BR", "DIV", "DT", "DD"]);

/** A block's reading text: anchors, copy buttons and review controls left out, cells spaced apart. */
function textOf(node: Node): string {
  if (node.nodeType === Node.TEXT_NODE) return node.textContent ?? "";
  if (!(node instanceof Element) || node.matches(SKIP)) return "";
  const inner = [...node.childNodes].map(textOf).join("");
  return SPACED.has(node.tagName) ? ` ${inner} ` : inner;
}

/** Blocks that take comments: inside a figure only its caption, and a paragraph only on its own. */
function commentable(prose: Element): HTMLElement[] {
  return [...prose.querySelectorAll<HTMLElement>(BLOCK_SELECTOR)].filter((el) => {
    if (el.closest("[data-review-ui]")) return false;
    if (el.closest("figure") && el.tagName !== "FIGCAPTION") return false;
    if (el.tagName === "P" && el.parentElement?.closest("li, blockquote, figcaption, td, th")) return false;
    return normalize(textOf(el)) !== "";
  });
}

// Review finding (a nested list edit moves the parent's comments): by design. A list item's pinned
// text includes its sub-list as the reviewer read it, so once that changes the quote no longer
// matches the page, and "On earlier text", with the quote, is where the comment belongs.
/** The page's commentable blocks, in order, with their ids. */
export async function pageBlocks(prose: Element): Promise<PageBlock[]> {
  const raw = commentable(prose).map((el) => {
    const kind = el.tagName.toLowerCase();
    return { el, kind, text: pinnedText(kind, textOf(el)) };
  });
  const ids = await blockIds(raw);
  return raw.map((block, order) => ({ ...block, id: ids[order], order }));
}

/** A meta tag's content, or "". */
const meta = (name: string) => document.querySelector<HTMLMetaElement>(`meta[name="${name}"]`)?.content ?? "";

/** One comment as a list item: its label line, the text, how it was resolved, and any author `actions`. */
function commentItem(comment: ReviewComment, label: string, actions?: Child): HTMLLIElement {
  return h("li", { class: comment.resolved_at ? "reviewComment resolved" : "reviewComment" },
    h("p", { class: "reviewCommentMeta" }, label), h("p", { class: "reviewCommentBody" }, comment.body),
    comment.resolved_at && h("p", { class: "reviewResolution" }, resolvedNote(comment)), actions);
}

/** The sheet that lists one block's comments and, when allowed, takes a new one. */
class Sheet {
  readonly dialog: HTMLDialogElement;

  /** Binds the page's one comment dialog. */
  constructor(dialog: HTMLDialogElement) {
    this.dialog = dialog;
    dialog.addEventListener("click", (event) => { if (event.target === dialog) dialog.close(); });
  }

  /** Opens for `quote` with `items`; `save` adds the comment form and resolves when stored. */
  open(quote: string, items: HTMLLIElement[], save?: (body: string) => Promise<void>): void {
    const close = h("button", { type: "button", class: "reviewClose", "aria-label": "Close" }, "×");
    close.addEventListener("click", () => this.dialog.close());
    const parts: Child[] = [
      h("div", { class: "reviewSheetHead" }, h("h2", {}, items.length ? "Comments" : "Comment"), close),
      h("blockquote", { class: "reviewQuote" }, quote),
      items.length > 0 && h("ol", { class: "reviewComments" }, ...items),
    ];
    if (save) {
      const box = h("textarea", { name: "body", rows: "4", required: "", "aria-label": "Your comment" });
      const status = h("p", { class: "reviewStatus", role: "status" });
      const submit = h("button", { type: "submit", class: "reviewPrimary" }, "Save");
      const cancel = h("button", { type: "button" }, "Cancel");
      cancel.addEventListener("click", () => this.dialog.close());
      const form = h("form", { class: "reviewForm" }, box, h("div", { class: "reviewActions" }, submit, cancel), status);
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        submit.disabled = true;
        status.textContent = "Saving…";
        try {
          await save(box.value);
          // Closed mid-save and reopened on another block, the dialog now holds a different form.
          if (form.isConnected) this.dialog.close();
        } catch (error) {
          status.textContent = `${(error as Error).message} Your comment is still here.`;
        } finally {
          submit.disabled = false;
        }
      });
      parts.push(form);
    }
    this.dialog.replaceChildren(...nodes(...parts));
    this.dialog.showModal();
    (this.dialog.querySelector("textarea") ?? close).focus();
  }
}

/** Comment buttons in a gutter beside the prose, positioned over each block without touching it. */
class Gutter {
  readonly layer: HTMLElement;
  private readonly prose: HTMLElement;
  private placed: { block: PageBlock; button: HTMLButtonElement }[] = [];
  private readonly buttons = new Map<HTMLElement, HTMLButtonElement>();
  private readonly hovered = new WeakSet<HTMLElement>();

  /** Adds the gutter layer to the prose and keeps it aligned as the page reflows. */
  constructor(prose: HTMLElement) {
    this.prose = prose;
    this.layer = h("div", { class: "reviewGutter", "data-review-ui": "" });
    prose.classList.add("reviewing");
    prose.append(this.layer);
    new ResizeObserver(() => this.align()).observe(prose);
  }

  /** Lights a block's current button while the pointer is over the block; bound once per block. */
  private hover(el: HTMLElement): void {
    if (this.hovered.has(el)) return;
    this.hovered.add(el);
    el.addEventListener("pointerenter", () => this.buttons.get(el)?.classList.add("near"));
    el.addEventListener("pointerleave", () => this.buttons.get(el)?.classList.remove("near"));
  }

  /** Shows a button on each block with comments, and on every block when `canAdd`. */
  render(blocks: PageBlock[], counts: Map<string, number>, canAdd: boolean, open: (block: PageBlock) => void): void {
    this.placed = blocks.filter((b) => canAdd || counts.has(b.id)).map((block) => {
      const count = counts.get(block.id) ?? 0;
      const label = count ? `${count} comment${count === 1 ? "" : "s"} on this paragraph` : "Comment on this paragraph";
      const button = h("button", { type: "button", class: count ? "reviewMark hasComments" : "reviewMark", "aria-label": label }, count ? String(count) : "+");
      button.addEventListener("click", () => open(block));
      this.hover(block.el);
      return { block, button };
    });
    this.buttons.clear();
    for (const { block, button } of this.placed) this.buttons.set(block.el, button);
    this.layer.replaceChildren(...this.placed.map((p) => p.button));
    this.align();
  }

  /** Moves each button level with the top of its block. */
  align(): void {
    const top = this.prose.getBoundingClientRect().top;
    for (const { block, button } of this.placed) button.style.top = `${block.el.getBoundingClientRect().top - top}px`;
  }
}

/** The "On earlier text" list after the prose: comments whose block is no longer on the page. */
function earlierList(prose: HTMLElement, comments: ReviewComment[], label: (c: ReviewComment) => string, actions?: (c: ReviewComment) => Child): void {
  prose.querySelector(":scope > .reviewEarlier")?.remove();
  if (!comments.length) return;
  const items = comments.map((c) => {
    const item = commentItem(c, label(c), actions?.(c));
    item.prepend(h("blockquote", { class: "reviewQuote" }, c.block_text));
    return item;
  });
  prose.append(h("section", { class: "reviewEarlier", "data-review-ui": "", "aria-labelledby": "review-earlier" },
    h("h2", { id: "review-earlier" }, "On earlier text"),
    h("p", {}, "The text these comments were made on has since changed or gone."),
    h("ol", { class: "reviewComments" }, ...items)));
}

/** Reviewer mode: their own comments in place, and a comment form while their round is open. */
async function startReviewer(root: HTMLElement, prose: HTMLElement, post: string, alsoAuthor: boolean): Promise<void> {
  document.querySelector<HTMLElement>(".postHead .back")?.setAttribute("hidden", "");
  const [session, mine] = await Promise.all([
    call<ReviewerSession>(`${post}_review/session`),
    call<ReviewComment[]>(`${post}_review/comments`),
  ]);
  const bar = root.querySelector<HTMLElement>("[data-review-bar]")!;
  bar.replaceChildren(...nodes(
    h("p", {}, `Reviewing as ${session.name ?? session.email}. Your comments are visible only to you and the authors.`),
    pinnedVersion(session.version) !== null && h("p", {}, `You are reading version ${session.version} of this draft, as it was when you were invited.`),
    !session.can_comment && h("p", {}, "This review round has closed. Your earlier comments are below."),
    alsoAuthor && h("p", {}, h("a", { href: `${post}_review/leave` }, "Switch to author view")),
  ));
  bar.hidden = false;
  const blocks = await pageBlocks(prose);
  const gutter = new Gutter(prose);
  const sheet = new Sheet(root.querySelector("dialog")!);
  /** "Round N · time" for one of the reviewer's own comments. */
  const label = (c: ReviewComment) => `Round ${c.round_number} · ${when(c.created_at)}`;
  /** Redraws the gutter and the earlier-text list from `mine`. */
  const draw = () => {
    const { placed, earlier } = byBlock(mine, new Set(blocks.map((b) => b.id)));
    gutter.render(blocks, new Map([...placed].map(([id, list]) => [id, list.length])), session.can_comment, (block) => {
      const items = (placed.get(block.id) ?? []).map((c) => commentItem(c, label(c)));
      const save = session.can_comment ? async (body: string) => {
        const stored = await call<ReviewComment>(`${post}_review/comments`, { method: "POST", body: JSON.stringify({
          block_id: block.id, block_kind: block.kind, block_order: block.order, block_text: block.text, source_sha256: meta("ge-draft-source"), body,
        }) });
        mine.push(stored);
        draw();
      } : undefined;
      sheet.open(block.text, items, save);
    });
    earlierList(prose, earlier, label);
  };
  draw();
}

/** Author mode: every reviewer's comments in place, and the review panel. */
async function startAuthor(root: HTMLElement, prose: HTMLElement, post: string): Promise<void> {
  const panel = root.querySelector<HTMLElement>("[data-review-panel]")!;
  const body = panel.querySelector<HTMLElement>("[data-panel-body]")!;
  const status = panel.querySelector<HTMLElement>("[data-panel-status]")!;
  const openButton = document.querySelector<HTMLButtonElement>("[data-review-open]");
  /** Shows or hides the panel, keeping `#review` in step. */
  const show = (open: boolean) => {
    panel.hidden = !open;
    document.body.classList.toggle("reviewPanelOpen", open);
    history.replaceState(null, "", open ? "#review" : location.pathname + location.search);
  };
  openButton?.removeAttribute("hidden");
  openButton?.addEventListener("click", () => show(panel.hidden !== false));
  panel.querySelector("[data-panel-close]")?.addEventListener("click", () => show(false));
  if (location.hash === "#review") show(true);

  const blocks = await pageBlocks(prose);
  const gutter = new Gutter(prose);
  const sheet = new Sheet(root.querySelector("dialog")!);
  const filter: Filter = { reviewer: "", round: "", resolved: false };
  let review: PostReview = await call<PostReview>(`/blog/drafts/_api/reviews?post_path=${encodeURIComponent(post)}`);
  /** "Name (address) · Round N · time", marked when made on a later version. */
  const label = (c: ReviewComment) => {
    const who = review.reviewers.find((r) => r.id === c.reviewer_id);
    const round = review.rounds.find((r) => r.id === c.round_id);
    const later = onLaterVersion(c, review.rounds) ? " · on a later version" : "";
    return `${who ? reviewerLabel(who) : "Deleted reviewer"} · Round ${round?.number ?? "?"} · ${when(c.created_at)}${later}`;
  };
  /** Runs author work that answers with the post's review, then redraws; one action at a time. */
  const runOnce = oneAtATime(async (work: () => Promise<PostReview>, done: string) => {
    status.textContent = "Working…";
    try {
      review = await work();
      Object.assign(filter, liveFilter(filter, review));
      status.textContent = done;
      draw();
    } catch (error) {
      status.textContent = (error as Error).message;
    }
  });
  /** `runOnce`, telling the author when a call was not sent because another action is still saving. */
  const run = async (work: () => Promise<PostReview>, done: string) => {
    if (!(await runOnce(work, done))) status.textContent = NOT_SENT;
  };
  /** Runs one author call that answers with the post's review. */
  const act = (url: string, init: RequestInit, done = "") => run(() => call<PostReview>(url, init), done);
  /** Addresses an add left unsent after a failure, put back in the box when it redraws. */
  let unsent = "";

  /** Resolve, with an optional note the reviewer sees, or Reopen once resolved; either closes the sheet. */
  const resolveControls = (c: ReviewComment): HTMLElement => {
    const url = `/blog/drafts/_api/reviews/comments/${c.id}`;
    if (c.resolved_at) {
      const reopen = h("button", { type: "button" }, "Reopen");
      reopen.addEventListener("click", () => { sheet.dialog.close(); void act(`${url}/reopen`, { method: "POST" }, "Reopened."); });
      return h("div", { class: "reviewActions" }, reopen);
    }
    const note = h("input", { type: "text", "aria-label": "How it was handled (optional)", placeholder: "How it was handled (optional)" });
    const form = h("form", { class: "reviewResolve" }, note, h("button", { type: "submit" }, "Resolve"));
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      sheet.dialog.close();
      void act(`${url}/resolve`, { method: "POST", body: JSON.stringify({ resolution: note.value }) }, "Resolved.");
    });
    return form;
  };

  /** The rounds list and the start-round form. */
  const roundsSection = () => {
    const open = openRound(review.rounds);
    const next = review.rounds.length + 1;
    const active = review.reviewers.filter((r) => !r.revoked_at);
    const picks = active.map((r) => h("label", { class: "reviewCheck" }, h("input", { type: "checkbox", value: r.id, checked: "" }), reviewerLabel(r)));
    const addresses = h("textarea", { rows: "3", placeholder: "reader@example.com\nAda Lovelace <ada@example.com>", "aria-label": "Add reviewers, one address per line" });
    const start = h("button", { type: "submit", class: open ? "" : "reviewPrimary" }, `Start round ${next}`);
    const form = h("form", { class: "reviewForm" },
      open && h("p", {}, `Pins the current text and closes round ${open.number}. To share round ${open.number} with more people, add them under Reviewers instead.`),
      picks.length > 0 && h("fieldset", {}, h("legend", {}, "Reviewers"), ...picks),
      h("label", {}, "Add reviewers, one address per line", addresses), start);
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const { people, bad } = parseAddresses(addresses.value);
      if (bad) { status.textContent = `"${bad}" is not an email address.`; return; }
      if (open && !confirm(`Starting round ${next} closes round ${open.number}. Reviewers left out of round ${next} can no longer comment.`)) return;
      const chosen = [...form.querySelectorAll<HTMLInputElement>("input[type=checkbox]:checked")].map((i) => i.value);
      void act("/blog/drafts/_api/reviews/rounds", { method: "POST", body: JSON.stringify({
        post_path: post, post_title: document.querySelector(".postHead h1")?.textContent?.trim() ?? post,
        source_sha256: meta("ge-draft-source"), build_commit: meta("ge-build-commit"),
        blocks: blocks.map((b) => ({ id: b.id, kind: b.kind, text: b.text })), reviewer_ids: chosen, add: people,
      }) }, `Round ${next} started. Copy each reviewer's link below and send it to them.`);
    });
    const items = review.rounds.slice().reverse().map((r) => h("li", {},
      h("strong", {}, `Round ${r.number}`), ` · ${when(r.created_at)} · ${r.reviewer_ids.length} reviewer${r.reviewer_ids.length === 1 ? "" : "s"} · ${r.comment_count} comment${r.comment_count === 1 ? "" : "s"} · ${r.closed_at ? "closed" : "open"}`));
    // With a round open, starting the next one is tucked away so the box people reach for adds to the open round.
    return h("section", { class: "reviewSection" }, h("h3", {}, "Rounds"),
      items.length ? h("ul", { class: "reviewList" }, ...items) : h("p", {}, "No round yet. Start one to get links for your reviewers."),
      open ? h("details", { class: "reviewNext" }, h("summary", {}, `Start round ${next}…`), form) : form);
  };

  /** The reviewer table: links to copy, revoke and delete, and adding to the open round. */
  const reviewersSection = () => {
    const open = openRound(review.rounds);
    const rows = review.reviewers.map((r) => {
      const copy = r.token ? h("button", { type: "button" }, "Copy link") : null;
      copy?.addEventListener("click", async () => {
        const link = reviewLink(location.origin, r.token!);
        try { await navigator.clipboard.writeText(link); copy.textContent = "Copied"; } catch { prompt("Copy this link", link); }
      });
      const revoke = !r.revoked_at && h("button", { type: "button" }, "Revoke");
      if (revoke) revoke.addEventListener("click", () => {
        if (confirm(`Turn off ${r.email}'s link? Their comments stay.`)) void act(`/blog/drafts/_api/reviews/reviewers/${r.id}/revoke`, { method: "POST" }, `${r.email}'s link is off.`);
      });
      const remove = h("button", { type: "button", class: "reviewDanger" }, "Delete");
      remove.addEventListener("click", () => {
        if (confirm(`Delete ${r.email} and their ${r.comment_count} comment${r.comment_count === 1 ? "" : "s"} in every round?`)) {
          void act(`/blog/drafts/_api/reviews/reviewers/${r.id}`, { method: "DELETE" }, `${r.email} deleted.`);
        }
      });
      const rounds = r.rounds.length ? `Round${r.rounds.length === 1 ? "" : "s"} ${r.rounds.join(", ")}` : "No round";
      const version = pinnedVersion(r.version) === null ? "reads the live draft" : `reads version ${r.version}`;
      return h("li", { class: "reviewPerson" },
        h("p", {}, h("strong", {}, reviewerLabel(r)), r.revoked_at ? h("span", { class: "reviewBadge" }, "Link off") : null),
        h("p", { class: "reviewCommentMeta" }, `${rounds} · ${version} · ${r.comment_count} comment${r.comment_count === 1 ? "" : "s"}`),
        h("div", { class: "reviewActions" }, copy, revoke, remove));
    });
    let add: HTMLFormElement | null = null;
    if (open) {
      const label = `Add reviewers to round ${open.number}, one address per line`;
      const addresses = h("textarea", { rows: "3", placeholder: "reader@example.com\nAda Lovelace <ada@example.com>", "aria-label": label });
      addresses.value = unsent;
      const submit = h("button", { type: "submit", class: "reviewPrimary" }, `Add to round ${open.number}`);
      add = h("form", { class: "reviewForm" }, h("label", {}, label, addresses), submit);
      add.addEventListener("submit", async (event) => {
        event.preventDefault();
        const { people, bad } = parseAddresses(addresses.value);
        if (bad) { status.textContent = `"${bad}" is not an email address.`; return; }
        if (people.length === 0) return;
        // Locked while adding: the redraw replaces this box, so anything typed meanwhile would be lost.
        addresses.readOnly = submit.disabled = true;
        await run(async () => {
          const { last, left, error } = await addEach(people, (person) =>
            call<PostReview>(`/blog/drafts/_api/reviews/rounds/${open.id}/members`, { method: "POST", body: JSON.stringify({ ...person, post_path: post }) }));
          unsent = left.map((p) => (p.name ? `${p.name} <${p.email}>` : p.email)).join("\n");
          if (error) {
            if (last) { review = last; draw(); }
            throw new Error(`Added ${people.length - left.length} of ${people.length}. The rest are still in the box: ${error}`);
          }
          return last!;
        }, `${people.length} added to round ${open.number}. Copy each link below.`);
        addresses.readOnly = submit.disabled = false;
      });
    }
    return h("section", { class: "reviewSection" }, h("h3", {}, "Reviewers"),
      rows.length ? h("ul", { class: "reviewList" }, ...rows) : h("p", {}, "No reviewers yet."), add);
  };

  /** The reviewer and round filters, and the exports they narrow. */
  const showSection = () => {
    /** A filter select for `key`, set to the current choice; changing it redraws. */
    const pick = (label: string, key: "reviewer" | "round", options: [string, string][]) => {
      const select = h("select", { "aria-label": label }, h("option", { value: "" }, `Every ${label.toLowerCase()}`),
        ...options.map(([value, text]) => { const o = h("option", { value }, text); o.selected = filter[key] === value; return o; }));
      select.addEventListener("change", () => { filter[key] = select.value; draw(); });
      return select;
    };
    const scope = { ...filter, post };
    const resolvedCount = review.comments.filter((c) => c.resolved_at).length;
    const showResolved = h("input", { type: "checkbox" });
    showResolved.checked = filter.resolved;
    showResolved.addEventListener("change", () => { filter.resolved = showResolved.checked; draw(); });
    return h("section", { class: "reviewSection" }, h("h3", {}, "Show"),
      h("div", { class: "reviewFilters" },
        pick("Reviewer", "reviewer", review.reviewers.map((r) => [r.id, reviewerLabel(r)])),
        pick("Round", "round", review.rounds.map((r) => [r.id, `Round ${r.number}`]))),
      h("label", { class: "reviewCheck" }, showResolved, `Show resolved (${resolvedCount})`),
      h("p", { class: "reviewExports" }, "Download ", h("a", { href: exportHref(scope, "csv"), download: "" }, "CSV"), " or ",
        h("a", { href: exportHref(scope, "json"), target: "_blank" }, "JSON"), " · ", h("a", { href: "/blog/drafts/#reviews" }, "All reviews")));
  };

  /** Redraws the comments in place and the panel from `review` and `filter`. */
  const draw = () => {
    const shown = filtered(review.comments, filter);
    const { placed, earlier } = byBlock(shown, new Set(blocks.map((b) => b.id)));
    gutter.render(blocks, new Map([...placed].map(([id, list]) => [id, list.length])), false, (block) =>
      sheet.open(block.text, (placed.get(block.id) ?? []).map((c) => commentItem(c, label(c), resolveControls(c)))));
    earlierList(prose, earlier, label, resolveControls);
    body.replaceChildren(roundsSection(), reviewersSection(), showSection());
  };
  draw();
}

/** Starts the review layer in the mode the Worker reports for this page's cookies. */
export async function start(root: HTMLElement): Promise<void> {
  const prose = document.querySelector<HTMLElement>(".post .prose");
  const post = root.dataset.post ?? "";
  if (!prose || !post) return;
  try {
    const mode = await call<{ mode: "reviewer" | "author"; alsoAuthor: boolean }>(`${post}_review/mode`);
    if (mode.mode === "reviewer") await startReviewer(root, prose, post, mode.alsoAuthor);
    else await startAuthor(root, prose, post);
  } catch (error) {
    const bar = root.querySelector<HTMLElement>("[data-review-bar]")!;
    bar.replaceChildren(h("p", {}, `Review tools could not load: ${(error as Error).message}`));
    bar.hidden = false;
  }
}
