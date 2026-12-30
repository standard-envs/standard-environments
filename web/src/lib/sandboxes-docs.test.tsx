import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { DocsProvider, useDocs } from "./docs-context";
import { DOCS_TARGETS, docsTargetHostsPath } from "./docs-targets";

vi.mock("@/app/(app)/tasks/tasks-extensions", /** Model a build with the hosted Hub section. */ () => ({ EXTRA_TASKS_SECTIONS: [{ id: "sandboxes", label: "Agent Control Plane" }] }));
vi.mock("next/navigation", /** Provide the current Hub route. */ () => ({ usePathname: () => "/tasks", useSearchParams: () => new URLSearchParams(window.location.search), useRouter: () => ({ push: vi.fn(), replace: vi.fn() }) }));

/** Expose the opening and followed target to the test. */
function Workspace() {
  const docs = useDocs();
  return <><button onClick={() => docs.setOpen(true)}>Open documentation</button><output data-testid="target">{docs.contextTarget ?? "none"}</output><section data-docs-target="sandboxes-mcp" tabIndex={-1}>MCP panel<div data-docs-target="sandboxes-mcp-add" tabIndex={-1}><button>Add server</button></div><div data-docs-target="sandboxes-mcp-tools" tabIndex={-1}><button>Tools</button></div></section></>;
}

beforeEach(/** Reset the Hub location and reader preferences. */ () => {
  localStorage.clear();
  window.history.replaceState(null, "", "/tasks?section=sandboxes&tab=mcp");
});

it("binds the sandbox guide to registered targets with distinct route boundaries", /** Check the seed against the hosted-section registry. */ () => {
  const seed = JSON.parse(readFileSync(resolve(process.cwd(), "../services/api/src/ge_api/docs_seed/sandboxes.json"), "utf8")) as { targets: { key: string; block_id: string }[]; blocks: { id: string }[] };
  const ids = new Set(seed.blocks.map((block) => block.id));
  expect(seed.targets).toHaveLength(47);
  for (const target of seed.targets) {
    expect(ids.has(target.block_id), target.key).toBe(true);
    expect(DOCS_TARGETS.find((item) => item.key === target.key)?.slug, target.key).toBe("sandboxes");
  }
  const details = seed.targets.filter((target) => target.key.startsWith("sandboxes-detail-"));
  const mcp = seed.targets.filter((target) => target.key.startsWith("sandboxes-mcp-"));
  expect(details).toHaveLength(9);
  expect(mcp).toHaveLength(5);
  for (const { key } of details) {
    expect(docsTargetHostsPath(key, "/tasks/sandboxes/x"), key).toBe(true);
    expect(docsTargetHostsPath(key, "/tasks"), key).toBe(false);
  }
  for (const { key } of mcp) {
    expect(docsTargetHostsPath(key, "/tasks"), key).toBe(true);
    expect(docsTargetHostsPath(key, "/tasks/sandboxes/x"), key).toBe(false);
  }
});

it("opens at the active outer panel, then follows nested clicks and focus", /** The nearest nested target wins when Follow is enabled. */ () => {
  localStorage.setItem("ge.docs.follow", "true");
  const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
  try {
    render(<DocsProvider><Workspace /></DocsProvider>);
    fireEvent.click(screen.getByText("Open documentation"));
    expect(screen.getByTestId("target")).toHaveTextContent(/^sandboxes-mcp$/);
    fireEvent.click(screen.getByText("Add server"));
    expect(screen.getByTestId("target")).toHaveTextContent(/^sandboxes-mcp-add$/);
    fireEvent.focusIn(screen.getByText("Tools"));
    expect(screen.getByTestId("target")).toHaveTextContent(/^sandboxes-mcp-tools$/);
  } finally {
    rects.mockRestore();
  }
});
