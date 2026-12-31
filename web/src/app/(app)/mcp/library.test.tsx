import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { docsTargetHostsPath } from "@/lib/docs-targets";
import { McpLibrary } from "./library";

vi.mock("next/navigation", /** Provide navigation stubs for the MCP list page. */ () => ({
  usePathname: /** Return the MCP catalogue route. */ () => "/mcp",
  useSearchParams: /** Return empty query parameters. */ () => new URLSearchParams(),
  useRouter: /** Return a router stub. */ () => ({ push: vi.fn() }),
}));

vi.mock("@/lib/identity", /** Provide the authenticated identity fixture. */ () => ({
  useIdentity: /** Return a signed-in viewer identity. */ () => ({ identity: { userId: "viewer-1" } }),
}));

const servers = [
  {
    slug: "github-mcp",
    name: "GitHub",
    group: "modelcontextprotocol/servers",
    language: "typescript",
    transport: "stdio",
    upstream: "https://git.invalid/octocat/repo-tools",
    version_or_pin: "v0.6.2",
    tool_count: 14,
    needs_credentials: true,
    description: "Manage repositories, issues, and pull requests.",
    tool_names: ["create_issue", "get_pull_request"],
    license: "MIT",
    digest: "sha256:" + "a".repeat(64),
    updated_at: "2026-12-05T12:00:00Z",
  },
  {
    slug: "sqlite-mcp",
    name: "SQLite",
    group: "anthropic/tools",
    language: "python",
    transport: "sse",
    upstream: "https://db.invalid/addon",
    version_or_pin: null,
    tool_count: null,
    needs_credentials: null,
    description: "Run read-only queries against local databases.",
    tool_names: ["query_table", "describe_schema"],
    license: null,
    digest: "sha256:" + "b".repeat(64),
    updated_at: "2026-12-05T12:00:00Z",
  },
  {
    slug: "fetch-mcp",
    name: "Fetch",
    group: "community/web",
    language: "rust",
    transport: "streamable-http",
    upstream: "https://fetch.invalid/mcp",
    version_or_pin: null,
    tool_count: null,
    needs_credentials: false,
    description: null,
    tool_names: [],
    license: null,
    digest: "sha256:" + "c".repeat(64),
    updated_at: "2026-12-05T12:00:00Z",
  },
];

beforeEach(/** Reset fetch before each test. */ () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(/** Serve only the exact M1 MCP catalogue list route. */ async (url: string) => {
      if (url === "/api/ge/mcp-catalog") return Response.json(servers);
      return Response.json({ detail: "Not found" }, { status: 404 });
    }),
  );
});

afterEach(/** Restore global fetch after each test. */ () => vi.unstubAllGlobals());

/** Mount the MCP library under a fresh query cache. */
function renderLibrary() {
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <McpLibrary />
    </QueryClientProvider>,
  );
}

it("owns its scroll container and renders the MCP catalogue columns", /** Verify scroll layout, columns, and unknown credentials state. */ async () => {
  const { container } = renderLibrary();
  expect(container.firstElementChild).toHaveClass("h-full", "overflow-y-auto");
  expect(container.querySelector(".workspace-header")).toBeNull();
  expect(screen.getByRole("heading", { level: 1, name: "MCP" })).toHaveClass("sr-only");
  const githubLink = await screen.findByRole("link", { name: "GitHub" });
  expect(githubLink).toHaveAttribute("href", "/mcp/github-mcp");
  expect(githubLink).toHaveClass("font-medium", "hover:text-accent");
  expect(githubLink).not.toHaveClass("border");
  expect(githubLink).not.toHaveClass("bg-panel");
  expect(githubLink).not.toHaveClass("rounded-md");
  expect(screen.getByRole("searchbox", { name: "Search MCP servers" })).not.toHaveAttribute("maxLength");
  expect(screen.getByText("modelcontextprotocol/servers")).toBeVisible();
  expect(screen.getByText("typescript")).toBeVisible();
  expect(screen.getByText("stdio")).toBeVisible();
  expect(screen.getByText("14")).toBeVisible();
  expect(screen.getByText("2")).toBeVisible();
  expect(screen.getAllByText("—").length).toBeGreaterThanOrEqual(2);
  expect(screen.getByText("Required")).toBeVisible();
  expect(screen.getByText("None")).toBeVisible();
  expect(screen.getByText("Unknown")).toBeVisible();
});

