import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { HarnessSource } from "./source";

const catalog = vi.hoisted(/** Share the upstream URL with hoisted catalog mocks. */ () => ({
  upstreamUrl: "javascript:alert(1)", upstreamRevision: "reviewed-commit",
  originalUnavailable: undefined as string | null | undefined,
  adapterUnavailable: undefined as string | null | undefined,
  pending: false, error: null as Error | null, retry: vi.fn(), canRetry: false,
}));
beforeEach(/** Reset upstream metadata before each test. */ () => {
  catalog.upstreamUrl = "javascript:alert(1)";
  catalog.upstreamRevision = "reviewed-commit";
  catalog.originalUnavailable = undefined; catalog.adapterUnavailable = undefined;
  catalog.pending = false; catalog.error = null; catalog.retry.mockReset(); catalog.canRetry = false;
});

vi.mock("@/lib/identity", /** Provide the authenticated source-reader identity. */ () => ({ useIdentity: /** Return the owner identity for source requests. */ () => ({ identity: { userId: "owner" } }) }));
vi.mock("@/data/agent-catalog-hooks", /** Provide controlled catalog metadata for the source page. */ () => ({
  useAgentCatalog: /** Return the source entry with its current upstream fixture. */ () => ({ isPending: catalog.pending, error: catalog.error, canRetry: catalog.canRetry, refetch: catalog.retry, data: catalog.pending ? undefined : { items: [{ id: "test", name: "Test harness", upstreamUrl: catalog.upstreamUrl,
    family: "Coding tools", origin: "benchmark_native", description: "A retained integration description",
    status: "blocked", blockers: ["Provider credential required"], license: "MIT",
    originalUnavailable: catalog.originalUnavailable, adapterUnavailable: catalog.adapterUnavailable,
    upstreamRevision: catalog.upstreamRevision, sourcePaths: ["integration/main.py"],
    benchmarkIds: ["example benchmark"], variants: ["fast-mode"], runtimeRequirements: ["Docker required"],
    evidence: ["https://example.com/validation", "docs/proof.md", "javascript:alert(1)"], docsPath: "docs/harness.md" }] } }),
}));
afterEach(/** Restore global fetch after each test. */ () => vi.unstubAllGlobals());

/** Render the actual source client against a controlled HTTP boundary. */
function renderSource(kind: "github" | "harbor", fileStatus = 200, fileContent = "print(42)\n") {
  vi.stubGlobal("fetch", vi.fn(/** Serve tree metadata and file bytes or preview refusal. */ async (url: string) => {
    if (url.includes("/tree")) return Response.json({ kind, repository: kind === "github" ? "https://github.com/example/source" : "Renamed installed source", revision: kind === "github" ? "a".repeat(40) : "sha256:abc", paths: ["src/main.py"], sizes: { "src/main.py": new TextEncoder().encode(fileContent).length }, entrypoints: ["src/main.py"], view: "original" });
    return fileStatus === 200 ? new Response(fileContent) : Response.json({ detail: "File is binary; download its archive" }, { status: fileStatus });
  }));
  return render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="test" /></QueryClientProvider>);
}

it("owns its scroll container because the app shell clips overflow", /** Verify the page root scrolls inside the clipped shell. */ async () => {
  const { container } = renderSource("github");
  await screen.findByText("print", { selector: "span.hljs-built_in" });
  expect(container.firstElementChild).toHaveClass("h-full", "overflow-y-auto");
});

it("renders original Python with revision-bound downloads", /** Verify Python highlighting and exact-revision downloads. */ async () => {
  renderSource("github");
  expect(await screen.findByText("print", { selector: "span.hljs-built_in" })).toBeVisible();
  expect(screen.getByRole("link", { name: "Download harness source" })).toHaveAttribute("href", `https://github.com/example/source/archive/${"a".repeat(40)}.tar.gz`);
  expect(screen.getByRole("link", { name: "Raw / download" })).toHaveAttribute("href", expect.stringContaining("path=src%2Fmain.py"));
});

