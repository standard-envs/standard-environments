import { diffSequence, tokens } from "./text-diff";

// Text a reader never sees as page copy; svg text cannot hold HTML marks.
const HIDDEN = new Set(["STYLE", "SCRIPT", "NOSCRIPT", "TEMPLATE", "TEXTAREA", "TITLE"]);
const MARK = "ge-redline";
// GitHub's word-highlight colours, forced so a page's own styles cannot hide a mark.
const STYLE = `ins.${MARK}{background:#aceebb!important;color:#1f2328!important;text-decoration:none!important;border-radius:2px}`
  + `del.${MARK}{background:#ffcecb!important;color:#1f2328!important;text-decoration:line-through!important;border-radius:2px}`
  + `del.${MARK}+ins.${MARK}{margin-left:2px}del.${MARK}-block{display:block}`;

/** A revised document with its changes marked, and how many words each side changed. */
export type MarkedRedline = { html: string; added: number; removed: number };

/** Collect the text nodes a reader sees as page copy, in document order. */
function textBlocks(page: Document): Text[] {
  const walker = page.createTreeWalker(page.body, NodeFilter.SHOW_TEXT);
  const blocks: Text[] = [];
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const parent = node.parentElement;
    if (!node.nodeValue?.trim() || !parent || HIDDEN.has(parent.tagName) || parent.closest("svg")) continue;
    blocks.push(node as Text);
  }
  return blocks;
}

/** Compare blocks by their words, so reflowed whitespace is not a change. */
function normalized(node: Text): string {
  return (node.nodeValue ?? "").replace(/\s+/g, " ").trim();
}

/** Count the words in *parts*. */
function words(parts: readonly string[]): number {
  return parts.filter((part) => part.trim()).length;
}

/** Mark *original*'s text changes on *revised*, or null when either has no page text. */
export function markRedline(original: string, revised: string): MarkedRedline | null {
  const parser = new DOMParser();
  const before = parser.parseFromString(original, "text/html");
  const after = parser.parseFromString(revised, "text/html");
  const old = textBlocks(before), next = textBlocks(after);
  if (!old.length || !next.length) return null;
  const counts = { added: 0, removed: 0 };
  /** Make a mark element in the revised document holding *text*. */
  const mark = (tag: "ins" | "del", text: string, block = false) => {
    const element = after.createElement(tag);
    element.className = block ? `${MARK} ${MARK}-block` : MARK;
    element.textContent = text;
    return element;
  };

  /** Mark one changed block against the block it replaced, word by word. */
  function markPair(previous: Text, node: Text) {
    const a = tokens(previous.nodeValue ?? ""), b = tokens(node.nodeValue ?? "");
    const ops = diffSequence(a, b);
    const shared = ops.filter((op) => op.kind === "equal" && a[op.a].trim()).length;
    if (shared * 2 < Math.max(words(a), words(b))) {
      // Mostly rewritten: old text struck whole, then the new text, so words never interleave.
      counts.removed += words(a); counts.added += words(b);
      node.replaceWith(mark("del", (previous.nodeValue ?? "").trim()), after.createTextNode(" "), mark("ins", node.nodeValue ?? ""));
      return;
    }
    const parts: { kind: "equal" | "insert" | "delete"; text: string }[] = [];
    for (const op of ops) {
      const text = op.kind === "insert" ? b[op.b] : a[op.a];
      const last = parts.at(-1);
      if (last?.kind === op.kind) last.text += text; else parts.push({ kind: op.kind, text });
    }
    node.replaceWith(...parts.map((part) => {
      if (part.kind === "equal") return after.createTextNode(part.text);
      counts[part.kind === "insert" ? "added" : "removed"] += words(tokens(part.text));
      return mark(part.kind === "insert" ? "ins" : "del", part.text);
    }));
  }

  /** Mark one run of changed blocks: pairs word by word, then whole added or removed blocks. */
  function flush(deleted: Text[], inserted: Text[], anchor: Text | undefined) {
    const paired = Math.min(deleted.length, inserted.length);
    for (let index = 0; index < paired; index += 1) markPair(deleted[index], inserted[index]);
    for (const node of inserted.slice(paired)) {
      counts.added += words(tokens(node.nodeValue ?? ""));
      node.replaceWith(mark("ins", node.nodeValue ?? ""));
    }
    for (const node of deleted.slice(paired)) {
      counts.removed += words(tokens(node.nodeValue ?? ""));
      const removed = mark("del", (node.nodeValue ?? "").trim(), true);
      // Where the block stood: before the next unchanged text, else at the end of the page.
      if (anchor?.parentNode) anchor.parentNode.insertBefore(removed, anchor); else after.body.append(removed);
    }
  }

  let deleted: Text[] = [], inserted: Text[] = [];
  for (const op of diffSequence(old.map(normalized), next.map(normalized))) {
    if (op.kind === "delete") deleted.push(old[op.a]);
    else if (op.kind === "insert") inserted.push(next[op.b]);
    else { flush(deleted, inserted, next[op.b]); deleted = []; inserted = []; }
  }
  flush(deleted, inserted, undefined);
  const style = after.createElement("style");
  style.textContent = STYLE;
  after.head.append(style);
  return { html: `<!doctype html>${after.documentElement.outerHTML}`, ...counts };
}
