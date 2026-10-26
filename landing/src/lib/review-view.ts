// What the review layer shows, kept free of the DOM: the API's shapes, filters, grouping by block,
// and the links and exports the author panel builds.

export interface ReviewComment {
  id: string;
  round_id: string;
  reviewer_id: string;
  block_id: string;
  block_kind: string;
  block_order: number;
  block_text: string;
  source_sha256: string;
  body: string;
  created_at: string;
  resolved_at: string | null;
  resolution: string | null;
  round_number?: number;
}

export interface ReviewRound {
  id: string;
  number: number;
  post_title: string;
  source_sha256: string;
  build_commit: string;
  created_by: string;
  created_at: string;
  closed_at: string | null;
  reviewer_ids: string[];
  comment_count: number;
}

export interface Reviewer {
  id: string;
  email: string;
  name: string | null;
  created_at: string;
  revoked_at: string | null;
  rounds: number[];
  comment_count: number;
  token: string | null;
  /** The version of the draft they read, from their latest round; null reads it live. */
  version: number | null;
}

export interface PostReview {
  post_path: string;
  rounds: ReviewRound[];
  reviewers: Reviewer[];
  comments: ReviewComment[];
}

export interface Filter {
  reviewer: string;
  round: string;
  /** Whether resolved comments show; off by default, so resolving a comment hides it from the author view. */
  resolved: boolean;
}

/** The comments one reviewer and one round select ("" means every one), resolved ones only when asked for. */
export function filtered(comments: ReviewComment[], filter: Filter): ReviewComment[] {
  return comments.filter((c) => (!filter.reviewer || c.reviewer_id === filter.reviewer) && (!filter.round || c.round_id === filter.round)
    && (filter.resolved || !c.resolved_at));
}

/** The filter with a reviewer or round the review no longer has reset to every one. */
export function liveFilter(filter: Filter, review: Pick<PostReview, "reviewers" | "rounds">): Filter {
  return {
    ...filter,
    reviewer: review.reviewers.some((r) => r.id === filter.reviewer) ? filter.reviewer : "",
    round: review.rounds.some((r) => r.id === filter.round) ? filter.round : "",
  };
}

/** The version a reviewer reads, or null for the live draft; an API from before versions sends none. */
export function pinnedVersion(version: unknown): number | null {
  return typeof version === "number" ? version : null;
}

/** "Resolved", with the author's note when they left one; "" for an open comment. */
export function resolvedNote(comment: Pick<ReviewComment, "resolved_at" | "resolution">): string {
  if (!comment.resolved_at) return "";
  return comment.resolution ? `Resolved: ${comment.resolution}` : "Resolved";
}

/** Comments placed beside their block when its id is on the page, else listed as on earlier text. */
export function byBlock(comments: ReviewComment[], pageIds: Set<string>): { placed: Map<string, ReviewComment[]>; earlier: ReviewComment[] } {
  const placed = new Map<string, ReviewComment[]>();
  const earlier: ReviewComment[] = [];
  for (const comment of comments) {
    if (!pageIds.has(comment.block_id)) earlier.push(comment);
    else placed.set(comment.block_id, [...(placed.get(comment.block_id) ?? []), comment]);
  }
  return { placed, earlier };
}

/** Whether the comment was made on a deploy after its round's pinned text. */
export function onLaterVersion(comment: ReviewComment, rounds: ReviewRound[]): boolean {
  const round = rounds.find((r) => r.id === comment.round_id);
  return round !== undefined && round.source_sha256 !== comment.source_sha256;
}

/** The post's open round, if one is. */
export function openRound(rounds: ReviewRound[]): ReviewRound | undefined {
  return rounds.find((r) => r.closed_at === null);
}

/** "Name (address)", or the address alone. */
export function reviewerLabel(reviewer: Pick<Reviewer, "email" | "name">): string {
  return reviewer.name ? `${reviewer.name} (${reviewer.email})` : reviewer.email;
}

/** The link a reviewer opens: the token after `#`, so no server or log sees it. */
export function reviewLink(origin: string, token: string): string {
  return `${origin}/blog/drafts/_review#t=${encodeURIComponent(token)}`;
}