it("uses the source kind despite a renamed label and hides unsafe links", /** Check source kind controls installed downloads and hides unsafe links. */ async () => {
  renderSource("harbor");
  expect(await screen.findByRole("link", { name: "Download installed source" })).toHaveAttribute("href", "/api/ge/harnesses/test/archive?view=original&revision=sha256%3Aabc");
  expect(screen.queryByRole("link", { name: "Upstream ↗" })).not.toBeInTheDocument();
});

it("shows a refused file while keeping its archive downloadable", /** Check preview refusal preserves full-source downloads. */ async () => {
  renderSource("github", 422);
  expect(await screen.findByRole("alert")).toHaveTextContent("File is binary");
  expect(screen.getByRole("link", { name: "Download harness source" })).toBeVisible();
});


it("does not offer Harbor as an unavailable original project", /** Check unavailable originals never masquerade as Harbor. */ async () => {
  catalog.upstreamUrl = "https://github.com/example/harbor";
  vi.stubGlobal("fetch", vi.fn(/** Return the missing-original response. */ async () => Response.json({ detail: "Original source unavailable" }, { status: 404 })));
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="test" /></QueryClientProvider>);
  expect(await screen.findByRole("alert")).toHaveTextContent("Original source unavailable");
  expect(screen.queryByRole("link", { name: "Upstream ↗" })).not.toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "Fork" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Copy clone command" })).not.toBeInTheDocument();
});

it("reports clipboard denial and lets the user retry copying", /** Verify visible clipboard denial and successful retry. */ async () => {
  const user = userEvent.setup();
  const writeText = vi.spyOn(navigator.clipboard, "writeText")
    .mockRejectedValueOnce(new Error("Clipboard access denied"))
    .mockResolvedValueOnce(undefined);
  renderSource("github");
  await user.click(await screen.findByRole("button", { name: "Copy" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not copy. Try again or use Raw / download.");
  expect(screen.queryByRole("button", { name: "Copied" })).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Copy" }));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.getAllByRole("button", { name: "Copied" })).toHaveLength(2);
  expect(writeText).toHaveBeenNthCalledWith(1, "print(42)\n");
  expect(writeText).toHaveBeenNthCalledWith(2, "print(42)\n");
});


it("offers external source browsing without GitHub-only controls or requests", /** Check external providers retain safe links without GitHub fetches. */ async () => {
  catalog.upstreamUrl = "https://huggingface.co/datasets/example/source";
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="test" /></QueryClientProvider>);
  expect(await screen.findByText(/In-app source browsing currently supports GitHub/)).toBeVisible();
  expect(screen.getByRole("link", { name: "Upstream ↗" })).toHaveAttribute("href", catalog.upstreamUrl);
  expect(screen.queryByRole("link", { name: "Fork" })).not.toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "Download harness source" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Refresh upstream" })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Harbor adapter" })).toBeVisible();
  expect(fetch).not.toHaveBeenCalled();
});

it("shows a recoverable error for malformed source metadata", /** Check malformed source metadata becomes a recoverable error. */ async () => {
  vi.stubGlobal("fetch", vi.fn(/** Return malformed tree paths for validation. */ async () => Response.json({ paths: null })));
  render(
    <QueryClientProvider client={new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })}>
      <HarnessSource name="test" />
    </QueryClientProvider>,
  );
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Harness response was invalid. Reload and try again.",
  );
  expect(
    screen.queryByRole("link", { name: "Download harness source" }),
  ).not.toBeInTheDocument();
});

