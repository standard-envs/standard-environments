import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { DocsBlocks } from "./docs-blocks";
import { docsParentChoices } from "./docs-editor-state";
import type { DocsPage } from "@/data/docs-client";
import { docsBlockSchema } from "@/data/docs-client";
import editorBlocks from "./docs-editor-blocknote.fixture.json";

vi.mock("./docs-diagram", () => ({ DocsDiagram: ({ code }: { code: string }) => <figure aria-label="Rendered diagram">{code}</figure> }));

describe("documentation blocks", () => {
  it("retains stable nested block anchors and selection callbacks", () => {
    const select = vi.fn();
    const { container } = render(<DocsBlocks blocks={[{ id: "section", type: "heading", content: [{ type: "text", text: "Start here" }], children: [{ id: "child", type: "paragraph", content: [{ type: "text", text: "Details" }] }] }]} onBlockClick={select} />);
    expect(container.querySelector("#section")).toHaveTextContent("Start here");
    expect(container.querySelector("#child")).toHaveAttribute("data-doc-block-id", "child");
    fireEvent.click(screen.getByRole("button", { name: "Discuss this paragraph block" }));
    expect(select).toHaveBeenCalledWith("child");
  });
  it("allows only safe links and authenticated documentation image URLs", () => {
    const { container } = render(<DocsBlocks blocks={[{ id: "p", type: "paragraph", content: [{ type: "link", href: "javascript:alert(1)", content: [{ type: "text", text: "Unsafe" }] }] }, { id: "image", type: "image", props: { url: `/api/ge/docs/images/${"a".repeat(64)}`, name: "Example" } }, { id: "external", type: "image", props: { url: "https://external.test/track.png" } }]} />);
    expect(screen.getByText("Unsafe")).not.toHaveAttribute("href");
    expect(screen.getByAltText("Example")).toHaveAttribute("src", `/api/ge/docs/images/${"a".repeat(64)}`);
    expect(container.querySelectorAll("img")).toHaveLength(1);
  });
  it("excludes the current page and all descendants from parent choices", () => {
    const pages = [{ id: "root", parent_id: null }, { id: "child", parent_id: "root" }, { id: "grandchild", parent_id: "child" }, { id: "other", parent_id: null }] as DocsPage[];
    expect(docsParentChoices(pages, "root").map((page) => page.id)).toEqual(["other"]);
  });
  it("renders Mermaid source as a diagram while keeping section comments separate from generated labels", () => {
    const select = vi.fn();
    const { container } = render(<DocsBlocks blocks={[{ id: "diagram", type: "codeBlock", props: { language: "mermaid" }, content: [{ type: "text", text: "flowchart LR\nA[Choose task] --> B[Run agent]" }] }]} onBlockClick={select} />);
    expect(screen.getByRole("figure", { name: "Rendered diagram" })).toHaveTextContent("Choose task");
    expect(container.querySelector('[data-doc-block-id="diagram"] [data-doc-block-content]')).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Discuss this codeBlock block" }));
    expect(select).toHaveBeenCalledWith("diagram");
  });
  it("preserves editor table headers, column widths, and formatted cells", () => {
    const table = editorBlocks.find((block) => block.type === "table")!;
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
    expect(formatted).toHaveStyle({ color: "#2874ad", backgroundColor: "#a9811624", textAlign: "right" });
    expect(within(formatted).getByRole("link", { name: "Ten runs" })).toHaveAttribute("href", "/benchmarks");
    expect(formatted.querySelector("em strong")).toHaveTextContent("Ten runs");
    const columns = screen.getByRole("table").querySelectorAll("col");
    expect(columns).toHaveLength(2);
    expect(columns[0]).toHaveStyle({ width: "180px" });
    expect(columns[1]).toHaveStyle({ width: "240px" });
  });
  it("preserves merged and legacy inline-array table cells", () => {
    render(<DocsBlocks blocks={[{ id: "merged", type: "table", content: { type: "tableContent", headerRows: 1, rows: [
      { cells: [{ type: "tableCell", props: { colspan: 2, rowspan: 1 }, content: [{ type: "text", text: "Shared heading" }] }] },
      { cells: [{ type: "tableCell", props: { colspan: 1, rowspan: 2 }, content: [{ type: "text", text: "Spanning cell" }] }, [{ type: "text", text: "Legacy cell", styles: { underline: true } }]] },
      { cells: [[{ type: "text", text: "Last cell" }]] },
    ] } }]} />);
    expect(screen.getByRole("columnheader", { name: "Shared heading" })).toHaveAttribute("colspan", "2");
    expect(screen.getByRole("cell", { name: "Spanning cell" })).toHaveAttribute("rowspan", "2");
    expect(screen.getByRole("cell", { name: "Legacy cell" }).querySelector("u")).toHaveTextContent("Legacy cell");
  });
  it("applies only bounded table widths and supported cell styles in draft previews", () => {
    render(<DocsBlocks blocks={[{ id: "preview", type: "table", content: { type: "tableContent", columnWidths: [null, 0, -1, 4097, Infinity, 4096], rows: [{ cells: [
      { type: "tableCell", props: { textColor: "url(https://external.test)", backgroundColor: "#ffffff", textAlignment: "invalid" }, content: [{ type: "text", text: "Unstyled" }] },
    ] }] } }]} />);
    const columns = screen.getByRole("table").querySelectorAll("col");
    expect(columns).toHaveLength(6);
    expect(Array.from(columns).map((column) => column.style.width)).toEqual(["", "", "", "", "", "4096px"]);
    expect(screen.getByRole("cell", { name: "Unstyled" })).not.toHaveAttribute("style");
  });
});
