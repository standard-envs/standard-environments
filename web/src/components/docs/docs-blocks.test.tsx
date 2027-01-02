import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DocsBlocks } from "./docs-blocks";
import { selectedDocsAnchor } from "./docs-reader";
import { docsBlockSchema, type DocsBlock } from "@/data/docs-client";
import editorBlocks from "./docs-editor-blocknote.fixture.json";

vi.mock("./docs-diagram", /** Replace diagram rendering for block tests. */ () => ({ DocsDiagram: /** Show the diagram source. */ ({ code }: { code: string }) => <figure aria-label="Rendered diagram">{code}</figure> }));

describe("documentation blocks", /** Cover the read-only block renderer. */ () => {
  it("retains stable nested block anchors", /** Check anchors survive nested rendering. */ () => {
    const { container } = render(<DocsBlocks blocks={[{ id: "section", type: "heading", content: [{ type: "text", text: "Start here" }], children: [{ id: "child", type: "paragraph", content: [{ type: "text", text: "Details" }] }] }]} />);
    expect(container.querySelector("#section")).toHaveTextContent("Start here");
    expect(container.querySelector("#child")).toHaveAttribute("data-doc-block-id", "child");
  });
  it("allows only safe links and authenticated documentation image URLs", /** Check link schemes and image route restrictions. */ () => {
    const { container } = render(<DocsBlocks blocks={[{ id: "p", type: "paragraph", content: [{ type: "link", href: "javascript:alert(1)", content: [{ type: "text", text: "Unsafe" }] }] }, { id: "image", type: "image", props: { url: `/api/ge/docs/images/${"a".repeat(64)}`, name: "Example" } }, { id: "external", type: "image", props: { url: "https://external.test/track.png" } }]} />);
    expect(screen.getByText("Unsafe")).not.toHaveAttribute("href");
    expect(new URL(screen.getByAltText("Example").getAttribute("src")!, window.location.href).href).toBe(new URL(`/api/ge/docs/images/${"a".repeat(64)}`, window.location.href).href);
    expect(container.querySelectorAll("img")).toHaveLength(1);
  });
  it("plays videos only from the authenticated video route", /** Check the video block's source and caption. */ () => {
    const sha = "e".repeat(64);
    const { container } = render(<DocsBlocks blocks={[
      { id: "clip", type: "video", props: { url: `/api/ge/docs/videos/${sha}`, caption: "How a campaign starts" }, children: [] },
      { id: "foreign", type: "video", props: { url: `/api/ge/docs/images/${sha}` }, children: [] },
    ]} />);
    const video = container.querySelector("#clip video");
    expect(video).toHaveAttribute("src", `/api/ge/docs/videos/${sha}`);
    expect(video).toHaveAttribute("controls");
    expect(container.querySelector("#clip figcaption")).toHaveTextContent("How a campaign starts");
    expect(container.querySelector("#foreign video")).toBeNull();
    expect(container.querySelector("#foreign")).toHaveTextContent("Video unavailable");
  });

  it("shows an image or video that cannot be shown in the error status color", /** UI rule 1: a failure notice must not blend into body text. */ () => {
    render(<DocsBlocks blocks={[
      { id: "bad-image", type: "image", props: { url: "https://example.com/a.png" }, children: [] },
      { id: "bad-video", type: "video", props: { url: "https://example.com/a.mp4" }, children: [] },
    ]} />);
    expect(screen.getByText("Image unavailable")).toHaveClass("text-err");
    expect(screen.getByText("Video unavailable")).toHaveClass("text-err");
  });

  it("keeps a video's saved width and hidden preview, as images do", /** Check previewWidth and showPreview on video blocks. */ () => {
    const sha = "f".repeat(64);
    const { container } = render(<DocsBlocks blocks={[
      { id: "sized", type: "video", props: { url: `/api/ge/docs/videos/${sha}`, previewWidth: 640, textAlignment: "center" }, children: [] },
      { id: "hidden", type: "video", props: { url: `/api/ge/docs/videos/${sha}`, name: "how-it-starts.mp4", showPreview: false }, children: [] },
    ]} />);
    const sized = container.querySelector<HTMLVideoElement>("#sized video");
    expect(sized?.style.width).toBe("640px");
    expect(sized).toHaveClass("mx-auto");
    expect(container.querySelector("#hidden video")).toBeNull();
    fireEvent.click(within(container.querySelector<HTMLElement>("#hidden")!).getByRole("button", { name: "how-it-starts.mp4" }));
    expect(container.querySelector("#hidden video")).toHaveAttribute("src", `/api/ge/docs/videos/${sha}`);
  });


  it("follows a video's saved preview setting when it changes under the same URL", /** Check that a later showPreview change is rendered, as image blocks render it. */ () => {
    const url = `/api/ge/docs/videos/${"e".repeat(64)}`;
    /** One video block with the given preview setting. */
    const blocks = (showPreview: boolean) => [{ id: "clip", type: "video", props: { url, name: "clip.mp4", showPreview }, children: [] }];
    const { container, rerender } = render(<DocsBlocks blocks={blocks(false)} />);
    expect(container.querySelector("#clip video")).toBeNull();
    rerender(<DocsBlocks blocks={blocks(true)} />);
    expect(container.querySelector("#clip video")).toHaveAttribute("src", url);
    rerender(<DocsBlocks blocks={blocks(false)} />);
    expect(container.querySelector("#clip video")).toBeNull();
  });

  it("renders Mermaid source as a diagram", /** Check diagram blocks retain their source. */ () => {
    const { container } = render(<DocsBlocks blocks={[{ id: "diagram", type: "codeBlock", props: { language: "mermaid" }, content: [{ type: "text", text: "flowchart LR\nA[Choose task] --> B[Run agent]" }] }]} />);
    expect(screen.getByRole("figure", { name: "Rendered diagram" })).toHaveTextContent("Choose task");
    expect(container.querySelector('[data-doc-block-id="diagram"] [data-doc-block-content]')).toBeNull();
  });
  it("preserves editor table headers, column widths, and formatted cells", /** Check table geometry and formatted inline content. */ () => {
    const table = editorBlocks.find(/** Select the serialized table fixture. */ (block) => block.type === "table")!;
    if (!table.content || !("rows" in table.content)) throw new Error("Expected the serialized table fixture");
    const cell = table.content.rows[0].cells[0];
    const block = docsBlockSchema.parse({ ...table, content: {
      ...table.content, headerRows: 1, headerCols: 1, columnWidths: [180, 240],
      rows: [
        { cells: [{ ...cell, content: [{ type: "text", text: "Plan", styles: {} }] }, { ...cell, content: [{ type: "text", text: "Capacity", styles: {} }] }] },
        { cells: [{ ...cell, content: [{ type: "text", text: "Pro", styles: {} }] }, { ...cell, props: { ...cell.props, textColor: "blue", backgroundColor: "yellow", textAlignment: "right" }, content: [{ type: "link", href: "/benchmarks", content: [{ type: "text", text: "Ten runs", styles: { bold: true, italic: true } }] }] }] },
      ],
    } });
    render(<DocsBlocks blocks={[block]} />);
    expect(screen.getByRole("columnheader", { name: "Plan" })).toHaveAttribute("scope", "col");
    expect(screen.getByRole("columnheader", { name: "Capacity" })).toHaveAttribute("scope", "col");
    expect(screen.getByRole("rowheader", { name: "Pro" })).toHaveAttribute("scope", "row");
    const formatted = screen.getByRole("cell", { name: "Ten runs" });
    expect(formatted).toHaveStyle({ color: "#2874ad", backgroundColor: "#85640024", textAlign: "right" });
    expect(within(formatted).getByRole("link", { name: "Ten runs" })).toHaveAttribute("href", "/benchmarks");
    expect(formatted.querySelector("em strong")).toHaveTextContent("Ten runs");
    const columns = screen.getByRole("table").querySelectorAll("col");
    expect(columns).toHaveLength(2);
    expect(columns[0]).toHaveStyle({ width: "180px" });
    expect(columns[1]).toHaveStyle({ width: "240px" });
  });
  it("preserves merged and legacy inline-array table cells", /** Check merged cells and legacy inline arrays. */ () => {
    render(<DocsBlocks blocks={[{ id: "merged", type: "table", content: { type: "tableContent", headerRows: 1, rows: [
      { cells: [{ type: "tableCell", props: { colspan: 2, rowspan: 1 }, content: [{ type: "text", text: "Shared heading" }] }] },
      { cells: [{ type: "tableCell", props: { colspan: 1, rowspan: 2 }, content: [{ type: "text", text: "Spanning cell" }] }, [{ type: "text", text: "Legacy cell", styles: { underline: true } }]] },
      { cells: [[{ type: "text", text: "Last cell" }]] },
    ] } }]} />);
    expect(screen.getByRole("columnheader", { name: "Shared heading" })).toHaveAttribute("colspan", "2");
    expect(screen.getByRole("cell", { name: "Spanning cell" })).toHaveAttribute("rowspan", "2");
    expect(screen.getByRole("cell", { name: "Legacy cell" }).querySelector("u")).toHaveTextContent("Legacy cell");
  });
  it("assigns row headers by displayed column across row and column spans", /** Check header roles after row and column spans. */ () => {
    render(<DocsBlocks blocks={[docsBlockSchema.parse({ id: "merged-headers", type: "table", content: { type: "tableContent", headerCols: 2, rows: [
      { cells: [{ type: "tableCell", props: { colspan: 2, rowspan: 2 }, content: [{ type: "text", text: "Both header columns" }] }, [{ type: "text", text: "First data" }]] },
      { cells: [[{ type: "text", text: "Data below merged header" }]] },
      { cells: [[{ type: "text", text: "New first header" }], [{ type: "text", text: "New second header" }], [{ type: "text", text: "Last data" }]] },
    ] } })]} />);
    expect(screen.getByRole("rowheader", { name: "Both header columns" })).toHaveAttribute("scope", "row");
    expect(screen.getByRole("cell", { name: "First data" })).not.toHaveAttribute("scope");
    expect(screen.getByRole("cell", { name: "Data below merged header" })).not.toHaveAttribute("scope");
    expect(screen.getByRole("rowheader", { name: "New first header" })).toHaveAttribute("scope", "row");
    expect(screen.getByRole("rowheader", { name: "New second header" })).toHaveAttribute("scope", "row");
    expect(screen.getAllByRole("rowheader")).toHaveLength(3);
  });
  it("applies only bounded table widths and supported cell styles in draft previews", /** Check invalid preview styles and widths are ignored. */ () => {
    render(<DocsBlocks blocks={[{ id: "preview", type: "table", content: { type: "tableContent", columnWidths: [null, 0, -1, 4097, Infinity, 4096], rows: [{ cells: [
      { type: "tableCell", props: { textColor: "url(https://external.test)", backgroundColor: "#ffffff", textAlignment: "invalid" }, content: [{ type: "text", text: "Unstyled" }] },
    ] }] } }]} />);
    const columns = screen.getByRole("table").querySelectorAll("col");
    expect(columns).toHaveLength(6);
    expect(Array.from(columns).map(/** Read each rendered width. */ (column) => column.style.width)).toEqual(["", "", "", "", "", "4096px"]);
    expect(screen.getByRole("cell", { name: "Unstyled" })).not.toHaveAttribute("style");
  });
  it("bounds malformed local preview spans", /** Check malformed spans cannot distort later cells. */ () => {
    render(<DocsBlocks blocks={[{ id: "bad", type: "table", content: { type: "tableContent", headerCols: 1, rows: [
      { cells: [{ type: "tableCell", props: { colspan: 101, rowspan: -1 }, content: [{ type: "text", text: "Header" }] }, [{ type: "text", text: "Data" }]] },
      { cells: [[{ type: "text", text: "Next header" }], [{ type: "text", text: "Next data" }]] },
    ] } }]} />);
    expect(screen.getByRole("rowheader", { name: "Header" })).toHaveAttribute("colspan", "1");
    expect(screen.getByRole("rowheader", { name: "Next header" })).toHaveAttribute("scope", "row");
    expect(screen.getByRole("cell", { name: "Next data" })).toBeInTheDocument();
  });
  it("exposes checked and unchecked checklist states to assistive technology", /** Check checklist state is accessible. */ () => {
    render(<DocsBlocks blocks={[
      { id: "done", type: "checkListItem", props: { checked: true }, content: [{ type: "text", text: "Finished task" }] },
      { id: "todo", type: "checkListItem", props: { checked: false }, content: [{ type: "text", text: "Remaining task" }] },
    ]} />);
    expect(screen.getByRole("checkbox", { name: "Finished task" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Remaining task" })).not.toBeChecked();
  });
  it("renders rejected links as unstyled text while keeping allowed links clickable", /** Check invalid local-preview links do not look interactive. */ () => {
    const { container } = render(<DocsBlocks blocks={[{ id: "links", type: "paragraph", content: [
      { type: "link", href: "javascript:alert(1)", content: [{ type: "text", text: "Unsafe", styles: { bold: true } }] },
      { type: "link", href: "", content: [{ type: "text", text: "Blank" }] },
      { type: "link", href: "/tasks", content: [{ type: "text", text: "Tasks" }] },
    ] }]} />);
    expect(screen.getByText("Unsafe").closest("a")).toBeNull();
    expect(screen.getByText("Blank").closest("a")).toBeNull();
    expect(screen.getByText("Unsafe").tagName).toBe("STRONG");
    expect(screen.getByRole("link", { name: "Tasks" })).toHaveAttribute("href", "/tasks");
    expect(container.querySelectorAll("a")).toHaveLength(1);
  });
  it("keeps numbered previews finite and retains explicit valid starts", /** Check malformed provisional starts do not poison the rest of a list. */ () => {
    const { container } = render(<DocsBlocks blocks={[
      { id: "first", type: "numberedListItem", props: { start: 5 }, content: [{ type: "text", text: "First" }], children: [{ id: "child", type: "numberedListItem", content: [{ type: "text", text: "Child" }] }] },
      { id: "invalid", type: "numberedListItem", props: { start: NaN }, content: [{ type: "text", text: "Invalid" }] },
      { id: "next", type: "numberedListItem", props: { start: "broken" }, content: [{ type: "text", text: "Next" }] },
      { id: "restart", type: "numberedListItem", props: { start: 3 }, content: [{ type: "text", text: "Restart" }] },
    ]} />);
    expect(container.querySelector("#first > div > div > span")).toHaveTextContent("5.");
    expect(container.querySelector("#child > div > div > span")).toHaveTextContent("1.");
    expect(container.querySelector("#invalid > div > div > span")).toHaveTextContent("6.");
    expect(container.querySelector("#next > div > div > span")).toHaveTextContent("7.");
    expect(container.querySelector("#restart > div > div > span")).toHaveTextContent("3.");
  });
  it("rejects backslashes and control characters in preview links", /** Keep malformed links out of rendered anchors. */ () => {
    const invalid = ["/\\evil.example", "/safe\\path", "/tasks\nother", "https://example.test/\tother", "mailto:user@example.test\r", "#section\u0000"];
    const { container } = render(<DocsBlocks blocks={[{ id: "links", type: "paragraph", content: invalid.map(/** Make one untrusted link per value. */ (href, index) => ({ type: "link", href, content: [{ type: "text", text: `invalid-${index}` }] })) }]} />);
    expect(container.querySelectorAll("a")).toHaveLength(0);
    for (let index = 0; index < invalid.length; index++) expect(container).toHaveTextContent(`invalid-${index}`);
  });
  it("keeps ordinary app, web, mail and fragment links", /** Preserve valid link destinations. */ () => {
    const valid = ["/tasks?view=mine", "https://example.test/path", "http://example.test/path", "mailto:reader@example.test", "#section"];
    render(<DocsBlocks blocks={[{ id: "links", type: "paragraph", content: valid.map(/** Make one safe link per destination. */ (href, index) => ({ type: "link", href, content: [{ type: "text", text: `valid-${index}` }] })) }]} />);
    valid.forEach(/** Compare each rendered link to its destination. */ (href, index) => expect(screen.getByRole("link", { name: `valid-${index}` })).toHaveAttribute("href", href));
  });
  it("preserves line breaks in headings, lists, quotes and tables", /** Check common text blocks inherit preserved whitespace. */ () => {
    const text = [{ type: "text", text: "First line\nSecond line" }];
    const { container } = render(<DocsBlocks blocks={[
      { id: "heading", type: "heading", content: text }, { id: "list", type: "bulletListItem", content: text },
      { id: "quote", type: "quote", content: text }, { id: "table", type: "table", content: { type: "tableContent", rows: [{ cells: [text] }] } },
    ]} />);
    expect(container.querySelector(".docs-blocks")).toHaveClass("whitespace-pre-wrap");
    for (const id of ["heading", "list", "quote", "table"]) expect(container.querySelector(`#${id}`)?.textContent).toContain("First line\nSecond line");
  });
  it("exposes consecutive numbered and bullet blocks as accessible lists", /** Check list grouping and ordered values remain meaningful. */ () => {
    const { container } = render(<DocsBlocks blocks={[
      { id: "one", type: "numberedListItem", props: { start: 5 }, content: [{ type: "text", text: "First" }] },
      { id: "two", type: "numberedListItem", content: [{ type: "text", text: "Second" }] },
      { id: "stop", type: "paragraph", content: [{ type: "text", text: "Break" }] },
      { id: "bullet", type: "bulletListItem", content: [{ type: "text", text: "Bullet" }] },
    ]} />);
    const lists = screen.getAllByRole("list");
    expect(lists).toHaveLength(2);
    expect(lists[0].tagName).toBe("OL"); expect(lists[1].tagName).toBe("UL");
    expect(within(lists[0]).getAllByRole("listitem")).toHaveLength(2);
    expect(container.querySelector("#one")?.closest("li")).toHaveAttribute("value", "5");
    expect(container.querySelector("#two")?.closest("li")).toHaveAttribute("value", "6");
    expect(within(lists[0]).getByText("5.")).not.toHaveAttribute("aria-hidden", "true");
  });
  it("offers an explicit reveal instead of downloading a disabled preview", /** Check image link-only mode retains its caption. */ () => {
    const hash = "a".repeat(64);
    render(<DocsBlocks blocks={[{ id: "image", type: "image", props: { url: `/api/ge/docs/images/${hash}`, name: "Diagram image", caption: "A diagram", showPreview: false } }]} />);
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Diagram image" })).toBeVisible();
    expect(screen.getByText("A diagram")).toBeVisible();
  });
  it("retains the longer rowspan after an overlapping local-preview span", /** Check an invalid overlap cannot free a still-occupied header column early. */ () => {
    render(<DocsBlocks blocks={[{ id: "table", type: "table", content: { type: "tableContent", headerCols: 2, rows: [
      { cells: [[{ type: "text", text: "First" }], { type: "tableCell", props: { rowspan: 3 }, content: [{ type: "text", text: "Long span" }] }] },
      { cells: [{ type: "tableCell", props: { colspan: 2 }, content: [{ type: "text", text: "Overlap" }] }] },
      { cells: [[{ type: "text", text: "Next header" }], [{ type: "text", text: "Next data" }]] },
    ] } }]} />);
    expect(screen.getByRole("rowheader", { name: "Next header" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "Next data" })).toBeInTheDocument();
  });

  it("maps headings without skipping h2 regardless of minimum authored level", /** Keep h2-h4 hierarchy continuous for both level-2 and level-1 seeded guides. */ () => {
    const view = render(<DocsBlocks blocks={[
      { id: "s2", type: "heading", props: { level: 2 }, content: [{ type: "text", text: "Section" }], children: [
        { id: "s3", type: "heading", props: { level: 3 }, content: [{ type: "text", text: "Nested" }] },
      ] },
      { id: "s3b", type: "heading", props: { level: 3 }, content: [{ type: "text", text: "Sibling sub" }] },
    ]} />);
    expect(view.container.querySelector("#s2 h2")).toHaveTextContent("Section");
    expect(view.container.querySelector("#s3 h3")).toHaveTextContent("Nested");
    expect(view.container.querySelector("#s3b h3")).toHaveTextContent("Sibling sub");
    view.unmount();

    const full = render(<DocsBlocks blocks={[
      { id: "a1", type: "heading", props: { level: 1 }, content: [{ type: "text", text: "Top" }] },
      { id: "a2", type: "heading", props: { level: 2 }, content: [{ type: "text", text: "Mid" }] },
      { id: "a3", type: "heading", props: { level: 3 }, content: [{ type: "text", text: "Low" }] },
    ]} />);
    expect(full.container.querySelector("#a1 h2")).toHaveTextContent("Top");
    expect(full.container.querySelector("#a2 h3")).toHaveTextContent("Mid");
    expect(full.container.querySelector("#a3 h4")).toHaveTextContent("Low");
    full.unmount();

    const gapped = render(<DocsBlocks blocks={[
      { id: "g1", type: "heading", props: { level: 1 }, content: [{ type: "text", text: "Overview" }] },
      { id: "g3", type: "heading", props: { level: 3 }, content: [{ type: "text", text: "Details" }] },
    ]} />);
    expect(gapped.container.querySelector("#g1 h2")).toHaveTextContent("Overview");
    expect(gapped.container.querySelector("#g3 h3")).toHaveTextContent("Details");
  });

  it("renders every inline text color at WCAG AA contrast or better on white", /** Ensure all nine Docs inline text colors pass 4.5:1 on #ffffff. */ () => {
    /** Compute WCAG relative luminance for a CSS hex or rgb() color string. */
    function luminance(cssColor: string): number {
      const hex = cssColor.match(/^#([0-9a-f]{6})$/i);
      const rgb = hex
        ? [0, 2, 4].map(/** Parse one hex channel. */ (index) => parseInt(hex[1]!.slice(index, index + 2), 16) / 255)
        : (cssColor.match(/\d+/g) ?? []).slice(0, 3).map(/** Normalize one RGB channel. */ (value) => Number(value) / 255);
      const [r, g, b] = rgb.map(/** Linearize an sRGB channel. */ (channel) => (channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4));
      return 0.2126 * r! + 0.7152 * g! + 0.0722 * b!;
    }
    const names = ["gray", "brown", "red", "orange", "yellow", "green", "blue", "purple", "pink"];
    render(<DocsBlocks blocks={[{
      id: "colors",
      type: "paragraph",
      content: names.map(/** Render one inline span per supported text color. */ (name) => ({ type: "text", text: `color-${name}`, styles: { textColor: name } })),
    }]} />);
    for (const name of names) {
      const span = screen.getByText(`color-${name}`);
      const lum = luminance(getComputedStyle(span).color);
      const contrast = (1.0 + 0.05) / (lum + 0.05);
      expect(contrast, `${name} (${getComputedStyle(span).color})`).toBeGreaterThanOrEqual(4.5);
    }
  });
});


it("lets readers collapse a toggleable heading and its children", /** Preserve authored disclosure behavior in a read-only guide. */ () => {
  render(<DocsBlocks blocks={[{ id: "toggle", type: "heading", props: { isToggleable: true, level: 1 }, content: [{ type: "text", text: "More detail" }], children: [{ id: "child", type: "paragraph", content: [{ type: "text", text: "Nested detail" }] }] }]} />);
  const disclosure = screen.getByText("More detail").closest("summary");
  expect(disclosure).not.toBeNull();
  expect(screen.getByText("Nested detail")).toBeVisible();
  fireEvent.click(disclosure!);
  expect(screen.getByText("Nested detail")).not.toBeVisible();
});

it("renders an ordinary code block as text rather than a diagram", /** Keep normal code snippets readable. */ () => {
  const view = render(<DocsBlocks blocks={[{ id: "code", type: "codeBlock", props: { language: "python" }, content: [{ type: "text", text: "print('hello')" }] }]} />);
  expect(view.container.querySelector("pre code")).toHaveTextContent("print('hello')");
  expect(screen.queryByRole("figure", { name: "Rendered diagram" })).not.toBeInTheDocument();
});

it("keeps a parent's block styles off independently styled children", /** Avoid inheriting parent color and alignment into nested blocks. */ () => {
  const view = render(<DocsBlocks blocks={[{ id: "parent", type: "paragraph", props: { textColor: "red", backgroundColor: "yellow", textAlignment: "right" }, content: [{ type: "text", text: "Parent" }], children: [{ id: "child", type: "paragraph", props: { textColor: "default", backgroundColor: "default", textAlignment: "left" }, content: [{ type: "text", text: "Child" }] }] }]} />);
  const parent = view.container.querySelector<HTMLElement>('[data-doc-block-id="parent"]')!;
  const content = parent.querySelector<HTMLElement>(':scope > [data-doc-block-content="parent"]')!;
  expect(parent.style.color).toBe("");
  expect(parent.style.textAlign).toBe("");
  expect(parent.style.backgroundColor).toBe("");
  expect(content.style.color).toBeTruthy();
  expect(content.style.textAlign).toBe("right");
});


/** Build one stored code block in the shape BlockNote saves. */
function code(id: string, language: string, text: string): DocsBlock {
  return { id, type: "codeBlock", props: { language }, content: [{ type: "text", text }] };
}

describe("code blocks", /** Cover terminal, file and tabbed code rendering. */ () => {
  it("draws a shell block as a terminal and tells commands from output", /** Check each stored line keeps its role. */ () => {
    const view = render(<DocsBlocks blocks={[code("t", "bash", "# Sign in\n$ se doctor\nall checks passed")]} />);
    expect(screen.getByRole("figure", { name: "Terminal" })).toBeInTheDocument();
    expect(view.container.querySelector('[data-line="comment"]')).toHaveTextContent("# Sign in");
    expect(view.container.querySelector('[data-line="command"]')).toHaveTextContent("$ se doctor");
    expect(view.container.querySelector('[data-line="output"]')).toHaveTextContent("all checks passed");
  });
  it("copies only the commands, without prompts, and joins continued lines", /** Check what a reader pastes. */ async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    render(<DocsBlocks blocks={[code("t", "console", "# Comment\n$ se task validate \\\n  --skip-quality\nvalidated\n$ se push")]} />);
    fireEvent.click(screen.getByRole("button", { name: "Copy" }));
    await waitFor(/** Wait for the clipboard write. */ () => expect(writeText).toHaveBeenCalledWith("se task validate \\\n  --skip-quality\nse push"));
  });
  it("keeps focus on the tabs when arrow keys change samples", /** Let a keyboard reader keep moving between samples. */ () => {
    render(<DocsBlocks blocks={[code("one", "toml", "# file: macOS\na = 1"), code("two", "toml", "# file: Linux\nb = 2")]} />);
    const first = screen.getByRole("tab", { name: "macOS" });
    first.focus();
    fireEvent.keyDown(first, { key: "ArrowRight" });
    const second = screen.getByRole("tab", { name: "Linux" });
    expect(second).toHaveFocus();
    fireEvent.keyDown(second, { key: "ArrowRight" });
    expect(screen.getByRole("tab", { name: "macOS" })).toHaveFocus();
  });
  it("jumps to the first and last sample on Home and End", /** Finish the arrow-key pattern. */ () => {
    render(<DocsBlocks blocks={[code("one", "toml", "# file: macOS\na = 1"), code("two", "toml", "# file: Linux\nb = 2"), code("three", "toml", "# file: Windows\nc = 3")]} />);
    screen.getByRole("tab", { name: "macOS" }).focus();
    fireEvent.keyDown(screen.getByRole("tab", { name: "macOS" }), { key: "End" });
    expect(screen.getByRole("tab", { name: "Windows" })).toHaveFocus();
    fireEvent.keyDown(screen.getByRole("tab", { name: "Windows" }), { key: "Home" });
    expect(screen.getByRole("tab", { name: "macOS" })).toHaveFocus();
  });
  it.each([
    ["Home", /** Land on the open sample by key. */ (tab: HTMLElement) => fireEvent.keyDown(tab, { key: "Home" })],
    ["a click", /** Click the open sample. */ (tab: HTMLElement) => fireEvent.click(tab)],
  ])("still reveals, and takes no focus, after %s on the open sample", /** A reveal must land and stay put. */ (_how, choose) => {
    const blocks = [code("one", "toml", "# file: macOS\na = 1"), code("two", "toml", "# file: Linux\nb = 2")];
    const view = render(<DocsBlocks blocks={blocks} />);
    choose(screen.getByRole("tab", { name: "macOS" }));
    view.rerender(<DocsBlocks blocks={blocks} revealBlockId="two" />);
    expect(screen.getByRole("tab", { name: "Linux" })).toHaveAttribute("aria-selected", "true");
    expect(document.body).toHaveFocus();
  });
  it("leaves a modified Home, End or arrow key to the browser", /** Ctrl+End still scrolls the page. */ () => {
    render(<DocsBlocks blocks={[code("one", "toml", "# file: macOS\na = 1"), code("two", "toml", "# file: Linux\nb = 2")]} />);
    const first = screen.getByRole("tab", { name: "macOS" });
    first.focus();
    expect(fireEvent.keyDown(first, { key: "End", ctrlKey: true })).toBe(true);
    expect(fireEvent.keyDown(first, { key: "ArrowLeft", altKey: true })).toBe(true);
    expect(first).toHaveFocus();
  });
  it("treats a titled shell block as a file and copies it exactly", /** Keep a script's shebang and comments. */ async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    render(<DocsBlocks blocks={[code("t", "bash", "# file: test.sh\n#!/bin/bash\n# Grade it\nexec ge-rewardkit /tests")]} />);
    expect(screen.getByRole("figure", { name: "test.sh" })).toHaveAttribute("data-chrome", "file");
    fireEvent.click(screen.getByRole("button", { name: "Copy" }));
    await waitFor(/** Wait for the clipboard write. */ () => expect(writeText).toHaveBeenCalledWith("#!/bin/bash\n# Grade it\nexec ge-rewardkit /tests"));
  });
  it("treats a shell block with no prompts as all commands", /** Keep promptless snippets copyable whole. */ async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    const view = render(<DocsBlocks blocks={[code("t", "sh", "# Note\nse doctor")]} />);
    expect(view.container.querySelector('[data-line="command"]')).toHaveTextContent("se doctor");
    fireEvent.click(screen.getByRole("button", { name: "Copy" }));
    await waitFor(/** Wait for the clipboard write. */ () => expect(writeText).toHaveBeenCalledWith("se doctor"));
  });
  it("draws other languages as a colored file", /** Check the stored language reaches the highlighter. */ () => {
    const view = render(<DocsBlocks blocks={[code("f", "toml", "[task]\nname = \"demo\"")]} />);
    expect(screen.getByRole("figure", { name: "TOML" })).toBeInTheDocument();
    expect(view.container.querySelector("pre code [class^=hljs-]")).not.toBeNull();
  });
  it("titles a file from its first line and leaves that line in the stored text", /** Comment offsets count the title line. */ () => {
    const view = render(<DocsBlocks blocks={[code("f", "toml", "# file: task.toml\n[task]")]} />);
    expect(screen.getByRole("figure", { name: "task.toml" })).toBeInTheDocument();
    expect(view.container.querySelector('[data-doc-block-content="f"]')!.textContent).toBe("# file: task.toml\n[task]");
  });
  it("anchors a comment to the stored code text, not the window chrome", /** Selection offsets ignore the title bar and copy button. */ () => {
    const view = render(<DocsBlocks blocks={[code("t", "bash", "$ se doctor\nall good")]} />);
    const content = view.container.querySelector('[data-doc-block-content="t"]')!;
    expect(content.closest("figure")!.textContent).toContain("Terminal");
    expect(content.textContent).toBe("$ se doctor\nall good");
    const line = view.container.querySelector('[data-line="output"]')!.firstChild!;
    const range = document.createRange();
    range.setStart(line, 4);
    range.setEnd(line, 8);
    const anchor = selectedDocsAnchor(view.container, { isCollapsed: false, rangeCount: 1, getRangeAt: /** Return the range under test. */ () => range, toString: /** Return the selected words. */ () => "good" } as unknown as Selection);
    expect(anchor).toEqual({ block_id: "t", quote: "good", start: 16, end: 20 });
  });
  it("groups adjacent code blocks into tabs named by title or language", /** Check switching between neighbouring samples. */ () => {
    const view = render(<DocsBlocks blocks={[code("a", "bash", "# file: macOS\n$ brew install se"), code("b", "toml", "[task]"), { id: "p", type: "paragraph", content: [{ type: "text", text: "Next" }] }, code("c", "python", "print(1)")]} />);
    expect(screen.getByRole("tab", { name: "macOS" })).toHaveAttribute("aria-selected", "true");
    expect(view.container.querySelector('[data-doc-block-id="b"]')).not.toBeVisible();
    fireEvent.click(screen.getByRole("tab", { name: "TOML" }));
    expect(view.container.querySelector('[data-doc-block-id="b"]')).toBeVisible();
    expect(view.container.querySelector('[data-doc-block-id="a"]')).not.toBeVisible();
    expect(screen.getAllByRole("tab")).toHaveLength(2);
    expect(view.container.querySelector('[data-doc-block-id="c"]')).toBeVisible();
  });
  it("opens the tab that holds a revealed block", /** A deep link must not land on a hidden panel. */ () => {
    const blocks = [code("a", "bash", "$ one"), code("b", "toml", "[two]")];
    const view = render(<DocsBlocks blocks={blocks} />);
    view.rerender(<DocsBlocks blocks={blocks} revealBlockId="b" />);
    expect(view.container.querySelector('[data-doc-block-id="b"]')).toBeVisible();
    expect(screen.getByRole("tab", { name: "TOML" })).toHaveAttribute("aria-selected", "true");
  });
});

describe("callouts and steps", /** Cover components stored as ordinary blocks. */ () => {
  it("draws a colored quote as a callout and leaves a plain quote alone", /** Check the color to kind mapping. */ () => {
    const view = render(<DocsBlocks blocks={[{ id: "w", type: "quote", props: { backgroundColor: "yellow" }, content: [{ type: "text", text: "Mind this" }] }, { id: "q", type: "quote", content: [{ type: "text", text: "Cited" }] }]} />);
    const callout = screen.getByRole("note", { name: "Warning" });
    expect(callout).toHaveTextContent("Mind this");
    expect(view.container.querySelector('[data-doc-block-content="w"]')).toHaveTextContent("Mind this");
    expect((view.container.querySelector('[data-doc-block-id="w"] > div') as HTMLElement).style.backgroundColor).toBe("");
    expect(view.container.querySelector('[data-doc-block-id="q"] blockquote')).toHaveTextContent("Cited");
  });
  it("draws a numbered run with nested detail as steps", /** Numbered items with children become a rail. */ () => {
    const view = render(<DocsBlocks blocks={[{ id: "s1", type: "numberedListItem", content: [{ type: "text", text: "Add a key" }], children: [{ id: "d1", type: "paragraph", content: [{ type: "text", text: "Open Settings" }] }] }, { id: "s2", type: "numberedListItem", content: [{ type: "text", text: "Run it" }] }]} />);
    const list = view.container.querySelector("ol")!;
    expect(list).toHaveAttribute("data-steps", "true");
    expect(within(list).getByText("Open Settings")).toBeInTheDocument();
    expect(list.querySelectorAll('[data-step-number]')).toHaveLength(2);
  });
  it("leaves a flat numbered list as a list", /** Plain lists must not gain the rail. */ () => {
    const view = render(<DocsBlocks blocks={[{ id: "n1", type: "numberedListItem", content: [{ type: "text", text: "One" }] }, { id: "n2", type: "numberedListItem", content: [{ type: "text", text: "Two" }] }]} />);
    expect(view.container.querySelector("ol")).not.toHaveAttribute("data-steps");
  });
});

afterEach(/** Restore timer and random test doubles. */ () => { vi.useRealTimers(); vi.restoreAllMocks(); });

it("limits simultaneous documentation image loads and advances on completion", /** Prevent a guide's images from exceeding per-user admission. */ async () => {
  const blocks = ["a", "b", "c", "d"].map(/** Build a distinct authenticated image block. */ (id) => ({ id, type: "image", props: { url: `/api/ge/docs/images/${id.repeat(64)}`, name: `Image ${id}` } }));
  render(<DocsBlocks blocks={blocks} />);
  expect(screen.getAllByRole("img")).toHaveLength(2);
  fireEvent.load(screen.getByAltText("Image a"));
  await waitFor(/** Wait until the next queued image starts. */ () => expect(screen.getByAltText("Image c")).toBeInTheDocument());
  fireEvent.load(screen.getByAltText("Image b"));
  await waitFor(/** Wait until the last queued image starts. */ () => expect(screen.getByAltText("Image d")).toBeInTheDocument());
});

it("retries failed image loads a bounded number of times and offers manual retry", /** Recover transient admission failures without a repeating poll. */ () => {
  vi.useFakeTimers(); vi.spyOn(Math, "random").mockReturnValue(0);
  render(<DocsBlocks blocks={[{ id: "image", type: "image", props: { url: `/api/ge/docs/images/${"a".repeat(64)}`, name: "Example" } }]} />);
  for (const delay of [1000, 2000, 4000]) {
    fireEvent.error(screen.getByAltText("Example"));
    act(/** Advance the failure-only retry delay. */ () => vi.advanceTimersByTime(delay));
  }
  fireEvent.error(screen.getByAltText("Example"));
  expect(screen.getByRole("alert")).toHaveTextContent("Image unavailable");
  expect(screen.getByRole("alert")).toHaveClass("text-err");
  fireEvent.click(screen.getByRole("button", { name: "Retry Example" }));
  expect(new URL(screen.getByAltText("Example").getAttribute("src")!, window.location.href).searchParams.has("docsRetry")).toBe(true);
});


it("styles the media reveal and retry controls as buttons", /** Check button styling on every control a reader clicks on a media block. */ () => {
  /** Expect the shared button styling, never a text link's underline. */
  const looksLikeAButton = (element: HTMLElement) => { expect(element).toHaveClass("inline-flex", "rounded-full", "bg-default"); expect(element).not.toHaveClass("underline"); };
  const { container } = render(<DocsBlocks blocks={[
    { id: "image-hidden", type: "image", props: { url: `/api/ge/docs/images/${"d".repeat(64)}`, name: "hidden.png", showPreview: false } },
    { id: "video-hidden", type: "video", props: { url: `/api/ge/docs/videos/${"e".repeat(64)}`, name: "clip.mp4", showPreview: false }, children: [] },
  ]} />);
  looksLikeAButton(within(container.querySelector<HTMLElement>("#image-hidden")!).getByRole("button", { name: "hidden.png" }));
  looksLikeAButton(within(container.querySelector<HTMLElement>("#video-hidden")!).getByRole("button", { name: "clip.mp4" }));
  vi.useFakeTimers(); vi.spyOn(Math, "random").mockReturnValue(0);
  render(<DocsBlocks blocks={[{ id: "image", type: "image", props: { url: `/api/ge/docs/images/${"a".repeat(64)}`, name: "Example" } }]} />);
  for (const delay of [1000, 2000, 4000]) {
    fireEvent.error(screen.getByAltText("Example"));
    act(/** Advance the failure-only retry delay. */ () => vi.advanceTimersByTime(delay));
  }
  fireEvent.error(screen.getByAltText("Example"));
  looksLikeAButton(screen.getByRole("button", { name: "Retry Example" }));
});

it("cancels a scheduled image retry when its block unmounts", /** Avoid retrying an image after leaving the guide. */ () => {
  vi.useFakeTimers(); vi.spyOn(Math, "random").mockReturnValue(0);
  const view = render(<DocsBlocks blocks={[{ id: "image", type: "image", props: { url: `/api/ge/docs/images/${"a".repeat(64)}`, name: "Example" } }]} />);
  fireEvent.error(screen.getByAltText("Example"));
  expect(vi.getTimerCount()).toBe(1);
  view.unmount();
  expect(vi.getTimerCount()).toBe(0);
});


it("schedules only one retry for repeated errors from one attempt", /** Avoid duplicate backoff work from the same failed load. */ () => {
  vi.useFakeTimers(); vi.spyOn(Math, "random").mockReturnValue(0);
  render(<DocsBlocks blocks={[{ id: "image", type: "image", props: { url: `/api/ge/docs/images/${"a".repeat(64)}`, name: "Example" } }]} />);
  const image = screen.getByAltText("Example");
  act(/** Deliver repeated errors before React commits the update. */ () => { image.dispatchEvent(new Event("error")); image.dispatchEvent(new Event("error")); });
  expect(vi.getTimerCount()).toBe(1);
});

it("queues a link-only image behind active previews before revealing it", /** Keep explicit image reveals within the same admission limit. */ async () => {
  const blocks = ["a", "b", "c"].map(/** Build two previews and one initially hidden image. */ (id) => ({ id, type: "image", props: { url: `/api/ge/docs/images/${id.repeat(64)}`, name: `Image ${id}`, showPreview: id !== "c" } }));
  render(<DocsBlocks blocks={blocks} />);
  fireEvent.click(screen.getByRole("button", { name: "Image c" }));
  expect(screen.queryByAltText("Image c")).not.toBeInTheDocument();
  fireEvent.load(screen.getByAltText("Image a"));
  await waitFor(/** Reveal only after a slot is released. */ () => expect(screen.getByAltText("Image c")).toBeInTheDocument());
});

describe("renderAfterTable extension slot", /** Verify optional sibling rendering after top-level tables only. */ () => {
  const tableContent = { type: "tableContent" as const, headerRows: 1, rows: [{ cells: [[{ type: "text", text: "Size" }]] }] };

  it("renders a sibling after top-level tables only, keeping anchor, order, and discussion intact", /** Confirm nested and non-table blocks do not invoke the slot. */ () => {
    const renderAfterTable = vi.fn(/** Render a marker node for each top-level table. */ (blockId: string) => <div data-testid={`ext-${blockId}`}>{blockId}</div>);
    const onBlockClick = vi.fn();
    const { container } = render(
      <DocsBlocks
        blocks={[
          { id: "intro", type: "paragraph", content: [{ type: "text", text: "Intro" }] },
          { id: "top-table", type: "table", content: tableContent },
          { id: "after", type: "paragraph", content: [{ type: "text", text: "After" }] },
          { id: "parent", type: "paragraph", content: [{ type: "text", text: "Parent" }], children: [{ id: "nested-table", type: "table", content: tableContent }] },
        ]}
        onBlockClick={onBlockClick}
        renderAfterTable={renderAfterTable}
      />,
    );
    expect(renderAfterTable.mock.calls).toEqual([["top-table"]]);
    const tableBlock = container.querySelector<HTMLElement>('[data-doc-block-id="top-table"]')!;
    const ext = screen.getByTestId("ext-top-table");
    const afterBlock = container.querySelector<HTMLElement>('[data-doc-block-id="after"]')!;
    expect(tableBlock.nextElementSibling).toBe(ext);
    expect(ext.nextElementSibling).toBe(afterBlock);
    expect(within(tableBlock).getByRole("columnheader", { name: "Size" })).toBeInTheDocument();
    expect(screen.queryByTestId("ext-nested-table")).not.toBeInTheDocument();
    fireEvent.click(within(tableBlock).getByRole("button", { name: "Discuss this table block" }));
    expect(onBlockClick).toHaveBeenCalledWith("top-table");
  });

  it("adds no extra sibling when omitted or returning empty values", /** Keep ordinary table DOM unchanged without an extension. */ () => {
    const blocks: DocsBlock[] = [
      { id: "top-table", type: "table", content: tableContent },
      { id: "after", type: "paragraph", content: [{ type: "text", text: "After" }] },
    ];
    const base = render(<DocsBlocks blocks={blocks} />);
    const tableBlock = base.container.querySelector<HTMLElement>('[data-doc-block-id="top-table"]')!;
    const afterBlock = base.container.querySelector<HTMLElement>('[data-doc-block-id="after"]')!;
    expect(tableBlock.nextElementSibling).toBe(afterBlock);
    base.unmount();

    for (const empty of [null, undefined, false]) {
      const view = render(<DocsBlocks blocks={blocks} renderAfterTable={/** Return an empty extension value. */ () => empty} />);
      expect(view.container.querySelector<HTMLElement>('[data-doc-block-id="top-table"]')!.nextElementSibling).toBe(
        view.container.querySelector<HTMLElement>('[data-doc-block-id="after"]'),
      );
      view.unmount();
    }
  });

  it("avoids React sibling key collisions when a block ID uses the after- prefix", /** Confirm table and extension stay keyed by the raw table ID. */ () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(/** Capture React duplicate-key warnings. */ () => {});
    const { container } = render(
      <DocsBlocks
        blocks={[
          { id: "foo", type: "table", content: tableContent },
          { id: "after-foo", type: "paragraph", content: [{ type: "text", text: "Later block" }] },
        ]}
        renderAfterTable={/** Render a marker node beneath table foo. */ (blockId: string) => <div data-testid={`ext-${blockId}`}>{blockId}</div>}
      />,
    );
    const keyErrors = errorSpy.mock.calls.filter(/** Detect React duplicate sibling key errors. */ (args) => args.some((arg) => String(arg).includes("same key")));
    expect(keyErrors).toEqual([]);
    const tableBlock = container.querySelector<HTMLElement>('[data-doc-block-id="foo"]')!;
    const ext = screen.getByTestId("ext-foo");
    const later = container.querySelector<HTMLElement>('[data-doc-block-id="after-foo"]')!;
    expect(tableBlock.nextElementSibling).toBe(ext);
    expect(ext.nextElementSibling).toBe(later);
  });
});