it("switches between original source and Harbor adapter with their own revisions", /** Verify each source view retains its content and immutable downloads. */ async () => {
  const user = userEvent.setup();
  const originalRevision = "a".repeat(40);
  const adapterRevision = `sha256:${"b".repeat(64)}`;
  const requests: URL[] = [];
  vi.stubGlobal("fetch", vi.fn(/** Serve distinct metadata and file bytes for each source view. */ async (url: string) => {
    const request = new URL(url, "http://localhost");
    requests.push(request);
    const adapter = request.searchParams.get("view") === "adapter";
    const path = adapter ? "adapter/wrapper.py" : "src/main.py";
    const content = adapter ? 'print("adapter")\n' : 'print("original")\n';
    if (request.pathname.endsWith("/tree")) {
      return Response.json({
        kind: adapter ? "harbor" : "github",
        repository: adapter ? "Installed Harbor source" : "https://github.com/example/source",
        revision: adapter ? adapterRevision : originalRevision,
        paths: [path],
        sizes: { [path]: content.length },
        entrypoints: [path],
        view: adapter ? "adapter" : "original",
      });
    }
    return new Response(content);
  }));
  const { container } = render(
    <QueryClientProvider client={new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })}>
      <HarnessSource name="test" />
    </QueryClientProvider>,
  );
  await waitFor(/** Wait for the original implementation to render. */ () => expect(container.querySelector("code.harness-code"))
    .toHaveTextContent('print("original")'));
  const originalDownload = `https://github.com/example/source/archive/${originalRevision}.tar.gz`;
  expect(screen.getByRole("link", { name: "Download harness source" }))
    .toHaveAttribute("href", originalDownload);

  await user.click(screen.getByRole("button", { name: "Harbor adapter" }));
  await waitFor(/** Wait for the adapter implementation to render. */ () => expect(container.querySelector("code.harness-code"))
    .toHaveTextContent('print("adapter")'));
  expect(screen.getByRole("button", { name: "Harbor adapter" }))
    .toHaveAttribute("aria-pressed", "true");
  expect(screen.getByRole("link", { name: "Download adapter source" }))
    .toHaveAttribute("href", `/api/ge/harnesses/test/archive?${new URLSearchParams({
      view: "adapter", revision: adapterRevision,
    })}`);
  expect(screen.getByRole("link", { name: "Raw / download" }))
    .toHaveAttribute("href", `/api/ge/harnesses/test/file?${new URLSearchParams({
      view: "adapter", revision: adapterRevision, path: "adapter/wrapper.py", raw: "true",
    })}`);
  expect(screen.queryByRole("link", { name: "Download harness source" }))
    .not.toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Original source" }));
  await waitFor(/** Wait for the original implementation to return. */ () => expect(container.querySelector("code.harness-code"))
    .toHaveTextContent('print("original")'));
  expect(screen.getByRole("button", { name: "Original source" }))
    .toHaveAttribute("aria-pressed", "true");
  expect(screen.getByRole("link", { name: "Download harness source" }))
    .toHaveAttribute("href", originalDownload);
  expect(screen.getByRole("link", { name: "Raw / download" }))
    .toHaveAttribute("href", `/api/ge/harnesses/test/file?${new URLSearchParams({
      view: "original", revision: originalRevision, path: "src/main.py", raw: "true",
    })}`);
  expect(screen.queryByRole("link", { name: "Download adapter source" }))
    .not.toBeInTheDocument();
  expect(requests.filter(/** Select recorded tree requests for view assertions. */ (url) => url.pathname.endsWith("/tree"))
    .map(/** Extract each tree request view. */ (url) => url.searchParams.get("view")))
    .toEqual(["original", "adapter"]);
  expect(requests.filter(/** Select recorded file requests for revision assertions. */ (url) => url.pathname.endsWith("/file"))
    .map(/** Extract file query parameters for comparison. */ (url) => Object.fromEntries(url.searchParams)))
    .toEqual(expect.arrayContaining([
      { view: "original", revision: originalRevision, path: "src/main.py", raw: "false" },
      { view: "adapter", revision: adapterRevision, path: "adapter/wrapper.py", raw: "false" },
    ]));
});