/** The export URL for a post or a round, narrowed by the filter. */
export function exportHref(filter: Pick<Filter, "reviewer" | "round"> & { post?: string }, format: "csv" | "json"): string {
  const query = new URLSearchParams({ format });
  if (filter.post) query.set("post_path", filter.post);
  if (filter.round) query.set("round_id", filter.round);
  if (filter.reviewer) query.set("reviewer_id", filter.reviewer);
  return `/blog/drafts/_api/reviews/comments?${query}`;
}

/** Addresses typed one per line, as `address` or `Name <address>`; a line that is neither is returned as the error. */
export function parseAddresses(text: string): { people: { email: string; name?: string }[]; bad: string | null } {
  const people: { email: string; name?: string }[] = [];
  for (const line of text.split("\n").map((l) => l.trim()).filter(Boolean)) {
    const named = /^(.*?)\s*<([^<>\s]+@[^<>\s]+\.[^<>\s]+)>$/.exec(line);
    if (named) people.push(named[1] ? { email: named[2], name: named[1] } : { email: named[2] });
    else if (/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(line)) people.push({ email: line });
    else return { people, bad: line };
  }
  return { people, bad: null };
}

/** Adds `people` one by one; on a failure, stops with the last answer, who is left and the error. */
export async function addEach<P, T>(people: P[], add: (person: P) => Promise<T>): Promise<{ last: T | null; left: P[]; error: string | null }> {
  let last: T | null = null;
  for (const [i, person] of people.entries()) {
    try {
      last = await add(person);
    } catch (error) {
      return { last, left: people.slice(i), error: (error as Error).message };
    }
  }
  return { last, left: [], error: null };
}

/** What an author sees when `oneAtATime` drops their action because another one is still running. */
export const NOT_SENT = "Another change is still saving, so that one was not sent. Try again when it finishes.";

/** `action`, dropping any call made while an earlier one is still running; answers false for a dropped call. */
export function oneAtATime<A extends unknown[]>(action: (...args: A) => Promise<void>): (...args: A) => Promise<boolean> {
  let running = false;
  return async (...args) => {
    if (running) return false;
    running = true;
    try {
      await action(...args);
    } finally {
      running = false;
    }
    return true;
  };
}

/** A date and time as the reader's locale shows it, e.g. "Oct 25, 2026, 3:04 PM". */
export function when(iso: string): string {
  return new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

export interface RoundDetail {
  post_path: string;
  round: ReviewRound;
  blocks: { position: number; block_id: string; block_kind: string; text: string }[];
  reviewers: Reviewer[];
  comments: ReviewComment[];
}

export interface ReviewedPost {
  post_path: string;
  post_title: string;
  rounds: number;
  comments: number;
  last_round_at: string;
}

/** A post as this build has it, keyed by its draft path: the key reviews are stored under. */
export interface BuiltPost {
  title: string;
  status: "draft" | "published";
  href: string;
}

/** Published posts with no review round, listed too so their public comments can be moderated. */
export function unreviewedPublished(built: Record<string, BuiltPost>, reviewed: ReviewedPost[]): { post_path: string; title: string; href: string }[] {
  const seen = new Set(reviewed.map((p) => p.post_path));
  return Object.entries(built)
    .filter(([path, post]) => post.status === "published" && !seen.has(path))
    .map(([path, post]) => ({ post_path: path, title: post.title, href: post.href }));
}

/** A round's pinned blocks in order, each with its comments, and the comments on no pinned block. */
export function roundReading(detail: RoundDetail, reviewer: string): { rows: { block: RoundDetail["blocks"][number]; comments: ReviewComment[] }[]; other: ReviewComment[] } {
  const shown = filtered(detail.comments, { reviewer, round: "", resolved: true });
  const pinned = new Set(detail.blocks.map((b) => b.block_id));
  return {
    rows: detail.blocks.map((block) => ({ block, comments: shown.filter((c) => c.block_id === block.block_id) })),
    other: shown.filter((c) => !pinned.has(c.block_id)),
  };
}

/** How the reviews index labels a reviewed post: under review, closed by publishing, or not in this build. */
export function postState(built: Record<string, BuiltPost>, path: string): { label: string; href: string | null; published: boolean } {
  const post = built[path];
  if (!post) return { label: "Not in this build", href: null, published: false };
  return post.status === "published"
    ? { label: "Published, review closed", href: post.href, published: true }
    : { label: "Draft, under review", href: post.href, published: false };
}