it("filters servers across name, group, upstream, description, and tool names", /** Verify mutually exclusive search queries match each of the five server fields. */ async () => {
  const user = userEvent.setup();
  renderLibrary();
  await screen.findByRole("link", { name: "GitHub" });
  const input = screen.getByRole("searchbox", { name: "Search MCP servers" });

  await user.type(input, "GitHub");
  expect(screen.getByRole("link", { name: "GitHub" })).toBeVisible();
  expect(screen.queryByRole("link", { name: "SQLite" })).not.toBeInTheDocument();

  await user.clear(input);
  await user.type(input, "anthropic/tools");
  expect(screen.queryByRole("link", { name: "GitHub" })).not.toBeInTheDocument();
  expect(screen.getByRole("link", { name: "SQLite" })).toBeVisible();

  await user.clear(input);
  await user.type(input, "db.invalid");
  expect(screen.queryByRole("link", { name: "GitHub" })).not.toBeInTheDocument();
  expect(screen.getByRole("link", { name: "SQLite" })).toBeVisible();

  await user.clear(input);
  await user.type(input, "repositories");
  expect(screen.getByRole("link", { name: "GitHub" })).toBeVisible();
  expect(screen.queryByRole("link", { name: "SQLite" })).not.toBeInTheDocument();

  await user.clear(input);
  await user.type(input, "describe_schema");
  expect(screen.queryByRole("link", { name: "GitHub" })).not.toBeInTheDocument();
  expect(screen.getByRole("link", { name: "SQLite" })).toBeVisible();

  await user.clear(input);
  await user.type(input, "GitHub create_issue");
  expect(screen.getByRole("link", { name: "GitHub" })).toBeVisible();
  expect(screen.queryByRole("link", { name: "SQLite" })).not.toBeInTheDocument();

  await user.clear(input);
  await user.type(input, "GitHub describe_schema");
  expect(screen.queryByRole("link", { name: "GitHub" })).not.toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "SQLite" })).not.toBeInTheDocument();
  expect(screen.getByText("No MCP servers match your search.")).toBeVisible();
});

it("offers a retry control when loading the MCP catalogue fails", /** Verify error recovery retries GET /mcp-catalog. */ async () => {
  const user = userEvent.setup();
  const fetchMock = vi
    .fn()
    .mockResolvedValueOnce(Response.json({ detail: "Catalogue unavailable" }, { status: 503 }))
    .mockResolvedValueOnce(Response.json(servers));
  vi.stubGlobal("fetch", fetchMock);
  renderLibrary();
  expect(await screen.findByRole("alert")).toHaveTextContent("Catalogue unavailable");
  await user.click(screen.getByRole("button", { name: "Retry catalogue" }));
  expect(await screen.findByRole("link", { name: "GitHub" })).toBeVisible();
});

it("falls back to HTTP status text when an error response body is not JSON", /** Verify HTML or unreadable HTTP error bodies surface Request failed (status) instead of a JSON parse error. */ async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(/** Return an HTTP 502 HTML gateway error without a JSON payload. */ async () =>
      new Response("<html><body>Bad Gateway</body></html>", {
        status: 502,
        headers: { "content-type": "text/html" },
      }),
    ),
  );
  renderLibrary();
  expect(await screen.findByRole("alert")).toHaveTextContent("Request failed (502)");
});

it("keeps previously loaded servers visible when a background refetch fails", /** Verify cached catalogue rows stay mounted beneath an error alert on refresh failure. */ async () => {
  const fetchMock = vi
    .fn()
    .mockResolvedValueOnce(Response.json(servers))
    .mockResolvedValueOnce(Response.json({ detail: "Refresh failed" }, { status: 503 }));
  vi.stubGlobal("fetch", fetchMock);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <McpLibrary />
    </QueryClientProvider>,
  );

  expect(await screen.findByRole("link", { name: "GitHub" })).toBeVisible();
  await client.refetchQueries({ queryKey: ["mcp-catalog", "viewer-1"] });
  expect(await screen.findByRole("alert")).toHaveTextContent("Refresh failed");
  expect(screen.getByRole("link", { name: "GitHub" })).toBeVisible();
});

it("maps /mcp and /mcp/[slug] to their docs targets cleanly", /** Verify mcp-library matches only /mcp while mcp-source hosts /mcp/[slug]. */ () => {
  expect(docsTargetHostsPath("mcp-library", "/mcp")).toBe(true);
  expect(docsTargetHostsPath("mcp-library", "/mcp/github-mcp")).toBe(false);
  expect(docsTargetHostsPath("mcp-source", "/mcp")).toBe(true);
  expect(docsTargetHostsPath("mcp-source", "/mcp/github-mcp")).toBe(true);
});

it("shows an empty-catalogue message instead of a search mismatch when no servers are stored", /** Verify [] response with empty search reports an empty catalogue rather than a search miss. */ async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(/** Return an empty MCP catalogue list. */ async (url: string) => {
      if (url === "/api/ge/mcp-catalog") return Response.json([]);
      return Response.json({ detail: "Not found" }, { status: 404 });
    }),
  );
  renderLibrary();
  expect(await screen.findByText("No MCP servers in the catalogue yet.")).toBeVisible();
  expect(screen.queryByText("No MCP servers match your search.")).not.toBeInTheDocument();
});
