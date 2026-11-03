import { expect, it } from "vitest";
import { markRedline } from "./document-redline";

const CSP = "default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src 'none'; "
  + "connect-src 'none'; media-src 'none'; object-src 'none'; frame-src 'none'; child-src 'none'; base-uri 'none'; "
  + "form-action 'none'; navigate-to 'none'";

/** A frozen review document as `human_review_renderer._document` writes it. */
function frozen(body: string): string {
  return `<!doctype html><html><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${CSP}">`
    + `<meta name="referrer" content="no-referrer"><title>Article</title></head><body>${body}</body></html>`;
}

/** Parse marked output back into a document, to read what a reviewer sees. */
function parsed(html: string): Document {
  return new DOMParser().parseFromString(html, "text/html");
}

it("marks an added and a removed word inside a kept paragraph, on the rendered page", () => {
  const result = markRedline(frozen("<h1>Title</h1><p>The quick cat sat on the mat.</p>"),
    frozen("<h1>Title</h1><p>The big cat sat on the mat.</p>"))!;
  const page = parsed(result.html);

  expect([...page.querySelectorAll("p ins.ge-redline")].map((node) => node.textContent)).toEqual(["big"]);
  expect([...page.querySelectorAll("p del.ge-redline")].map((node) => node.textContent)).toEqual(["quick"]);
  expect(page.querySelector("p")!.textContent).toBe("The quickbig cat sat on the mat.");
  expect({ added: result.added, removed: result.removed }).toEqual({ added: 1, removed: 1 });
  expect(page.querySelector("h1")!.innerHTML).toBe("Title");
});

it("keeps a space between a removed word and the kept word after it", () => {
  const result = markRedline(frozen("<p>The quick cat</p>"), frozen("<p>The cat</p>"))!;
  const page = parsed(result.html);

  expect(page.querySelector("p del.ge-redline")!.textContent).toBe("quick");
  expect(page.querySelector("p")!.textContent).toBe("The quick cat");
});

it("keeps a space between the last kept word and a removed word after it", () => {
  const page = parsed(markRedline(frozen("<p>The cat sat</p>"), frozen("<p>The cat</p>"))!.html);

  expect(page.querySelector("p del.ge-redline")!.textContent).toBe("sat");
  expect(page.querySelector("p")!.textContent).toBe("The cat sat");
});

it("keeps each button's label to its own button", () => {
  const page = parsed(markRedline(frozen("<div><button>Accept</button><button>Cancel</button></div>"),
    frozen("<div><button></button><button>Cancel</button></div>"))!.html);
  const removed = page.querySelector("del.ge-redline")!;

  expect(removed.textContent).toBe("Accept");
  expect([removed.parentElement!.tagName, removed.nextElementSibling!.textContent]).toEqual(["DIV", "Cancel"]);
  expect(page.querySelectorAll("button .ge-redline")).toHaveLength(0);
});

it("keeps marks visible when the page's own styles would hide ins or del", () => {
  const hiding = "<style>ins{display:none}del{opacity:0;visibility:hidden}.menu{visibility:hidden}"
    + "#article ins{display:none!important}#article del{opacity:0!important}</style>";
  const result = markRedline(frozen('<p>The quick cat sat</p><p>Gone now</p><p>End</p><div class="menu"><p>Menu old item</p></div>'
    + '<div id="article"><p>One two three four</p></div>'),
  frozen(`${hiding}<p>The cat sat down</p><p>End</p><div class="menu"><p>Menu new item</p></div>`
    + '<div id="article"><p>One three four five</p></div>'))!;
  const previous = document.replaceChild(document.importNode(parsed(result.html).documentElement, true), document.documentElement);
  try {
    /** The computed style of the first element matching *selector*. */
    const style = (selector: string) => getComputedStyle(document.querySelector(selector)!);
    expect([style("ins.ge-redline").display, style("del.ge-redline").opacity, style("del.ge-redline").visibility])
      .toEqual(["inline", "1", "visible"]);
    expect(style("del.ge-redline-block").display).toBe("block");
    expect([style("#article ins.ge-redline").display, style("#article del.ge-redline").opacity]).toEqual(["inline", "1"]);
    // A mark inside a part the page hides stays hidden with it, rather than floating alone.
    expect(style(".menu ins.ge-redline").visibility).toBe("hidden");
  } finally {
    document.replaceChild(previous, document.documentElement);
  }
});

