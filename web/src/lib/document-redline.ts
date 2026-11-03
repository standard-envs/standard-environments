import { diffSequence, tokens } from "./text-diff";

// Text a reader never sees as page copy, including under `hidden`; svg text cannot hold HTML marks.
const HIDDEN = new Set(["STYLE", "SCRIPT", "NOSCRIPT", "TEMPLATE", "TEXTAREA", "TITLE"]);
const UNMARKED = "svg, [hidden]";
// Elements whose text reads as one unit, so inline markup inside them never splits words; a button
// is one too, so a label never moves to the control beside it.
const BLOCKS = "address,article,aside,blockquote,button,caption,dd,details,div,dl,dt,figcaption,figure,footer,form,"
  + "h1,h2,h3,h4,h5,h6,header,li,main,nav,ol,p,pre,section,summary,table,tbody,td,tfoot,th,thead,tr,ul";
// Elements with no text that still split the words around them on the page.
const BREAKS = new Set(["br", "hr", "img", "picture", "svg", "math", "video", "audio", "iframe", "canvas", "object", "embed", "input", "select", "textarea"]);
// A removed block goes inside these, since a sibling of a cell or item breaks its table or list.
const CONTAINED = new Set(["LI", "TD", "TH", "TR", "DT", "DD", "TBODY", "THEAD", "TFOOT", "CAPTION", "SUMMARY"]);
// A removed item of one of these, before a kept item of the same kind, gets an item of its own.
const ITEMS = new Set(["LI", "DT", "DD"]);
const MARK = "ge-redline";
// GitHub's word-highlight colours on each mark's own style attribute, where `!important` beats any
// page rule; `inherit` keeps a mark hidden along with a part of the page the page itself hides.
const SHOWN = "visibility:inherit!important;opacity:1!important;border-radius:2px";
const LOOK = {
  ins: `background:#aceebb!important;color:#1f2328!important;text-decoration:none!important;${SHOWN}`,
  del: `background:#ffcecb!important;color:#1f2328!important;text-decoration:line-through!important;${SHOWN}`,
};
// The one rule a style attribute cannot say: room between a struck word and the word replacing it.
// A page's own `ins.ge-redline` gets only this spacing: the look is on generated marks alone, and a
// page can paint any text green with its own CSS whatever the class is called.
const STYLE = `del.${MARK}+ins.${MARK}{margin-left:2px}`;

/** A revised document with its changes marked, and how many words each side changed. */
export type MarkedRedline = { html: string; added: number; removed: number };

/** One token of a text node: whitespace (`word` null), or part of block word `word`, `first` when it starts it. */
type Piece = { text: string; word: number | null; first: boolean };

/** One block element's visible text: its text nodes, its words, and each node's pieces of those words. */
type Block = { element: Element; nodes: Text[]; words: string[]; pieces: Map<Text, Piece[]> };

/** Whether *node* is page copy a reader sees: not blank, hidden, or svg text. */
function seen(node: Text): boolean {
  const parent = node.parentElement;
  return !!node.nodeValue?.trim() && !!parent && !HIDDEN.has(parent.tagName) && !parent.closest(UNMARKED);
}

/** Whether *element* draws something with no text on the page, such as an image, that nothing hides. */
function drawn(element: Element): boolean {
  return BREAKS.has(element.localName) && !element.closest("[hidden]");
}

