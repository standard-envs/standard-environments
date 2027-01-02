import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { mcpSourceTreeSchema } from "@/data/mcp-catalog-client";
import { McpSource } from "./source";

vi.mock("@/lib/identity", /** Provide the authenticated viewer identity. */ () => ({
  useIdentity: /** Return a signed-in viewer identity. */ () => ({ identity: { userId: "viewer-1" } }),
}));

afterEach(/** Restore global fetch after each test. */ () => vi.unstubAllGlobals());

const sampleServer = {
  slug: "github-mcp",
  name: "GitHub",
  group: "modelcontextprotocol/servers",
  language: "typescript",
  transport: "stdio",
  upstream: "https://github.com/modelcontextprotocol/servers",
  version_or_pin: "v0.6.2",
  tool_count: 2,
  needs_credentials: true,
  description: "Manage repositories and pull requests.",
  tool_names: ["create_issue", "get_pull_request"],
  license: "MIT",
  digest: "sha256:" + "a".repeat(64),
  updated_at: "2026-12-05T12:00:00Z",
};

const sampleTree = {
  kind: "mcp",
  repository: "github-mcp",
  revision: sampleServer.digest,
  paths: ["README.md", "src/index.ts"],
  sizes: { "README.md": 18, "src/index.ts": 24 },
  entrypoints: ["README.md"],
  view: "original",
};

/** Mount the MCP detail view against mocked M1 endpoints. */
function renderSource(serverOverrides: Partial<typeof sampleServer> = {}, fileBody = "# GitHub MCP\n") {
  const server = { ...sampleServer, ...serverOverrides };
  vi.stubGlobal(
    "fetch",
    vi.fn(/** Serve exact M1 MCP server metadata, source tree, and file URLs. */ async (url: string) => {
      if (url === "/api/ge/mcp-catalog/github-mcp/tree") return Response.json(sampleTree);
      if (url.startsWith("/api/ge/mcp-catalog/github-mcp/file?")) {
        const params = new URL(url, "http://localhost").searchParams;
        if (params.get("revision") !== sampleServer.digest) {
          return Response.json({ detail: "Missing or wrong revision" }, { status: 400 });
        }
        return new Response(fileBody);
      }
      if (url === "/api/ge/mcp-catalog/github-mcp") return Response.json(server);
      return Response.json({ detail: "Not found" }, { status: 404 });
    }),
  );
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <McpSource slug="github-mcp" />
    </QueryClientProvider>,
  );
}

