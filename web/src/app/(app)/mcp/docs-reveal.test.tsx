import { type ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { DocsProvider, useDocs } from "@/lib/docs-context";
import { type DocsTargetKey } from "@/lib/docs-targets";
import { McpLibrary } from "./library";
import { McpSource } from "./source";

const navigation = vi.hoisted(/** Track active pathname across MCP reveal tests. */ () => ({ pathname: "/mcp" }));
vi.mock("next/navigation", /** Mock Next router and URL navigation hooks for DocsProvider. */ () => ({
  useSearchParams: /** Return URL search params for current window location. */ () =>
    new URLSearchParams(window.location.search),
  usePathname: /** Return the active test pathname. */ () => navigation.pathname,
  useRouter: /** Return no-op navigation methods. */ () => ({ push: vi.fn(), replace: vi.fn() }),
}));

beforeEach(/** Reset browser globals before each MCP reveal test. */ () => {
  vi.unstubAllGlobals();
  localStorage.clear();
  Element.prototype.scrollIntoView = vi.fn();
});

/** Render a showInApp trigger alongside mounted MCP route surfaces. */
function McpDocsWorkspace({ target, children }: { target: DocsTargetKey; children: ReactNode }) {
  const docs = useDocs();
  return (
    <>
      <button onClick={/** Reveal the active MCP docs target. */ () => docs.showInApp(target)}>
        Reveal MCP target
      </button>
      {children}
    </>
  );
}

it("reveals and focuses the real McpLibrary and McpSource data-docs-target anchors", /** Verify contextual showInApp locates and focuses mounted MCP containers. */ async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(/** Serve minimal valid MCP catalogue and source payloads. */ async (url: string) => {
      if (url === "/api/ge/mcp-catalog") return Response.json([]);
      if (url === "/api/ge/mcp-catalog/github-mcp") {
        return Response.json({
          slug: "github-mcp",
          name: "GitHub",
          group: "modelcontextprotocol/servers",
          language: "typescript",
          transport: "stdio",
          upstream: "https://github.com/modelcontextprotocol/servers",
          version_or_pin: null,
          tool_count: 1,
          needs_credentials: false,
          description: null,
          tool_names: ["search_code"],
          license: null,
          digest: "sha256:abc",
          updated_at: "2026-12-06T00:00:00Z",
        });
      }
      if (url === "/api/ge/mcp-catalog/github-mcp/tree") {
        return Response.json({
          kind: "mcp",
          repository: "github-mcp",
          revision: "sha256:abc",
          paths: ["README.md"],
          sizes: { "README.md": 12 },
          entrypoints: ["README.md"],
          view: "original",
        });
      }
      if (url.startsWith("/api/ge/mcp-catalog/github-mcp/file?")) {
        return new Response("# GitHub MCP\n");
      }
      return Response.json({ detail: "Not found" }, { status: 404 });
    }),
  );

  navigation.pathname = "/mcp";
  window.history.replaceState(null, "", "/mcp");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const libraryView = render(
    <QueryClientProvider client={client}>
      <DocsProvider>
        <McpDocsWorkspace target="mcp-library">
          <McpLibrary />
        </McpDocsWorkspace>
      </DocsProvider>
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByText("Reveal MCP target"));
  await waitFor(/** Wait for the McpLibrary container anchor to receive focus. */ () => {
    expect(document.querySelector('[data-docs-target="mcp-library"]')).toHaveFocus();
  });
  libraryView.unmount();

  navigation.pathname = "/mcp/github-mcp";
  window.history.replaceState(null, "", "/mcp/github-mcp");
  render(
    <QueryClientProvider client={client}>
      <DocsProvider>
        <McpDocsWorkspace target="mcp-source">
          <McpSource slug="github-mcp" />
        </McpDocsWorkspace>
      </DocsProvider>
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByText("Reveal MCP target"));
  await waitFor(/** Wait for the McpSource container anchor to receive focus. */ () => {
    expect(document.querySelector('[data-docs-target="mcp-source"]')).toHaveFocus();
  });
});