it("keeps the document's own policy and adds only a style for the marks", () => {
  const result = markRedline(frozen("<p>One two</p>"), frozen("<p>One two three</p>"))!;
  const page = parsed(result.html);

  expect(page.querySelector('meta[http-equiv="Content-Security-Policy"]')!.getAttribute("content")).toBe(CSP);
  expect(page.querySelectorAll("script")).toHaveLength(0);
  expect(page.head.querySelector("style")!.textContent).toContain("ins.ge-redline");
});

it("shows a mostly rewritten paragraph as the old one struck, then the new one", () => {
  const result = markRedline(frozen("<p>A code review workflow built in four parts.</p>"),
    frozen("<p>How I built a multi-agent pipeline and measured it.</p>"))!;
  const marks = [...parsed(result.html).querySelectorAll("p > .ge-redline")].map((node) => [node.tagName, node.textContent]);

  expect(marks).toEqual([
    ["DEL", "A code review workflow built in four parts."],
    ["INS", "How I built a multi-agent pipeline and measured it."],
  ]);
});

it("marks a whole added paragraph and places a removed one where it stood", () => {
  const result = markRedline(frozen("<p>Intro</p><p>Old section</p><p>Outro</p>"),
    frozen("<p>Intro</p><p>Outro</p><p>New ending</p>"))!;
  const page = parsed(result.html);

  expect(page.querySelector("del.ge-redline-block")!.textContent).toBe("Old section");
  expect(page.querySelector("del.ge-redline-block")!.nextSibling!.textContent).toBe("Outro");
  expect(page.querySelector("ins.ge-redline")!.textContent).toBe("New ending");
  expect({ added: result.added, removed: result.removed }).toEqual({ added: 2, removed: 2 });
});

it("marks nothing when only whitespace moved, and ignores text a reader never sees", () => {
  const result = markRedline(frozen("<style>p{color:red}</style><p>Same  words\nhere</p><svg><text>Chart</text></svg>"),
    frozen("<style>p{color:blue}</style><p>Same words here</p><svg><text>Graph</text></svg>"))!;

  expect(parsed(result.html).querySelectorAll(".ge-redline")).toHaveLength(0);
  expect({ added: result.added, removed: result.removed }).toEqual({ added: 0, removed: 0 });
});

it("marks nothing for a change inside an element the page hides", () => {
  const result = markRedline(frozen("<div hidden><p>Old menu</p></div><p>Body</p>"),
    frozen("<div hidden><p>New menu</p></div><p>Body</p>"))!;

  expect(parsed(result.html).querySelectorAll(".ge-redline")).toHaveLength(0);
  expect({ added: result.added, removed: result.removed }).toEqual({ added: 0, removed: 0 });
});

it("marks nothing when the revision only wraps unchanged words in inline markup", () => {
  const result = markRedline(frozen("<p>See the docs now</p>"), frozen('<p>See the <a href="x">docs</a> now</p>'))!;

  expect(parsed(result.html).querySelectorAll(".ge-redline")).toHaveLength(0);
  expect({ added: result.added, removed: result.removed }).toEqual({ added: 0, removed: 0 });
});

it("marks nothing when the revision only wraps part of a word in inline markup", () => {
  const result = markRedline(frozen("<p>The cat said hello there</p>"), frozen("<p><span>T</span>he cat said hel<em>lo</em> there</p>"))!;

  expect(parsed(result.html).querySelectorAll(".ge-redline")).toHaveLength(0);
  expect({ added: result.added, removed: result.removed }).toEqual({ added: 0, removed: 0 });
});

it("marks nothing when an empty or hidden inline element lands inside a word", () => {
  const result = markRedline(frozen("<p>Say hello there again</p>"),
    frozen("<p>Say hel<span></span>lo t<span hidden>x</span>here ag<span hidden><img alt=\"\"></span>ain</p>"))!;

  expect(parsed(result.html).querySelectorAll(".ge-redline")).toHaveLength(0);
  expect({ added: result.added, removed: result.removed }).toEqual({ added: 0, removed: 0 });
});

