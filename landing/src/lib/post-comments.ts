// Public comments are plain text, oldest first, with bounded pages and an anonymous posting form.

/** A date and time as the reader's locale shows it. */
const when = (iso: string) => new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });

export interface PublicComment {
  id: string;
  post_path: string;
  name: string | null;
  body: string;
  created_at: string;
}

/** One comment: who wrote it, when, and the text. */
function item(comment: PublicComment): HTMLLIElement {
  const li = document.createElement("li");
  const meta = document.createElement("p");
  meta.className = "commentMeta";
  meta.textContent = `${comment.name ?? "Anonymous"} · ${when(comment.created_at)}`;
  const body = document.createElement("p");
  body.className = "commentBody";
  body.textContent = comment.body;
  li.append(meta, body);
  return li;
}

/** The API's refusal message, or a plain one that preserves the visitor's draft. */
async function problem(response: Response): Promise<string> {
  const body = await response.json().catch(() => null);
  if (typeof body?.detail === "string") {
    const seconds = Number(response.headers.get("retry-after"));
    return response.status === 429 && seconds > 0 ? `${body.detail} Retry in ${seconds} seconds.` : body.detail;
  }
  return response.status === 422 ? "Use a name up to 80 characters and a comment from 1 to 5,000 characters."
    : "Your comment did not post. It is still here; try again in a minute.";
}

/** One public-comment page, shared by the post and its moderation panel. */
export async function commentPage(post: string, cursor: string | null = null): Promise<{ comments: PublicComment[]; next: string | null; notice?: string }> {
  const query = new URLSearchParams({ post, limit: "50" });
  if (cursor) query.set("cursor", cursor);
  const response = await fetch(`/api/blog-comments?${query}`, { headers: { accept: "application/json" } });
  if (response.status === 413 && response.headers.has("x-next-cursor")) {
    return { comments: [], next: response.headers.get("x-next-cursor"), notice: await problem(response) };
  }
  if (!response.ok) throw new Error(await problem(response));
  return { comments: await response.json() as PublicComment[], next: response.headers.get("x-next-cursor") };
}

/** Turns on the form immediately, then loads comments one bounded page at a time. */
export async function startComments(root: HTMLElement): Promise<void> {
  const post = root.dataset.post ?? "";
  const list = root.querySelector<HTMLOListElement>("[data-comment-list]")!;
  const empty = root.querySelector<HTMLElement>("[data-comment-empty]")!;
  const form = root.querySelector<HTMLFormElement>("form")!;
  const status = root.querySelector<HTMLElement>("[data-comment-status]")!;
  const more = root.querySelector<HTMLButtonElement>("[data-comment-more]")!;
  const comments = new Map<string, PublicComment>();
  let cursor: string | null = null;
  let confirmedEmpty = false;
  let skippedNotice: string | undefined;
  let loadStatus: string | undefined;
  let postStatus: string | undefined;
  empty.hidden = true;
  /** Shows list and form messages together so either request cannot hide the other result. */
  const drawStatus = () => { status.textContent = [skippedNotice, loadStatus, postStatus].filter(Boolean).join(" "); };
  /** Merge pages and local posts in chronological order, including posts answered before a page. */
  const draw = () => {
    const ordered = [...comments.values()].sort(
      /** Orders comments by creation time, then id when timestamps match. */
      (a, b) => a.created_at.localeCompare(b.created_at) || a.id.localeCompare(b.id));
    list.replaceChildren(...ordered.map(item));
    empty.hidden = !confirmedEmpty || ordered.length > 0;
  };
  /** Sends the form contents and leaves the visitor's draft intact when posting fails. */
  const submitComment = async (event: Event) => {
    event.preventDefault();
    const data = new FormData(form);
    const submit = form.querySelector<HTMLButtonElement>("button[type=submit]")!;
    submit.disabled = true;
    postStatus = "Posting…";
    drawStatus();
    try {
      const response = await fetch("/api/blog-comments", {
        method: "POST", headers: { "content-type": "application/json", accept: "application/json" },
        body: JSON.stringify({ post, name: String(data.get("name") ?? ""), body: String(data.get("body") ?? "") }),
      });
      if (!response.ok) throw new Error(await problem(response));
      const comment = await response.json() as PublicComment;
      comments.set(comment.id, comment);
      draw();
      form.reset();
      postStatus = "Posted.";
      drawStatus();
    } catch (error) {
      postStatus = (error as Error).message;
      drawStatus();
    } finally {
      submit.disabled = false;
    }
  };
  form.addEventListener("submit", submitComment);
  /** Append a page while retaining comments already loaded or posted and allow retry on failure. */
  const load = async () => {
    if (more.disabled) return;
    more.disabled = true;
    confirmedEmpty = false;
    empty.hidden = true;
    try {
      const page = await commentPage(post, cursor);
      for (const comment of page.comments) comments.set(comment.id, comment);
      cursor = page.next;
      if (page.notice) skippedNotice = page.notice;
      loadStatus = undefined;
      confirmedEmpty = !cursor && !skippedNotice && comments.size === 0;
      draw();
      more.hidden = !cursor;
      more.textContent = page.notice ? "Continue after oversized comment" : "Load more comments";
      drawStatus();
    } catch {
      loadStatus = "Comments could not load. Try loading them again.";
      drawStatus();
      more.hidden = false;
      more.textContent = "Retry loading comments";
    } finally {
      more.disabled = false;
    }
  };
  more.addEventListener("click", load);
  // A page whose script never runs cannot send a native form GET.
  form.querySelector<HTMLButtonElement>("button[type=submit]")!.disabled = false;
  await load();
}