/** Whether *node* is, or holds, something a reader sees: page copy or a drawn element. */
function shows(node: Node): boolean {
  if (node.nodeType === Node.TEXT_NODE) return seen(node as Text);
  if (node.nodeType !== Node.ELEMENT_NODE) return false;
  if (drawn(node as Element)) return true;
  const walker = node.ownerDocument!.createTreeWalker(node, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
  for (let inner = walker.nextNode(); inner; inner = walker.nextNode()) {
    if (inner.nodeType === Node.TEXT_NODE ? seen(inner as Text) : drawn(inner as Element)) return true;
  }
  return false;
}

/** Group the text a reader sees as page copy by block element, in document order. */
function textBlocks(page: Document): Block[] {
  const walker = page.createTreeWalker(page.body, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
  const blocks: Block[] = [];
  // Inline markup inside a word ("hel<em>lo</em>", an empty or hidden span) keeps it one word; only
  // whitespace or an element that draws a boundary ends it.
  let open = false;
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (node.nodeType === Node.ELEMENT_NODE) { if (drawn(node as Element)) open = false; continue; }
    const text = node as Text;
    if (!seen(text)) { if (!text.nodeValue?.trim()) open = false; continue; }
    const element = text.parentElement!.closest(BLOCKS) ?? page.body;
    if (blocks.at(-1)?.element !== element) { blocks.push({ element, nodes: [], words: [], pieces: new Map() }); open = false; }
    const block = blocks.at(-1)!, pieces: Piece[] = [];
    let joins = open;
    for (const token of tokens(text.nodeValue!)) {
      if (!token.trim()) { pieces.push({ text: token, word: null, first: false }); joins = false; continue; }
      if (joins) block.words[block.words.length - 1] += token; else block.words.push(token);
      pieces.push({ text: token, word: block.words.length - 1, first: !joins });
      joins = false;
    }
    block.nodes.push(text);
    block.pieces.set(text, pieces);
    open = pieces.at(-1)?.word !== null;
  }
  return blocks;
}

/** Say a block by its words, so reflowed whitespace and inline markup are not changes. */
function said(block: Block): string {
  return block.words.join(" ");
}

/** Count the words two lists share in any order: an upper bound on what a diff keeps. */
function overlap(a: readonly string[], b: readonly string[]): number {
  const counts = new Map<string, number>();
  for (const word of a) counts.set(word, (counts.get(word) ?? 0) + 1);
  let shared = 0;
  for (const word of b) {
    const left = counts.get(word) ?? 0;
    if (left > 0) { shared += 1; counts.set(word, left - 1); }
  }
  return shared;
}

/** Mark *original*'s text changes on *revised*, or null when either has no page text. */
export function markRedline(original: string, revised: string): MarkedRedline | null {
  const parser = new DOMParser();
  const after = parser.parseFromString(revised, "text/html");
  const old = textBlocks(parser.parseFromString(original, "text/html")), next = textBlocks(after);
  if (!old.length || !next.length) return null;
  const counts = { added: 0, removed: 0 };
  // A page's own CSS can still restyle a mark (font-size, ::after), as it decides what every view of
  // the page shows, Full revised output included; marks it could not touch would mean dropping its
  // CSS, and the counts come from the diff, not the page.
  /** Make a mark element in the revised document holding *text*. */
  const mark = (tag: "ins" | "del", text: string, block = false) => {
    const element = after.createElement(tag);
    element.className = block ? `${MARK} ${MARK}-block` : MARK;
    element.setAttribute("style", `${LOOK[tag]};display:${block ? "block" : "inline"}!important`);
    element.textContent = text;
    return element;
  };
  /** Mark every text node of a block as added. */
  const added = (block: Block) => {
    counts.added += block.words.length;
    for (const node of block.nodes) node.replaceWith(mark("ins", node.nodeValue ?? ""));
  };

  /** Mark one changed block against the block it replaced, word by word. */
  function markPair(previous: Block, block: Block) {
    const a = previous.words, b = block.words;
    const longest = Math.max(a.length, b.length);
    const ops = overlap(a, b) * 2 < longest ? [] : diffSequence(a, b);
    if (ops.filter((op) => op.kind === "equal").length * 2 < longest) {
      // Mostly rewritten: old text struck whole, then the new text, so words never interleave.
      counts.removed += a.length;
      block.nodes[0].before(mark("del", a.join(" ")), after.createTextNode(" "));
      added(block);
      return;
    }
    // Each kept or added word's status, and the removed words that sit just before it.
    const status = new Array<"equal" | "insert">(b.length);
    const removedBefore: string[][] = Array.from({ length: b.length + 1 }, () => []);
    let at = 0;
    for (const op of ops) {
      if (op.kind === "delete") { removedBefore[at].push(a[op.a]); counts.removed += 1; continue; }
      status[op.b] = op.kind; at = op.b + 1;
      if (op.kind === "insert") counts.added += 1;
    }
    for (const node of block.nodes) {
      const parts: { kind: "equal" | "insert" | "delete"; text: string }[] = [];
      let space = "";
      /** Append *text* as *kind*, joining a run of one kind across the space between words. */
      const push = (kind: "equal" | "insert" | "delete", text: string) => {
        const last = parts.at(-1);
        if (last && last.kind === kind) { last.text += space + text; space = ""; return; }
        // The revised text has no space where a word was removed, so a struck word and kept text get one.
        if (!space && last && (last.kind === "delete" ? kind === "equal" : kind === "delete" && last.kind === "equal")) space = " ";
        if (space) { if (last?.kind === "equal") last.text += space; else parts.push({ kind: "equal", text: space }); space = ""; }
        parts.push({ kind, text });
      };
      for (const piece of block.pieces.get(node)!) {
        if (piece.word === null) { space += piece.text; continue; }
        if (piece.first && removedBefore[piece.word].length) push("delete", removedBefore[piece.word].join(" "));
        push(status[piece.word], piece.text);
      }
      if (node === block.nodes.at(-1) && removedBefore[b.length].length) push("delete", removedBefore[b.length].join(" "));
      if (space) {
        const last = parts.at(-1);
        if (last?.kind === "equal") last.text += space; else parts.push({ kind: "equal", text: space });
      }
      node.replaceWith(...parts.map((part) => part.kind === "equal" ? after.createTextNode(part.text)
        : mark(part.kind === "insert" ? "ins" : "del", part.text)));
    }
  }

  /** Place a removed block before the next unchanged block, or at the end of the page. */
  function placeRemoved(block: Block, anchor: Block | undefined) {
    counts.removed += block.words.length;
    const removed = mark("del", said(block), true);
    // With no kept text after it, a removed block goes at the page's end: last in reading order,
    // where it stood, though outside any container it had.
    if (!anchor) { after.body.append(removed); return; }
    let top: Node = anchor.nodes[0];
    while (top.parentNode && top.parentNode !== anchor.element) top = top.parentNode;
    let leading = true;
    for (let sibling = top.previousSibling; sibling && leading; sibling = sibling.previousSibling) leading = !shows(sibling);
    const tag = anchor.element.tagName;
    if (leading && ITEMS.has(tag) && block.element.tagName === tag) {
      const item = after.createElement(tag.toLowerCase());
      item.append(removed);
      anchor.element.before(item);
      return;
    }
    if (leading && anchor.element !== after.body && !CONTAINED.has(tag)) {
      anchor.element.before(removed);
      return;
    }
    // Text after other content in its container: stand before that text's own child of it.
    (top as ChildNode).before(removed);
  }

  let deleted: Block[] = [], inserted: Block[] = [];
  /** Mark one run of changed blocks: pairs word by word, then whole added or removed blocks. */
  const flush = (anchor: Block | undefined) => {
    // Pairs go by position in the run: always a true diff, though an uneven run (one block dropped,
    // the next edited) may strike more than the fewest words; matching by likeness costs pairs squared.
    const paired = Math.min(deleted.length, inserted.length);
    for (let index = 0; index < paired; index += 1) markPair(deleted[index], inserted[index]);
    for (const block of inserted.slice(paired)) added(block);
    for (const block of deleted.slice(paired)) placeRemoved(block, anchor);
    deleted = []; inserted = [];
  };
  for (const op of diffSequence(old.map(said), next.map(said))) {
    if (op.kind === "delete") deleted.push(old[op.a]);
    else if (op.kind === "insert") inserted.push(next[op.b]);
    else flush(next[op.b]);
  }
  flush(undefined);
  const style = after.createElement("style");
  style.textContent = STYLE;
  after.head.append(style);
  return { html: `<!doctype html>${after.documentElement.outerHTML}`, ...counts };
}
