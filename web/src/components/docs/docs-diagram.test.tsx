import { act, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { DocsDiagram, renderDocsDiagram } from "./docs-diagram";

const mermaid = vi.hoisted(() => ({ initialize: vi.fn(), render: vi.fn() }));
vi.mock("mermaid", () => ({ default: mermaid }));
const svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 500 200"><title>Evaluation loop</title><desc>A task leads to a run and then evaluation.</desc><rect width="100" height="40"/><text>Run</text></svg>';

beforeEach(() => {
  mermaid.render.mockResolvedValue({ svg });
  Object.defineProperty(URL, "createObjectURL", { configurable: true, value: vi.fn(() => "blob:local-diagram") });
  Object.defineProperty(URL, "revokeObjectURL", { configurable: true, value: vi.fn() });
});

describe("documentation diagrams", () => {
  it("uses strict local rendering with HTML labels and automatic document scanning disabled", async () => {
    const result = await renderDocsDiagram("flowchart LR\n  A --> B", "diagram-security");
    expect(mermaid.initialize).toHaveBeenCalledWith(expect.objectContaining({ securityLevel: "strict", htmlLabels: false, startOnLoad: false, suppressErrorRendering: true }));
    expect(result).toMatchObject({ title: "Evaluation loop", description: "Evaluation loop. A task leads to a run and then evaluation.", width: 500, height: 200 });
  });

  it("sanitizes scripts, clickable links, embedded HTML, images, and external CSS resources", async () => {
    mermaid.render.mockResolvedValue({ svg: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 100" onload="alert(1)"><script>alert(1)</script><foreignObject><div>HTML</div></foreignObject><a href="javascript:alert(1)"><text>Safe label</text></a><image href="https://outside.test/image.png"/><style>@import "https://outside.test/font.css";</style><rect style="fill:url(https://outside.test/fill)"/><path marker-end="url(#arrow)"/></svg>' });
    const result = await renderDocsDiagram("flowchart LR\n  A --> B", "diagram-sanitize");
    expect(result.svg).toContain("Safe label");
    expect(result.svg).toContain('marker-end="url(#arrow)"');
    expect(result.svg).not.toMatch(/script|foreignObject|<a\s|onload|outside\.test|<image|@import/i);
    expect(document.querySelector("[aria-hidden=true] svg")).toBeNull();
  });

  it("rejects per-diagram configuration and resources before rendering into the measuring DOM", async () => {
    const calls = mermaid.render.mock.calls.length;
    await expect(renderDocsDiagram('%%{init: {securityLevel: "loose"}}%%\nflowchart LR\nA-->B', "diagram-config")).rejects.toThrow("configuration directives");
    await expect(renderDocsDiagram('flowchart LR\nA@{img: "https://outside.test/image.png"}', "diagram-image")).rejects.toThrow("text and shapes");
    expect(mermaid.render.mock.calls).toHaveLength(calls);
  });

  it("shows an accessible image and releases the local image URL on unmount", async () => {
    const mounted = render(<DocsDiagram code="flowchart LR\nA-->B" />);
    const image = await screen.findByRole("img", { name: "Evaluation loop. A task leads to a run and then evaluation." });
    expect(image).toHaveAttribute("src", "blob:local-diagram");
    expect(screen.getByText("View diagram source")).toBeInTheDocument();
    mounted.unmount();
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:local-diagram");
  });

  it("contains malformed diagrams without losing the document or its text fallback", async () => {
    mermaid.render.mockRejectedValue(new Error("Parse error"));
    render(<><p>Document content</p><DocsDiagram code="not valid mermaid" /></>);
    expect(await screen.findByText(/could not be rendered/)).toBeVisible();
    expect(screen.getByText("Document content")).toBeVisible();
    expect(screen.getByText("not valid mermaid")).toBeInTheDocument();
  });

  it("accepts a real Mermaid flowchart with an accessible title and description", async () => {
    const actual = await vi.importActual<typeof import("mermaid")>("mermaid");
    await expect(actual.default.parse("flowchart LR\naccTitle: Evaluation loop\naccDescr: Choose a task, run an agent, and inspect results.\nA[Task]-->B[Run]-->C[Results]")).resolves.toMatchObject({ diagramType: "flowchart-v2" });
  });

  it("renders ordinary Mermaid colors while rejecting CSS escape obfuscation before rendering", async () => {
    const actual = await vi.importActual<typeof import("mermaid")>("mermaid");
    actual.default.initialize({ securityLevel: "strict", htmlLabels: false, startOnLoad: false, flowchart: { htmlLabels: false } });
    const nativeBBox = Object.getOwnPropertyDescriptor(SVGElement.prototype, "getBBox");
    const nativeTextLength = Object.getOwnPropertyDescriptor(SVGElement.prototype, "getComputedTextLength");
    Object.defineProperty(SVGElement.prototype, "getComputedTextLength", { configurable: true, value: () => 100 });
    Object.defineProperty(SVGElement.prototype, "getBBox", { configurable: true, value: () => ({ x: 0, y: 0, width: 100, height: 20 }) });
    mermaid.render.mockImplementation(actual.default.render);
    try {
      const result = await renderDocsDiagram("flowchart LR\nA[Styled]-->B[Classed]\nstyle A fill:red\nclassDef highlighted fill:blue\nclass B highlighted\nlinkStyle 0 stroke:green", "diagram-safe-colors");
      expect(result.svg).toMatch(/fill:\s*red/);
      expect(result.svg).toMatch(/fill:\s*blue/);
      expect(result.svg).toMatch(/stroke:\s*green/);
      const calls = mermaid.render.mock.calls.length;
      for (const directive of ["style A fill:ur\\6c(test)", "classDef x fill:ur\\6c(test)", "linkStyle 0 stroke:ur\\6c(test)"]) {
        await expect(renderDocsDiagram(`flowchart LR\nA-->B\n${directive}`, "diagram-escaped-css")).rejects.toThrow("text and shapes");
      }
      expect(mermaid.render.mock.calls).toHaveLength(calls);
    } finally {
      if (nativeTextLength) Object.defineProperty(SVGElement.prototype, "getComputedTextLength", nativeTextLength);
      else Reflect.deleteProperty(SVGElement.prototype, "getComputedTextLength");
      if (nativeBBox) Object.defineProperty(SVGElement.prototype, "getBBox", nativeBBox);
      else Reflect.deleteProperty(SVGElement.prototype, "getBBox");
    }
  });
  it("drops a mixed safe and external CSS attribute while retaining a safe marker", /** Check all URLs in an attribute before retaining it. */ async () => {
    mermaid.render.mockResolvedValue({ svg: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 100"><path id="mixed" style="marker-end:url(#arrow);fill:url(https://outside.test/fill)"/><path id="local" marker-end="url(#arrow)"/></svg>' });
    const result = await renderDocsDiagram("flowchart LR\nA-->B", "diagram-mixed-css");
    const parsed = new DOMParser().parseFromString(result.svg, "image/svg+xml");
    expect(parsed.querySelector("#mixed")?.getAttribute("style")).toBeNull();
    expect(parsed.querySelector("#local")?.getAttribute("marker-end")).toBe("url(#arrow)");
    expect(result.svg).not.toContain("outside.test");
  });
  it("does not create a blob URL when a pending render resolves after unmount", /** Check cancellation wins over a late Mermaid result. */ async () => {
    let finish!: (value: { svg: string }) => void;
    mermaid.render.mockClear();
    mermaid.render.mockImplementation(/** Delay Mermaid until after unmount. */ () => new Promise(/** Retain the completion callback. */ (resolve) => { finish = resolve; }));
    const view = render(<DocsDiagram code="flowchart LR\nA-->B" />);
    await waitFor(/** Wait for Mermaid to start rendering. */ () => expect(mermaid.render).toHaveBeenCalled());
    view.unmount();
    await act(/** Resolve the pending render. */ async () => { finish({ svg }); await Promise.resolve(); });
    expect(URL.createObjectURL).not.toHaveBeenCalled();
  });
});
