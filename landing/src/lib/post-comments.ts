// A published post's public comments: listed oldest first, and a form anyone may post with.
// Comments are set as text, so nothing a visitor writes becomes markup or a link.

/** A date and time as the reader's locale shows it. */
const when = (iso: string) => new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });

interface PublicComment {
  id: string;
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

/** The API's refusal message, or a plain one. */
async function problem(response: Response): Promise<string> {
  const body = await response.json().catch(() => null);
  return typeof body?.detail === "string" ? body.detail : "Your comment did not post. It is still here; try again in a minute.";
}

/** Turns on the form, then loads the post's comments; the form must not wait on the list. */
export async function startComments(root: HTMLElement): Promise<void> {
  const post = root.dataset.post ?? "";
  const list = root.querySelector<HTMLOListElement>("[data-comment-list]")!;
  const empty = root.querySelector<HTMLElement>("[data-comment-empty]")!;
  const form = root.querySelector<HTMLFormElement>("form")!;
  const status = root.querySelector<HTMLElement>("[data-comment-status]")!;
  // Comments posted before the list loads, kept when it arrives (it may predate them).
  const posted: PublicComment[] = [];
  // Ids on screen: a post whose answer comes after the list already showed it is not added twice.
  const listed = new Set<string>();
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const data = new FormData(form);
    const submit = form.querySelector<HTMLButtonElement>("button[type=submit]")!;
    submit.disabled = true;
    status.textContent = "Posting…";
    try {
      const response = await fetch("/api/blog-comments", {
        method: "POST", headers: { "content-type": "application/json", accept: "application/json" },
        body: JSON.stringify({ post, name: String(data.get("name") ?? ""), body: String(data.get("body") ?? "") }),
      });
      if (!response.ok) throw new Error(await problem(response));
      const comment = (await response.json()) as PublicComment;
      posted.push(comment);
      if (!listed.has(comment.id)) list.append(item(comment));
      listed.add(comment.id);
      empty.hidden = true;
      form.reset();
      status.textContent = "Posted.";
    } catch (error) {
      status.textContent = (error as Error).message;
    } finally {
      submit.disabled = false;
    }
  });
  // The markup ships the button off, so a page whose script never runs cannot send the comment as a GET.
  form.querySelector<HTMLButtonElement>("button[type=submit]")!.disabled = false;
  try {
    const response = await fetch(`/api/blog-comments?post=${encodeURIComponent(post)}`, { headers: { accept: "application/json" } });
    if (!response.ok) throw new Error(await problem(response));
    const loaded = (await response.json()) as PublicComment[];
    const ids = new Set(loaded.map((c) => c.id));
    const comments = [...loaded, ...posted.filter((c) => !ids.has(c.id))];
    for (const comment of comments) listed.add(comment.id);
    list.replaceChildren(...comments.map(item));
    empty.hidden = comments.length > 0;
  } catch {
    empty.textContent = "Comments are unavailable right now.";
    empty.hidden = false;
  }
}