it("shows a removed list item as its own struck item, apart from the kept one", () => {
  const page = parsed(markRedline(frozen("<ul><li>Old point</li><li>Keep</li></ul>"), frozen("<ul><li>Keep</li></ul>"))!.html);
  const items = [...page.querySelectorAll("ul > li")];

  expect(items.map((item) => [item.querySelector("del.ge-redline-block")?.textContent ?? null, item.textContent]))
    .toEqual([["Old point", "Old point"], [null, "Keep"]]);
});

it("keeps words on either side of a line break apart, and marks a changed word split by markup whole", () => {
  const result = markRedline(frozen("<p>hello<br>world wide</p>"), frozen("<p>hello<br>world w<b>id</b>er</p>"))!;
  const page = parsed(result.html);

  expect({ added: result.added, removed: result.removed }).toEqual({ added: 1, removed: 1 });
  expect([...page.querySelectorAll("del.ge-redline")].map((mark) => mark.textContent)).toEqual(["wide"]);
  expect([...page.querySelectorAll("ins.ge-redline")].map((mark) => mark.textContent)).toEqual(["w", "id", "er"]);
  expect(page.querySelector("p b ins.ge-redline")!.textContent).toBe("id");
});

it("marks only the added word when it arrives in its own inline element", () => {
  const result = markRedline(frozen("<p>Hello world today</p>"), frozen("<p>Hello <b>big</b> world today</p>"))!;
  const page = parsed(result.html);

  expect([...page.querySelectorAll(".ge-redline")].map((node) => [node.tagName, node.textContent])).toEqual([["INS", "big"]]);
  expect(page.querySelector("p b")!.textContent).toBe("big");
  expect({ added: result.added, removed: result.removed }).toEqual({ added: 1, removed: 0 });
});

it("places a removed heading on its own line before the next block, not inside it", () => {
  const result = markRedline(frozen("<h2>Title</h2><p>Body text</p>"), frozen("<p>Body text</p>"))!;
  const removed = parsed(result.html).querySelector("del.ge-redline-block")!;

  expect(removed.textContent).toBe("Title");
  expect(removed.parentElement!.tagName).toBe("BODY");
  expect(removed.nextElementSibling!.tagName).toBe("P");
});

it("places a removed block where it stood when the next text sits directly in a container", () => {
  const result = markRedline(frozen("<div>Lead<p>Keep</p><p>Old</p>Tail</div>"), frozen("<div>Lead<p>Keep</p>Tail</div>"))!;
  const removed = parsed(result.html).querySelector("del.ge-redline-block")!;

  expect(removed.textContent).toBe("Old");
  expect(removed.parentElement!.tagName).toBe("DIV");
  expect(removed.previousElementSibling!.textContent).toBe("Keep");
  expect(removed.nextSibling!.textContent).toBe("Tail");
});

it("places a removed block after earlier blocks when the next text is a container's first loose text", () => {
  const result = markRedline(frozen("<div><p>Intro</p><p>Old</p>Tail</div>"), frozen("<div><p>Intro</p>Tail</div>"))!;
  const removed = parsed(result.html).querySelector("del.ge-redline-block")!;

  expect(removed.textContent).toBe("Old");
  expect(removed.previousElementSibling!.textContent).toBe("Intro");
  expect(removed.nextSibling!.textContent).toBe("Tail");
});

it("places a removed block after an image that comes before it, not ahead of the image", () => {
  const result = markRedline(frozen('<section><img alt=""><p>Old</p><span>Tail</span></section>'),
    frozen('<section><img alt=""><span>Tail</span></section>'))!;
  const removed = parsed(result.html).querySelector("del.ge-redline-block")!;

  expect(removed.textContent).toBe("Old");
  expect([removed.previousElementSibling!.tagName, removed.nextElementSibling!.textContent]).toEqual(["IMG", "Tail"]);
});

it("places a removed heading before the next block when only hidden text precedes that block's text", () => {
  const result = markRedline(frozen("<h2>Title</h2><p><span hidden>Skip</span>Body text</p>"),
    frozen("<p><span hidden>Skip</span>Body text</p>"))!;
  const removed = parsed(result.html).querySelector("del.ge-redline-block")!;

  expect(removed.textContent).toBe("Title");
  expect(removed.parentElement!.tagName).toBe("BODY");
});

it("returns null when a document has no page text to mark", () => {
  expect(markRedline(frozen('<img alt="" src="data:image/png;base64,AA==">'), frozen("<p>Text</p>"))).toBeNull();
});