it("bounds large source trees while search and paging retain every file", /** Verify bounded pages and search retain access to all source paths. */ async () => {
  const user = userEvent.setup();
  const paths = Array.from({ length: 1200 }, /** Generate distinct paths spanning browser pages. */ (_, index) => `file-${String(index).padStart(4, "0")}.py`);
  vi.stubGlobal("fetch", vi.fn(/** Serve the large inventory and its file preview. */ async (url: string) => url.includes("/tree")
    ? Response.json({ kind: "github", repository: "https://github.com/example/source", revision: "a".repeat(40), paths, sizes: {}, entrypoints: [paths[0]], view: "original" })
    : new Response("print(1)")));
  const { container } = render(
    <QueryClientProvider client={new QueryClient()}><HarnessSource name="test" /></QueryClientProvider>,
  );
  await screen.findByRole("button", { name: /file-0000.py/ });
  expect(container.querySelectorAll("tbody tr").length).toBeLessThanOrEqual(500);
  expect(screen.getByText("1–500 of 1200 files")).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Next files" }));
  expect(screen.getByRole("button", { name: /file-0500.py/ })).toBeVisible();
  await user.type(screen.getByRole("searchbox", { name: "Search source paths" }), "1199");
  expect(screen.getByRole("button", { name: /file-1199.py/ })).toBeVisible();
  expect(screen.getByText("1–1 of 1 matches · 1200 files total")).toBeVisible();
  expect(screen.getByRole("link", { name: "Download harness source" })).toBeVisible();
});

it("makes private raw files downloadable even when preview is refused", /** Check refused private previews retain attachment downloads. */ async () => {
  vi.stubGlobal("fetch", vi.fn(/** Serve private metadata while refusing binary preview. */ async (url: string) => {
    if (url.includes("/tree")) return Response.json({ kind: "private", repository: "Private upload", revision: "sha256:abc", paths: ["data.bin"], sizes: { "data.bin": 3 }, entrypoints: [], view: "private" });
    if (url.includes("/file")) return Response.json({ detail: "File is binary" }, { status: 422 });
    return Response.json({ version_id: "1b13b47f-d38e-4d3f-a88d-c935976449dc", name: "private", digest: "sha256:abc", parent: null, entrypoint: null, upstream_url: null, upstream_revision: null, created_at: "2026-10-14T12:00:00Z" });
  }));
  render(<QueryClientProvider client={new QueryClient()}><HarnessSource name="private-id" privateVersion /></QueryClientProvider>);
  expect(await screen.findByRole("alert")).toHaveTextContent("File is binary");
  expect(screen.getByRole("link", { name: "Raw / download" })).toHaveAttribute(
    "href", "/api/ge/harnesses/versions/private-id/file?path=data.bin&raw=true",
  );
  expect(screen.queryByText("Integration details")).not.toBeInTheDocument();
});

it("opens a deep-linked file on its page at the requested revision", /** Verify deep links select the requested file and revision. */ async () => {
  const revision = "c".repeat(40);
  const selected = "src/nested/selected.py";
  const paths = [...Array.from({ length: 600 }, /** Place enough files before the deep link to require a later page. */ (_, index) => `file-${index}.py`), selected];
  const requests: URL[] = [];
  vi.stubGlobal("fetch", vi.fn(/** Record query parameters while serving selected source. */ async (url: string) => {
    const parsed = new URL(url, "http://localhost");
    requests.push(parsed);
    if (parsed.pathname.endsWith("/tree")) return Response.json({
      kind: "github", repository: "https://github.com/example/source", revision,
      paths, sizes: {}, entrypoints: [paths[0]], view: "original",
    });
    return new Response("print('selected')");
  }));
  render(<QueryClientProvider client={new QueryClient()}>
    <HarnessSource name="test" initialPath={selected} initialRevision={revision} />
  </QueryClientProvider>);
  expect(await screen.findByRole("button", { name: /selected.py/ }))
    .toHaveAttribute("aria-current", "true");
  expect(screen.getByTitle("src")).toHaveAttribute("aria-expanded", "true");
  expect(screen.getByTitle("src/nested")).toHaveAttribute("aria-expanded", "true");
  expect(screen.getByText("501–601 of 601 files")).toBeVisible();
  await waitFor(/** Wait for the selected file request to start. */ () => expect(requests.filter(/** Select recorded source-file requests. */ (url) => url.pathname.endsWith("/file")))
    .toHaveLength(1));
  expect(Object.fromEntries(requests[0].searchParams)).toEqual({
    view: "original", refresh: "false", revision,
  });
  expect(Object.fromEntries(requests[1].searchParams)).toEqual({
    view: "original", revision, path: selected, raw: "false",
  });
  expect(screen.getByRole("link", { name: "Download harness source" }))
    .toHaveAttribute("href", `https://github.com/example/source/archive/${revision}.tar.gz`);
});