it("renders a single source view with Download source, Copy, Raw / download, safe Upstream, and task TOML", /** Verify detail layout, single source view without adapter tab, downloads, and TOML snippet. */ async () => {
  const user = userEvent.setup();
  const writeText = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined);
  const { container } = renderSource();

  expect(container.firstElementChild).toHaveClass("h-full", "overflow-y-auto");
  expect(await screen.findByRole("heading", { name: "GitHub" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Harbor adapter" })).not.toBeInTheDocument();
  const backLink = screen.getByRole("link", { name: "← MCP" });
  expect(backLink).toHaveAttribute("href", "/mcp");
  expect(backLink).toHaveClass("text-sm", "text-muted");
  expect(backLink).not.toHaveClass("border");
  expect(backLink).not.toHaveClass("bg-panel");
  expect(backLink).not.toHaveClass("rounded-md");
  const downloadSourceLink = await screen.findByRole("link", { name: "Download source" });
  expect(downloadSourceLink).toHaveAttribute(
    "href",
    "/api/ge/mcp-catalog/github-mcp/archive",
  );
  expect(downloadSourceLink).toHaveClass("border", "bg-panel");
  const upstreamLink = screen.getByRole("link", { name: "Upstream ↗" });
  expect(upstreamLink).toHaveAttribute("href", sampleServer.upstream);
  expect(upstreamLink).toHaveClass("text-accent");
  expect(upstreamLink).not.toHaveClass("border");
  expect(upstreamLink).not.toHaveClass("bg-panel");
  expect(upstreamLink).not.toHaveClass("rounded-md");
  expect(screen.getByRole("button", { name: "Copy snippet" })).toHaveClass("border", "bg-bg");
  expect(screen.getByText(`github-mcp · ${sampleServer.digest}`)).toBeVisible();
  expect(await screen.findByRole("link", { name: "Raw / download" })).toHaveAttribute(
    "href",
    `/api/ge/mcp-catalog/github-mcp/file?${new URLSearchParams({
      path: "README.md",
      revision: sampleServer.digest,
      raw: "true",
    })}`,
  );
  expect(screen.getByRole("link", { name: "Raw / download" })).toHaveClass("bg-action-soft", "text-action-soft-fg");
  expect(screen.getByRole("button", { name: "Copy" })).toHaveClass("bg-action-soft", "text-action-soft-fg");
  expect(screen.queryByRole("button", { name: "Previous files" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Next files" })).not.toBeInTheDocument();

  expect(screen.getByText(/# Set command\/args or url/)).toBeVisible();
  expect(screen.getByText(/\[\[environment\.mcp_servers\]\]/)).toBeVisible();
  expect(screen.getByText(/name = "github-mcp"/)).toBeVisible();
  expect(screen.getByText(/transport = "stdio"/)).toBeVisible();
  expect(screen.getByText(/args = \["<entrypoint>"\]/)).toBeVisible();

  await user.click(screen.getByRole("button", { name: "Copy" }));
  expect(writeText).toHaveBeenCalledWith("# GitHub MCP\n");

  await user.click(screen.getByRole("button", { name: "Copy snippet" }));
  expect(writeText).toHaveBeenCalledWith(
    '# Set command/args or url to match how this server runs in your task container (see README)\n[[environment.mcp_servers]]\nname = "github-mcp"\ntransport = "stdio"\ncommand = "<command>"\nargs = ["<entrypoint>"]',
  );
  expect(screen.getByRole("button", { name: "Copied snippet" })).toBeVisible();
});

it("hides unsafe upstream links and emits url for HTTP and SSE transports", /** Verify unsafe URL rejection plus streamable-http and sse TOML fields. */ async () => {
  const { unmount } = renderSource({ upstream: "javascript:alert(1)", transport: "http" });
  expect(await screen.findByRole("heading", { name: "GitHub" })).toBeVisible();
  expect(screen.queryByRole("link", { name: "Upstream ↗" })).not.toBeInTheDocument();
  expect(screen.getByText(/transport = "streamable-http"/)).toBeVisible();
  expect(screen.getByText(/url = "<server-url>"/)).toBeVisible();

  unmount();
  const credView = renderSource({ upstream: "https://user:token@github.com/modelcontextprotocol/servers" });
  expect(await screen.findByRole("heading", { name: "GitHub" })).toBeVisible();
  expect(screen.queryByRole("link", { name: "Upstream ↗" })).not.toBeInTheDocument();

  credView.unmount();
  const sseView = renderSource({ transport: "sse" });
  expect(await screen.findByText(/transport = "sse"/)).toBeVisible();
  expect(screen.getByText(/url = "<server-url>"/)).toBeVisible();

  sseView.unmount();
  renderSource({ transport: "custom-rpc" });
  expect(await screen.findByText(/requires manual/)).toBeVisible();
  expect(screen.queryByRole("button", { name: "Copy snippet" })).not.toBeInTheDocument();
});

it("opens the recorded README entrypoint first, and falls back to the first file when entrypoints is empty", /** Verify default file selection uses the shallowest README entrypoint from mcp_tree or the first sorted file. */ async () => {
  const trees = [
    {
      ...sampleTree,
      paths: ["a-first.txt", "docs/README.md", "src/index.ts"],
      sizes: { "a-first.txt": 10, "docs/README.md": 18, "src/index.ts": 24 },
      entrypoints: ["docs/README.md"],
    },
    {
      ...sampleTree,
      paths: ["a-first.txt", "src/index.ts"],
      sizes: { "a-first.txt": 10, "src/index.ts": 24 },
      entrypoints: [],
    },
  ];
  for (const treeFixture of trees) {
    vi.stubGlobal(
      "fetch",
      vi.fn(/** Serve tree with production mcp_tree entrypoint shapes and revision-pinned file text. */ async (url: string) => {
        if (url === "/api/ge/mcp-catalog/github-mcp/tree") return Response.json(treeFixture);
        if (url.startsWith("/api/ge/mcp-catalog/github-mcp/file?")) {
          const params = new URL(url, "http://localhost").searchParams;
          if (params.get("revision") !== sampleServer.digest) {
            return Response.json({ detail: "Missing or wrong revision" }, { status: 400 });
          }
          const target = params.get("path");
          return new Response(target === "docs/README.md" ? "# Docs README\n" : "first file\n");
        }
        if (url === "/api/ge/mcp-catalog/github-mcp") return Response.json(sampleServer);
        return Response.json({ detail: "Not found" }, { status: 404 });
      }),
    );
    const { unmount } = render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <McpSource slug="github-mcp" />
      </QueryClientProvider>,
    );
    const expectedPath = treeFixture.entrypoints[0] ?? "a-first.txt";
    expect(await screen.findByRole("region", { name: `Preview ${expectedPath}` })).toBeVisible();
    unmount();
  }
});

it("syncs selected file paths to ?path= and loads non-default files", /** Verify clicking a tree file updates ?path= and fetches its content. */ async () => {
  const user = userEvent.setup();
  const fetchMock = vi.fn(/** Serve metadata, tree, and revision-pinned file contents. */ async (url: string) => {
    if (url === "/api/ge/mcp-catalog/github-mcp/tree") return Response.json(sampleTree);
    if (url.startsWith("/api/ge/mcp-catalog/github-mcp/file?")) {
      const params = new URL(url, "http://localhost").searchParams;
      if (params.get("revision") !== sampleServer.digest) {
        return Response.json({ detail: "Missing or wrong revision" }, { status: 400 });
      }
      const target = params.get("path");
      return new Response(target === "src/index.ts" ? "export const ok = true;\n" : "# GitHub MCP\n");
    }
    if (url === "/api/ge/mcp-catalog/github-mcp") return Response.json(sampleServer);
    return Response.json({ detail: "Not found" }, { status: 404 });
  });
  vi.stubGlobal("fetch", fetchMock);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <McpSource slug="github-mcp" initialPath="README.md" />
    </QueryClientProvider>,
  );

  expect(await screen.findByText(/# GitHub MCP/)).toBeVisible();
  expect(fetchMock).toHaveBeenCalledWith(
    `/api/ge/mcp-catalog/github-mcp/file?${new URLSearchParams({
      path: "README.md",
      revision: sampleServer.digest,
    })}`,
    { signal: expect.any(AbortSignal) },
  );
  await user.click(screen.getByRole("button", { name: /src\s*\// }));
  await user.click(screen.getByRole("button", { name: /index\.ts/ }));
  const preview = await screen.findByRole("region", { name: "Preview src/index.ts" });
  expect(preview).toHaveTextContent("export const ok = true;");
  expect(fetchMock).toHaveBeenCalledWith(
    `/api/ge/mcp-catalog/github-mcp/file?${new URLSearchParams({
      path: "src/index.ts",
      revision: sampleServer.digest,
    })}`,
    { signal: expect.any(AbortSignal) },
  );
  expect(window.location.search).toBe("?path=src%2Findex.ts");
  expect(screen.getByRole("link", { name: "Raw / download" })).toHaveAttribute(
    "href",
    `/api/ge/mcp-catalog/github-mcp/file?${new URLSearchParams({
      path: "src/index.ts",
      revision: sampleServer.digest,
      raw: "true",
    })}`,
  );
});

it("updates the previewed file when initialPath changes via query navigation", /** Verify prop-driven ?path= updates reset the active previewed path cleanly. */ async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(/** Serve metadata, tree, and revision-pinned per-path file contents. */ async (url: string) => {
      if (url === "/api/ge/mcp-catalog/github-mcp/tree") return Response.json(sampleTree);
      if (url.startsWith("/api/ge/mcp-catalog/github-mcp/file?")) {
        const params = new URL(url, "http://localhost").searchParams;
        if (params.get("revision") !== sampleServer.digest) {
          return Response.json({ detail: "Missing or wrong revision" }, { status: 400 });
        }
        const target = params.get("path");
        return new Response(target === "src/index.ts" ? "export const ok = true;\n" : "# GitHub MCP\n");
      }
      if (url === "/api/ge/mcp-catalog/github-mcp") return Response.json(sampleServer);
      return Response.json({ detail: "Not found" }, { status: 404 });
    }),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { rerender } = render(
    <QueryClientProvider client={client}>
      <McpSource slug="github-mcp" initialPath="README.md" />
    </QueryClientProvider>,
  );

  expect(await screen.findByRole("region", { name: "Preview README.md" })).toBeVisible();
  rerender(
    <QueryClientProvider client={client}>
      <McpSource slug="github-mcp" initialPath="src/index.ts" />
    </QueryClientProvider>,
  );
  expect(await screen.findByRole("region", { name: "Preview src/index.ts" })).toHaveTextContent(
    "export const ok = true;",
  );
  expect(screen.getByRole("button", { name: /index\.ts/ })).toBeVisible();
});

it("reports distinct clipboard denial guidance for file vs snippet copies", /** Verify snippet copy suggests manual selection while file copy suggests Raw / download. */ async () => {
  const user = userEvent.setup();
  vi.spyOn(navigator.clipboard, "writeText").mockRejectedValue(new Error("denied"));
  renderSource();

  await screen.findByRole("heading", { name: "GitHub" });
  await user.click(screen.getByRole("button", { name: "Copy snippet" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Could not copy snippet. Select and copy the snippet text manually.",
  );

  await user.click(screen.getByRole("button", { name: "Copy" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Could not copy. Try again or use Raw / download.",
  );
});

it("ignores late clipboard rejection after switching files", /** Verify an in-flight copy rejection from README does not surface an alert on a newly opened file. */ async () => {
  const user = userEvent.setup();
  let rejectCopy: ((error: Error) => void) | undefined;
  vi.spyOn(navigator.clipboard, "writeText").mockImplementation(
    /** Keep the clipboard write pending until manually rejected. */
    () => new Promise<void>(/** Capture reject callback. */ (_resolve, reject) => {
      rejectCopy = reject;
    }),
  );
  renderSource();

  await user.click(await screen.findByRole("button", { name: "Copy" }));
  await user.click(screen.getByRole("button", { name: /src\s*\// }));
  await user.click(screen.getByRole("button", { name: /index\.ts/ }));
  await screen.findByRole("region", { name: "Preview src/index.ts" });
  expect(await screen.findByRole("button", { name: "Copy" })).toBeVisible();
  await act(async () => {
    rejectCopy?.(new Error("denied"));
    await Promise.resolve();
  });
  expect(screen.getByRole("button", { name: "Copy" })).toBeVisible();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("surfaces HTTP error details when metadata or source tree requests fail", /** Verify explicit error alerts for server and tree load failures. */ async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(/** Fail server request with an explicit HTTP 404 detail. */ async () =>
      Response.json({ detail: "Server missing" }, { status: 404 }),
    ),
  );
  const { unmount } = render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <McpSource slug="missing-mcp" />
    </QueryClientProvider>,
  );
  expect(await screen.findByText("Server missing")).toBeVisible();
  unmount();

  vi.stubGlobal(
    "fetch",
    vi.fn(/** Return server metadata then fail tree request with HTTP 404 detail. */ async (url: string) => {
      if (url === "/api/ge/mcp-catalog/github-mcp/tree") {
        return Response.json({ detail: "Tree missing" }, { status: 404 });
      }
      return Response.json(sampleServer);
    }),
  );
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <McpSource slug="github-mcp" />
    </QueryClientProvider>,
  );
  expect(await screen.findByText("Tree missing")).toBeVisible();
});

it("keeps Download source and pinned Raw / download visible when file preview fails", /** Verify 422 file preview failures surface an alert while preserving download links. */ async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(/** Succeed on server/tree but reject file preview with HTTP 422. */ async (url: string) => {
      if (url === "/api/ge/mcp-catalog/github-mcp/tree") return Response.json(sampleTree);
      if (url === "/api/ge/mcp-catalog/github-mcp") return Response.json(sampleServer);
      if (url.startsWith("/api/ge/mcp-catalog/github-mcp/file?")) {
        return Response.json({ detail: "Binary file" }, { status: 422 });
      }
      return Response.json({ detail: "Not found" }, { status: 404 });
    }),
  );
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <McpSource slug="github-mcp" />
    </QueryClientProvider>,
  );

  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("Binary file");
  expect(alert.querySelector("a")).toHaveAttribute(
    "href",
    "/api/ge/mcp-catalog/github-mcp/archive",
  );
  expect(alert.querySelector("a")).toHaveTextContent("Download archive");
  expect(await screen.findByRole("link", { name: "Download source" })).toHaveAttribute(
    "href",
    "/api/ge/mcp-catalog/github-mcp/archive",
  );
  expect(screen.getByRole("link", { name: "Raw / download" })).toHaveAttribute(
    "href",
    `/api/ge/mcp-catalog/github-mcp/file?${new URLSearchParams({
      path: "README.md",
      revision: sampleServer.digest,
      raw: "true",
    })}`,
  );
});

it("enforces literal kind='mcp' and view='original' in mcpSourceTreeSchema", /** Verify MCP source tree schema rejects non-MCP kinds and non-original views. */ () => {
  expect(mcpSourceTreeSchema.safeParse(sampleTree).success).toBe(true);
  expect(mcpSourceTreeSchema.safeParse({ ...sampleTree, kind: "github" }).success).toBe(false);
  expect(mcpSourceTreeSchema.safeParse({ ...sampleTree, view: "adapter" }).success).toBe(false);
});

it("clears the other copy indicator when switching between file and snippet copies", /** Verify file and snippet copies keep only the latest copied action marked. */ async () => {
  const user = userEvent.setup();
  const writeText = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue();
  renderSource();

  await user.click(await screen.findByRole("button", { name: "Copy" }));
  expect(await screen.findByRole("button", { name: "Copied" })).toBeVisible();

  await user.click(screen.getByRole("button", { name: "Copy snippet" }));
  expect(await screen.findByRole("button", { name: "Copied snippet" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Copy" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Copied" })).not.toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Copy" }));
  expect(await screen.findByRole("button", { name: "Copied" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Copy snippet" })).toBeVisible();
  expect(writeText).toHaveBeenCalledTimes(3);
});

it("clears file copy confirmation when the source tree revision changes", /** Verify copied feedback resets when the same file path moves to a new digest. */ async () => {
  const user = userEvent.setup();
  let digest = sampleServer.digest;
  vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue();
  vi.stubGlobal(
    "fetch",
    vi.fn(/** Serve updated digest and tree when refetched after catalogue refresh. */ async (url: string) => {
      if (url === "/api/ge/mcp-catalog/github-mcp/tree") {
        return Response.json({ ...sampleTree, revision: digest });
      }
      if (url.startsWith("/api/ge/mcp-catalog/github-mcp/file?")) {
        const revision = new URL(url, "http://localhost").searchParams.get("revision");
        if (revision !== digest) {
          return Response.json({ detail: `Unexpected revision: ${revision}` }, { status: 400 });
        }
        return new Response(`content for ${digest}\n`);
      }
      if (url === "/api/ge/mcp-catalog/github-mcp") {
        return Response.json({ ...sampleServer, digest });
      }
      return Response.json({ detail: "Not found" }, { status: 404 });
    }),
  );

  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <McpSource slug="github-mcp" />
    </QueryClientProvider>,
  );

  await user.click(await screen.findByRole("button", { name: "Copy" }));
  expect(await screen.findByRole("button", { name: "Copied" })).toBeVisible();

  digest = "sha256:newdigest0002";
  await client.invalidateQueries({ queryKey: ["mcp-server"] });
  expect(await screen.findByText("github-mcp · sha256:newdigest0002")).toBeVisible();
  expect(await screen.findByRole("region", { name: "Preview README.md" })).toHaveTextContent(
    "content for sha256:newdigest0002",
  );
  expect(await screen.findByRole("button", { name: "Copy" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Copied" })).not.toBeInTheDocument();
});

it("does not show Reading source tree while server metadata is pending or failed", /** Verify tree loading copy stays hidden until metadata succeeds. */ async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(/** Keep server metadata failing so the disabled tree query never renders a loading spinner. */ async () =>
      Response.json({ detail: "Server missing" }, { status: 404 }),
    ),
  );
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <McpSource slug="missing-mcp" />
    </QueryClientProvider>,
  );

  expect(screen.queryByText("Reading source tree…")).not.toBeInTheDocument();
  expect(await screen.findByText("Server missing")).toBeVisible();
  expect(screen.queryByText("Reading source tree…")).not.toBeInTheDocument();
});

it("resets snippet copy confirmation and file selection when slug changes", /** Verify navigating between servers resets copiedSnippet, selected file, and pending clipboard writes. */ async () => {
  const user = userEvent.setup();
  let resolveSlowSnippet: (() => void) | undefined;
  let snippetCalls = 0;
  vi.spyOn(navigator.clipboard, "writeText").mockImplementation(
    /** Resolve first snippet copy immediately, then keep second snippet copy pending across slug navigation. */
    () => {
      snippetCalls += 1;
      if (snippetCalls === 1) return Promise.resolve();
      return new Promise<void>(/** Capture resolver for second snippet copy. */ (resolve) => {
        resolveSlowSnippet = resolve;
      });
    },
  );
  const secondDigest = "sha256:" + "b".repeat(64);
  const secondServer = {
    ...sampleServer,
    slug: "slack-mcp",
    name: "Slack",
    digest: secondDigest,
  };
  const secondTree = {
    ...sampleTree,
    repository: "slack-mcp",
    revision: secondDigest,
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(/** Serve two MCP servers sharing README.md and src/index.ts paths. */ async (url: string) => {
      if (url === "/api/ge/mcp-catalog/github-mcp/tree") return Response.json(sampleTree);
      if (url === "/api/ge/mcp-catalog/slack-mcp/tree") return Response.json(secondTree);
      if (url.startsWith("/api/ge/mcp-catalog/github-mcp/file?")) {
        const target = new URL(url, "http://localhost").searchParams.get("path");
        return new Response(target === "src/index.ts" ? "export const github = true;\n" : "# GitHub MCP\n");
      }
      if (url.startsWith("/api/ge/mcp-catalog/slack-mcp/file?")) {
        const target = new URL(url, "http://localhost").searchParams.get("path");
        return new Response(target === "src/index.ts" ? "export const slack = true;\n" : "# Slack MCP\n");
      }
      if (url === "/api/ge/mcp-catalog/github-mcp") return Response.json(sampleServer);
      if (url === "/api/ge/mcp-catalog/slack-mcp") return Response.json(secondServer);
      return Response.json({ detail: "Not found" }, { status: 404 });
    }),
  );

  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { rerender } = render(
    <QueryClientProvider client={client}>
      <McpSource slug="github-mcp" />
    </QueryClientProvider>,
  );

  await vi.waitFor(/** Wait for GitHub README preview to finish loading. */ () =>
    expect(screen.getByRole("region", { name: "Preview README.md" })).toHaveTextContent("# GitHub MCP"),
  );
  await user.click(screen.getByRole("button", { name: "Copy snippet" }));
  expect(await screen.findByRole("button", { name: "Copied snippet" })).toBeVisible();
  await user.click(screen.getByRole("button", { name: /src\s*\// }));
  await user.click(screen.getByRole("button", { name: /index\.ts/ }));
  await vi.waitFor(/** Wait for selected GitHub src/index.ts preview to finish loading. */ () =>
    expect(screen.getByRole("region", { name: "Preview src/index.ts" })).toHaveTextContent("export const github = true;"),
  );

  rerender(
    <QueryClientProvider client={client}>
      <McpSource slug="slack-mcp" />
    </QueryClientProvider>,
  );

  expect(await screen.findByRole("heading", { name: "Slack" })).toBeVisible();
  await vi.waitFor(/** Wait for Slack default README preview to load instead of stale src/index.ts. */ () =>
    expect(screen.getByRole("region", { name: "Preview README.md" })).toHaveTextContent("# Slack MCP"),
  );
  expect(screen.getByRole("button", { name: "Copy snippet" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Copied snippet" })).not.toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Copy snippet" }));
  rerender(
    <QueryClientProvider client={client}>
      <McpSource slug="github-mcp" />
    </QueryClientProvider>,
  );
  expect(await screen.findByRole("heading", { name: "GitHub" })).toBeVisible();
  await act(async () => {
    resolveSlowSnippet?.();
    await Promise.resolve();
  });
  expect(screen.getByRole("button", { name: "Copy snippet" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Copied snippet" })).not.toBeInTheDocument();
});

it("shows the HTTP 402 remedy inline for MCP archive downloads", /** Verify paid MCP archive 402 refusal stays on the page. */ async () => {
  const remedy =
    "The organization paying for this download has no prepaid credit left. Ask an owner to add credit in Settings → Usage, then retry.";
  vi.stubGlobal(
    "fetch",
    vi.fn(/** Serve MCP metadata/tree/file and refuse archive with HTTP 402. */ async (url: string) => {
      if (url === "/api/ge/mcp-catalog/github-mcp/archive") {
        return new Response(JSON.stringify({ detail: remedy }), { status: 402, headers: { "content-type": "application/json" } });
      }
      if (url === "/api/ge/mcp-catalog/github-mcp/tree") return Response.json(sampleTree);
      if (url.startsWith("/api/ge/mcp-catalog/github-mcp/file?")) return new Response("# GitHub MCP\n");
      return Response.json(sampleServer);
    }),
  );
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <McpSource slug="github-mcp" />
    </QueryClientProvider>,
  );

  await userEvent.click(await screen.findByRole("link", { name: "Download source" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(remedy);
});

it("does not bring back a raw file refusal when the reader returns to that file", /** Verify a refusal ends once another file is opened. */ async () => {
  const user = userEvent.setup();
  const remedy = "Ask an owner to add credit in Settings → Usage, then retry.";
  vi.stubGlobal(
    "fetch",
    vi.fn(/** Serve MCP metadata/tree/previews and refuse raw files with HTTP 402. */ async (url: string) => {
      if (url.includes("raw=true")) return Response.json({ detail: remedy }, { status: 402 });
      if (url === "/api/ge/mcp-catalog/github-mcp/tree") return Response.json(sampleTree);
      if (url.startsWith("/api/ge/mcp-catalog/github-mcp/file?")) return new Response("contents\n");
      return Response.json(sampleServer);
    }),
  );
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <McpSource slug="github-mcp" />
    </QueryClientProvider>,
  );
  await user.click(await screen.findByRole("link", { name: "Raw / download" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(remedy);

  await user.click(screen.getByRole("button", { name: /src\s*\// }));
  await user.click(screen.getByRole("button", { name: /index\.ts/ }));
  await screen.findByRole("region", { name: "Preview src/index.ts" });
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: /README\.md/ }));
  await screen.findByRole("region", { name: "Preview README.md" });
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});
