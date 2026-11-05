import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { DocsBlocks } from "./docs-blocks";
import { docsParentChoices } from "./docs-editor-state";
import type { DocsPage } from "@/data/docs-client";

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
});