it("keeps deeply nested paths selectable without constructing an unbounded tree", /** Check extreme nesting falls back to selectable full paths. */ async () => {
  const path = `${"d/".repeat(2100)}main.py`;
  vi.stubGlobal("fetch", vi.fn(/** Serve an unusually deep path without upstream access. */ async (url: string) => url.includes("/tree")
    ? Response.json({ kind: "github", repository: "https://github.com/example/source", revision: "a".repeat(40), paths: [path], sizes: {}, entrypoints: [path], view: "original" })
    : new Response("print(1)")));
  const { container } = render(<QueryClientProvider client={new QueryClient()}>
    <HarnessSource name="test" />
  </QueryClientProvider>);
  expect(await screen.findByText("Showing full paths because this page has deeply nested folders."))
    .toBeVisible();
  expect(screen.getByTitle(path)).toHaveAttribute("aria-current", "true");
  expect(container.querySelectorAll("button").length).toBeLessThan(20);
});

it("cancels an abandoned tree request when switching views and loads the next view", /** Verify view switching cancels the old tree and loads its replacement. */ async () => {
  const user = userEvent.setup();
  const aborted = vi.fn();
  const fetcher = vi.fn(/** Hold the original tree while serving adapter source. */ (url: string, init?: RequestInit): Promise<Response> => {
    const request = new URL(url, "http://localhost");
    if (request.pathname.endsWith("/tree") && request.searchParams.get("view") === "original") {
      return new Promise(/** Keep the original response pending until cancellation. */ (_resolve, reject) => {
        init?.signal?.addEventListener("abort", /** Record cancellation and reject the abandoned tree response. */ () => {
          aborted();
          reject(new DOMException("Cancelled", "AbortError"));
        }, { once: true });
      });
    }
    if (request.pathname.endsWith("/tree")) return Promise.resolve(Response.json({
      kind: "harbor", repository: "Installed Harbor source", revision: "sha256:abc",
      paths: ["adapter.py"], sizes: {}, entrypoints: ["adapter.py"], view: "adapter",
    }));
    return Promise.resolve(new Response('print("adapter loaded")'));
  });
  vi.stubGlobal("fetch", fetcher);
  const { container } = render(<QueryClientProvider client={new QueryClient()}>
    <HarnessSource name="test" />
  </QueryClientProvider>);
  await waitFor(/** Wait for the pending original tree request to start. */ () => expect(fetcher).toHaveBeenCalledOnce());
  await user.click(screen.getByRole("button", { name: "Harbor adapter" }));
  await waitFor(/** Wait for the original request to receive cancellation. */ () => expect(aborted).toHaveBeenCalledOnce());
  await waitFor(/** Wait for replacement adapter content to render. */ () => expect(container.querySelector("code.harness-code"))
    .toHaveTextContent('print("adapter loaded")'));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("cancels pending private tree and version requests on unmount", /** Verify unmount cancels both private metadata requests. */ async () => {
  const aborted: string[] = [];
  const fetcher = vi.fn(/** Keep private metadata requests pending until cancellation. */ (url: string, init?: RequestInit): Promise<Response> =>
    new Promise(/** Attach cancellation handling to the pending metadata response. */ (_resolve, reject) => {
      init?.signal?.addEventListener("abort", /** Record the cancelled endpoint and reject its response. */ () => {
        aborted.push(new URL(url, "http://localhost").pathname);
        reject(new DOMException("Cancelled", "AbortError"));
      }, { once: true });
    }));
  vi.stubGlobal("fetch", fetcher);
  const { unmount } = render(<QueryClientProvider client={new QueryClient()}>
    <HarnessSource name="private-id" privateVersion />
  </QueryClientProvider>);
  await waitFor(/** Wait for both private metadata requests to start. */ () => expect(fetcher).toHaveBeenCalledTimes(2));
  unmount();
  expect(aborted.sort()).toEqual([
    "/api/ge/harnesses/versions/private-id",
    "/api/ge/harnesses/versions/private-id/tree",
  ]);
});

it("retains integration metadata in collapsed secondary details", /** Check retained catalog fields stay secondary and evidence links remain safe. */ async () => {
  const user = userEvent.setup();
  catalog.upstreamUrl = "https://github.com/example/source";
  renderSource("github");
  expect(await screen.findByText("print", { selector: "span.hljs-built_in" })).toBeVisible();
  const summary = screen.getByText("Integration details");
  const details = summary.closest("details");
  expect(details).not.toHaveAttribute("open");
  expect(screen.getByText("Docker required")).not.toBeVisible();
  expect(screen.getByRole("link", { name: "Download harness source" })).toBeVisible();
  await user.click(summary);
  for (const value of [
    "Integration status", "Blocked", "Coding tools", "Benchmark-native", "A retained integration description",
    "Provider credential required", "MIT", "reviewed-commit", "integration/main.py", "fast-mode",
    "Docker required", "docs/proof.md", "docs/harness.md", "javascript:alert(1)",
  ]) {
    const field = screen.getByText(value);
    expect(field).toBeVisible();
    expect(details).toContainElement(field);
  }
  expect(screen.getByRole("link", { name: "example benchmark" })).toHaveAttribute(
    "href", "/benchmarks?q=example%20benchmark",
  );
  expect(screen.getByRole("link", { name: "https://example.com/validation" })).toHaveAttribute(
    "href", "https://example.com/validation",
  );
  expect(screen.queryByRole("link", { name: "javascript:alert(1)" })).not.toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "docs/proof.md" })).not.toBeInTheDocument();
});


it("preserves full file actions when the source preview is character-limited",
  /** Keep complete file bytes available through copying and revision-bound downloads. */
  async () => {
    const user = userEvent.setup();
    const writeText = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined);
    const content = "a".repeat(100_001) + "hidden tail";
    const { container } = renderSource("github", 200, content);
    expect(await screen.findByRole("status")).toHaveTextContent("10,000 characters");
    expect(container.querySelector("code")?.textContent).toHaveLength(10_000);
    expect(container.querySelector("code")?.textContent).toBe(content.slice(0, 10_000));
    await user.click(screen.getByRole("button", { name: "Copy" }));
    expect(writeText).toHaveBeenCalledWith(content);
    expect(screen.getByRole("link", { name: "Raw / download" })).toHaveAttribute(
      "href", `/api/ge/harnesses/test/file?view=original&revision=${"a".repeat(40)}&path=src%2Fmain.py&raw=true`,
    );
    expect(screen.getByRole("link", { name: "Download harness source" })).toHaveAttribute(
      "href", `https://github.com/example/source/archive/${"a".repeat(40)}.tar.gz`,
    );
  },
);


it("defaults to an available adapter without requesting the unavailable original", /** Wait for source metadata before choosing a browsable default. */ async () => {
  catalog.originalUnavailable = "Original implementation is not available";
  const requests: URL[] = [];
  vi.stubGlobal("fetch", vi.fn(/** Serve only the available adapter source. */ async (url: string) => {
    const request = new URL(url, "http://localhost");
    requests.push(request);
    if (request.pathname.endsWith("/tree")) return Response.json({
      kind: "ge", repository: "ge-package", revision: "sha256:adapter",
      paths: ["adapter.py"], sizes: {}, entrypoints: ["adapter.py"], view: "adapter",
    });
    return new Response("adapter bytes");
  }));
  render(<QueryClientProvider client={new QueryClient()}><HarnessSource name="test" /></QueryClientProvider>);
  expect(await screen.findByRole("link", { name: "Download adapter source" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Harbor adapter" })).toHaveAttribute("aria-pressed", "true");
  expect(requests.every(/** Reject any request for the unavailable original. */ (request) => request.searchParams.get("view") === "adapter")).toBe(true);
});


/** Record immutable source requests while serving distinct source views. */
function sourceRequests() {
  const requests: URL[] = [];
  vi.stubGlobal("fetch", vi.fn(/** Serve tree provenance and preview bytes without network access. */ async (url: string) => {
    const request = new URL(url, "http://localhost");
    requests.push(request);
    const adapter = request.searchParams.get("view") === "adapter";
    if (request.pathname.endsWith("/tree")) return Response.json({
      kind: adapter ? "ge" : "github",
      repository: adapter ? "ge-package" : catalog.upstreamUrl,
      revision: request.searchParams.get("revision") ?? "a".repeat(40),
      paths: ["main.py", "selected.py"], sizes: {}, entrypoints: ["main.py"],
      view: adapter ? "adapter" : "original",
    });
    return new Response(`print("${catalog.upstreamUrl}")`);
  }));
  return requests;
}

it("waits for metadata before requesting its available source default", /** Prevent a premature Original request while catalog metadata is pending. */ async () => {
  catalog.pending = true;
  const requests = sourceRequests();
  const client = new QueryClient();
  const page = <QueryClientProvider client={client}><HarnessSource name="test" /></QueryClientProvider>;
  const { rerender } = render(page);
  expect(screen.getByText("Reading source tree…")).toBeVisible();
  expect(requests).toEqual([]);
  catalog.pending = false;
  catalog.originalUnavailable = "Original implementation is unavailable";
  rerender(<QueryClientProvider client={client}><HarnessSource name="test" /></QueryClientProvider>);
  await screen.findByRole("link", { name: "Download adapter source" });
  expect(requests[0].searchParams.get("view")).toBe("adapter");
});

it.each(["original", "adapter"] as const)("keeps explicit unavailable %s muted until the user selects another view", /** Explicit URL selection wins over automatic availability selection. */ async (initialView) => {
  const user = userEvent.setup();
  const other = initialView === "original" ? "adapter" : "original";
  catalog.upstreamUrl = "https://github.com/example/source";
  catalog[initialView === "original" ? "originalUnavailable" : "adapterUnavailable"] = "This source view is unavailable";
  const requests = sourceRequests();
  render(<QueryClientProvider client={new QueryClient()}><HarnessSource name="test" initialView={initialView} /></QueryClientProvider>);
  expect(screen.getByText("This source view is unavailable")).toHaveClass("text-muted");
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.queryByText("Reading source tree…")).not.toBeInTheDocument();
  expect(requests).toEqual([]);
  await user.click(screen.getByRole("button", { name: other === "adapter" ? "Harbor adapter" : "Original source" }));
  await screen.findByRole("link", { name: other === "adapter" ? "Download adapter source" : "Download harness source" });
  expect(requests[0].searchParams.get("view")).toBe(other);
  await user.click(screen.getByRole("button", { name: initialView === "original" ? "Original source" : "Harbor adapter" }));
  expect(screen.getByText("This source view is unavailable")).toBeVisible();
  expect(screen.queryByRole("link", { name: /Download .* source/ })).not.toBeInTheDocument();
  expect(requests.filter(/** Inspect only requested tree views. */ (request) => request.pathname.endsWith("/tree"))).toHaveLength(1);
});

it.each(["https://github.com/example/source", "https://huggingface.co/datasets/example/source"])("keeps both unavailable views on muted Original for %s", /** Two unavailable source views never issue an impossible tree request. */ (upstreamUrl) => {
  catalog.upstreamUrl = upstreamUrl;
  catalog.originalUnavailable = "Original unavailable";
  catalog.adapterUnavailable = "Adapter unavailable";
  const fetcher = vi.fn();
  vi.stubGlobal("fetch", fetcher);
  render(<QueryClientProvider client={new QueryClient()}><HarnessSource name="test" /></QueryClientProvider>);
  expect(screen.getByRole("button", { name: "Original source" })).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByText("Original unavailable")).toHaveClass("text-muted");
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.queryByText("Reading source tree…")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Refresh upstream" })).not.toBeInTheDocument();
  expect(fetcher).not.toHaveBeenCalled();
  if (upstreamUrl.includes("huggingface")) expect(screen.getByRole("link", { name: "Upstream ↗" })).toHaveAttribute("href", upstreamUrl);
});

it("clears a deep-link revision and path when switching away and back", /** Returning to Original loads its current source after an explicit tab switch. */ async () => {
  const user = userEvent.setup();
  catalog.upstreamUrl = "https://github.com/example/source";
  const requests = sourceRequests();
  render(<QueryClientProvider client={new QueryClient()}><HarnessSource name="test" initialView="original" initialRevision={"c".repeat(40)} initialPath="selected.py" /></QueryClientProvider>);
  expect(await screen.findByRole("button", { name: /selected.py/ })).toHaveAttribute("aria-current", "true");
  await user.click(screen.getByRole("button", { name: "Harbor adapter" }));
  await screen.findByRole("link", { name: "Download adapter source" });
  await user.click(screen.getByRole("button", { name: "Original source" }));
  await screen.findByRole("link", { name: "Download harness source" });
  expect(screen.getByRole("button", { name: /main.py/ })).toHaveAttribute("aria-current", "true");
  expect(requests.filter(/** Read revision selection on each tab's tree request. */ (request) => request.pathname.endsWith("/tree")).map(/** Extract immutable revision overrides. */ (request) => request.searchParams.get("revision"))).toEqual(["c".repeat(40), null, null]);
});

it.each(["upstreamUrl", "upstreamRevision"] as const)("reloads tree and file bytes when live %s changes", /** Source metadata changes invalidate both tree and file reads even at the same displayed commit. */ async (field) => {
  catalog.upstreamUrl = "https://github.com/example/first";
  const requests = sourceRequests();
  const client = new QueryClient();
  const { rerender } = render(<QueryClientProvider client={client}><HarnessSource name="test" /></QueryClientProvider>);
  await waitFor(/** Wait for initial source bytes before changing live metadata. */ () => expect(requests.filter(/** Count file reads. */ (request) => request.pathname.endsWith("/file"))).toHaveLength(1));
  catalog[field] = field === "upstreamUrl" ? "https://github.com/example/replacement" : "updated-pin";
  rerender(<QueryClientProvider client={client}><HarnessSource name="test" /></QueryClientProvider>);
  await waitFor(/** Wait for fresh bytes after the changed source tree. */ () => expect(requests.filter(/** Count file reads. */ (request) => request.pathname.endsWith("/file"))).toHaveLength(2));
  expect(requests.filter(/** Count metadata-driven tree reads. */ (request) => request.pathname.endsWith("/tree"))).toHaveLength(2);
  expect(screen.getByRole("link", { name: "Upstream ↗" })).toHaveAttribute("href", catalog.upstreamUrl);
});

it("shows catalog read errors with retry while leaving source requests disabled", /** A real catalog failure remains a warning rather than an unavailable-source note. */ async () => {
  const user = userEvent.setup();
  catalog.error = new Error("Harness catalog unavailable");
  catalog.canRetry = true;
  const fetcher = vi.fn();
  vi.stubGlobal("fetch", fetcher);
  render(<QueryClientProvider client={new QueryClient()}><HarnessSource name="test" /></QueryClientProvider>);
  expect(screen.getByRole("alert")).toHaveTextContent("Harness catalog unavailable");
  expect(screen.getByRole("alert")).toHaveClass("text-warn");
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(catalog.retry).toHaveBeenCalledOnce();
  expect(fetcher).not.toHaveBeenCalled();
});

it("preserves Original for an old revision link without an explicit view", /** A saved revision retains its original lane instead of becoming an adapter revision. */ () => {
  catalog.originalUnavailable = "Original unavailable";
  const requests = sourceRequests();
  render(<QueryClientProvider client={new QueryClient()}><HarnessSource name="test" initialRevision={"c".repeat(40)} initialPath="selected.py" /></QueryClientProvider>);
  expect(screen.getByRole("button", { name: "Original source" })).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByText("Original unavailable")).toHaveClass("text-muted");
  expect(requests).toEqual([]);
});


it("hides catalog Retry when the shared hook disallows a fallback read", /** Revoked or pending catalog state cannot trigger REST through Retry. */ () => {
  catalog.error = new Error("Catalog access unavailable");
  const requests = sourceRequests();
  render(<QueryClientProvider client={new QueryClient()}><HarnessSource name="test" /></QueryClientProvider>);
  expect(screen.getByRole("alert")).toHaveTextContent("Catalog access unavailable");
  expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
  expect(requests).toEqual([]);
});
