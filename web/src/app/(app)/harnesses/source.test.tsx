import { onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { loads, loadsSent, visitFresh } from "@/test/beacons";
import { appears } from "@/test/events";
import { markCases } from "@/test/mark-cases";
import { openWithRetainedFailure } from "@/test/retained-failure";
import { holdRequests } from "@/test/held-requests";
import { ZeroReadStartingContext } from "@/lib/zero-connection";
import { HarnessSource } from "./source";

const catalog = vi.hoisted(/** Share the upstream URL and pending state with hoisted catalog mocks. */ () => ({
  upstreamUrl: "javascript:alert(1)",
  origin: "benchmark_native" as "benchmark_native" | "harbor_native",
  revision: "d".repeat(40) as string | null,
  isPending: false,
  answer: "row" as "row" | "no row" | "failed",
  originalUnavailable: null as string | null,
  adapterUnavailable: null as string | null,
}));
beforeEach(/** Reset upstream metadata and catalog pending state before each test. */ () => {
  catalog.upstreamUrl = "javascript:alert(1)";
  catalog.origin = "benchmark_native";
  catalog.revision = "d".repeat(40);
  catalog.isPending = false;
  catalog.answer = "row";
  catalog.originalUnavailable = null;
  catalog.adapterUnavailable = null;
});

const viewer = vi.hoisted(/** The signed-in reader, which a test may switch. */ () => ({ userId: "owner" }));
beforeEach(/** Start each test as the owner. */ () => { viewer.userId = "owner"; });
vi.mock("@/lib/identity", /** Provide the authenticated source-reader identity. */ () => ({ useIdentity: /** Return the current reader for source requests. */ () => ({ identity: { userId: viewer.userId } }) }));
vi.mock("@/data/agent-catalog-hooks", /** Provide controlled catalog metadata for the source page. */ () => ({
  useAgentCatalog: /** Return the source entry with its current upstream fixture. */ () => (
    catalog.isPending
      ? { data: undefined, isPending: true, error: null }
      : catalog.answer === "failed" ? { data: undefined, isPending: false, error: new Error("Catalog unavailable") }
      : catalog.answer === "no row" ? { data: { items: [] }, isPending: false, error: null }
      : { isPending: false, error: null, data: { items: [{ id: "test", name: "Test harness", upstreamUrl: catalog.upstreamUrl,
          family: "Coding tools", origin: catalog.origin, description: "A retained integration description",
          status: "blocked", blockers: ["Provider credential required"], license: "MIT",
          upstreamRevision: catalog.revision, sourcePaths: ["integration/main.py"],
          benchmarkIds: ["example benchmark"], variants: ["fast-mode"], runtimeRequirements: ["Docker required"],
          evidence: ["https://example.com/validation", "docs/proof.md", "javascript:alert(1)"], docsPath: "docs/harness.md",
          originalUnavailable: catalog.originalUnavailable, adapterUnavailable: catalog.adapterUnavailable }] } }
  ),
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

it("draws the source views bold with an underline on the shown one", async () => {
  renderSource("github");
  expect(await screen.findByRole("button", { name: "Original source" })).toHaveClass("font-bold", "border-accent", "text-accent");
  expect(screen.getByRole("button", { name: "Harbor adapter" })).toHaveClass("font-bold", "border-transparent");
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

it("shows the HTTP 402 remedy inline for installed harness archives and raw downloads", /** Check paid archive and raw file 402 refusals stay visible on the page. */ async () => {
  const remedy =
    "The organization paying for this download has no prepaid credit left. Ask an owner to add credit in Settings → Usage, then retry.";
  vi.stubGlobal("fetch", vi.fn(/** Return tree and file preview OK, and 402 for archive/raw downloads. */ async (url: string) => {
    if (url.includes("/tree")) return Response.json({ kind: "harbor", repository: "Installed", revision: "sha256:abc", paths: ["src/main.py"], sizes: { "src/main.py": 10 }, entrypoints: ["src/main.py"], view: "original" });
    if (url.includes("/archive") || url.includes("raw=true")) {
      return new Response(JSON.stringify({ detail: remedy }), { status: 402, headers: { "content-type": "application/json" } });
    }
    return new Response("print(42)\n");
  }));
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="test" /></QueryClientProvider>);
  const archive = await screen.findByRole("link", { name: "Download installed source" });
  await userEvent.click(archive);
  expect(await screen.findByRole("alert")).toHaveTextContent(remedy);

  await userEvent.click(screen.getByRole("link", { name: "Raw / download" }));
  expect(await screen.findAllByRole("alert")).toHaveLength(2);
});

it("clears an archive refusal when the source view changes", /** Check one view's refusal never shows beside the other view. */ async () => {
  const remedy =
    "The organization paying for this download has no prepaid credit left. Ask an owner to add credit in Settings → Usage, then retry.";
  vi.stubGlobal("fetch", vi.fn(/** Serve both views and refuse every archive. */ async (url: string) => {
    if (url.includes("/archive")) return Response.json({ detail: remedy }, { status: 402 });
    if (!url.includes("/tree")) return new Response("print(42)\n");
    const adapter = url.includes("view=adapter");
    return Response.json({ kind: "harbor", repository: "Installed", revision: adapter ? "sha256:def" : "sha256:abc", paths: ["src/main.py"], sizes: { "src/main.py": 10 }, entrypoints: ["src/main.py"], view: adapter ? "adapter" : "original" });
  }));
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="test" /></QueryClientProvider>);
  await userEvent.click(await screen.findByRole("link", { name: "Download installed source" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(remedy);

  await userEvent.click(screen.getByRole("button", { name: "Harbor adapter" }));
  expect(await screen.findByRole("link", { name: "Download adapter source" })).toBeVisible();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Original source" }));
  expect(await screen.findByRole("link", { name: "Download installed source" })).toBeVisible();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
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

const NO_ORIGINAL = "Original implementation source is not available here. Original source is not cataloged here. The Harbor adapter is available.";
const NO_ADAPTER = "No Harbor adapter is available for this harness yet";

it("opens a harness whose original can't be browsed on its Harbor adapter, asking for no original", /** The catalog's reason picks the adapter, so no request 404s. */ async () => {
  catalog.originalUnavailable = NO_ORIGINAL;
  const views: (string | null)[] = [];
  vi.stubGlobal("fetch", vi.fn(/** Serve the adapter tree and file, recording each tree view asked for. */ async (url: string) => {
    const request = new URL(url, "http://localhost");
    if (!request.pathname.endsWith("/tree")) return new Response('print("adapter")\n');
    views.push(request.searchParams.get("view"));
    return Response.json({ kind: "harbor", repository: "Installed Harbor source", revision: "sha256:abc", paths: ["adapter.py"], sizes: {}, entrypoints: ["adapter.py"], view: "adapter" });
  }));
  const { container } = render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="test" /></QueryClientProvider>);
  await waitFor(/** Wait for the adapter source to render. */ () => expect(container.querySelector("code.harness-code")).toHaveTextContent('print("adapter")'));
  expect(screen.getByRole("button", { name: "Harbor adapter" })).toHaveAttribute("aria-pressed", "true");
  expect(views).toEqual(["adapter"]);
});

it.each([
  ["original", NO_ORIGINAL, "Original source"],
  ["adapter", NO_ADAPTER, "Harbor adapter"],
] as const)("shows why the %s view can't be browsed, muted and with no request", /** An unbrowsable view states its reason as status, never as a failure. */ async (view, reason, tab) => {
  catalog.originalUnavailable = NO_ORIGINAL;
  catalog.adapterUnavailable = NO_ADAPTER;
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="test" initialView={view} /></QueryClientProvider>);
  expect(await screen.findByText(reason)).toHaveClass("text-muted");
  expect(screen.getByRole("button", { name: tab })).toHaveAttribute("aria-pressed", "true");
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.queryByText("Reading source tree…")).not.toBeInTheDocument();
  expect(fetch).not.toHaveBeenCalled();
});

it.each([
  ["original", "originalUnavailable", NO_ORIGINAL, "Download harness source"],
  ["adapter", "adapterUnavailable", NO_ADAPTER, "Download adapter source"],
] as const)("drops the %s tree it showed once the catalog says that view can't be browsed", /** A live catalog change hides the cached tree, its links and its file. */ async (view, field, reason, download) => {
  const fetch = vi.fn(/** Serve one GitHub tree and its file. */ async (url: string) => url.includes("/tree")
    ? Response.json({ kind: "github", repository: "https://github.com/example/source", revision: "a".repeat(40), paths: ["src/main.py"], sizes: { "src/main.py": 10 }, entrypoints: ["src/main.py"], view })
    : new Response("print(42)\n"));
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The same page and query cache, rendered again after the catalog row changes. */
  const page = () => <QueryClientProvider client={client}><HarnessSource name="test" initialView={view} /></QueryClientProvider>;
  const { container, rerender } = render(page());
  await screen.findByText("print", { selector: "span.hljs-built_in" });
  const requests = fetch.mock.calls.length;
  catalog[field] = reason;
  rerender(page());
  expect(await screen.findByText(reason)).toHaveClass("text-muted");
  expect(container.querySelector("code.harness-code")).toBeNull();
  for (const name of [download, "Raw / download", "Upstream ↗"]) expect(screen.queryByRole("link", { name })).not.toBeInTheDocument();
  expect(fetch).toHaveBeenCalledTimes(requests);
});

it("stays on Original source when neither view can be browsed",/** With no browsable adapter there is nothing better to open. */ async () => {
  catalog.originalUnavailable = NO_ORIGINAL;
  catalog.adapterUnavailable = NO_ADAPTER;
  vi.stubGlobal("fetch", vi.fn());
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="test" /></QueryClientProvider>);
  expect(await screen.findByText(NO_ORIGINAL)).toBeVisible();
  expect(screen.getByRole("button", { name: "Original source" })).toHaveAttribute("aria-pressed", "true");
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
    .toEqual(["original", "adapter", "original"]);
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
    "Provider credential required", "MIT", "d".repeat(40), "integration/main.py", "fast-mode",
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

it("sends one page_load once the tree and selected file render, and not before", /** Verify page_load waits until both tree and selected file resolve. */ async () => {
  let resolveTree!: (value: Response) => void;
  let resolveFile!: (value: Response) => void;
  vi.stubGlobal("fetch", vi.fn(/** Hold tree and file promises until released. */ (url: string) =>
    url.includes("/tree")
      ? new Promise<Response>((resolve) => { resolveTree = resolve; })
      : new Promise<Response>((resolve) => { resolveFile = resolve; }),
  ));
  visitFresh("/harnesses/test");
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="test" /></QueryClientProvider>);
  expect(screen.getByText("Reading source tree…")).toBeVisible();
  expect(loads()).toEqual([]);
  await act(/** Resolve the source tree first while keeping file pending. */ async () => resolveTree(Response.json({
    kind: "github", repository: "https://github.com/example/source", revision: "a".repeat(40),
    paths: ["src/main.py"], sizes: { "src/main.py": 10 }, entrypoints: ["src/main.py"], view: "original",
  })));
  expect(await screen.findByText("Loading file…")).toBeVisible();
  expect(loads()).toEqual([]);
  await act(/** Resolve the selected file preview. */ async () => resolveFile(new Response("print(42)\n")));
  expect(await screen.findByText("print", { selector: "span.hljs-built_in" })).toBeVisible();
  await waitFor(/** Confirm the page_load beacon fired for /harnesses/test. */ () =>
    expect(loads()).toMatchObject([{ path: "/harnesses/test", view: null }]),
  );
});

it("sends one page_load on a private version once version metadata, tree, and file settle", /** Verify private HarnessSource routes emit page_load only after metadata, tree, and file load. */ async () => {
  let resolveVersion!: (value: Response) => void;
  let resolveTree!: (value: Response) => void;
  let resolveFile!: (value: Response) => void;
  vi.stubGlobal("fetch", vi.fn(/** Hold private version, tree, and file requests. */ (url: string) => {
    if (url.includes("/tree")) return new Promise<Response>((resolve) => { resolveTree = resolve; });
    if (url.includes("/file")) return new Promise<Response>((resolve) => { resolveFile = resolve; });
    return new Promise<Response>((resolve) => { resolveVersion = resolve; });
  }));
  visitFresh("/harnesses/versions/private-id");
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="private-id" privateVersion /></QueryClientProvider>);
  expect(loads()).toEqual([]);
  await act(/** Resolve tree while version metadata is still pending. */ async () => {
    resolveTree(Response.json({ kind: "private", repository: "Private upload", revision: "sha256:abc", paths: ["main.py"], sizes: { "main.py": 8 }, entrypoints: ["main.py"], view: "private" }));
  });
  expect(await screen.findByText("Loading file…")).toBeVisible();
  expect(loads()).toEqual([]);
  await act(/** Resolve file while version metadata remains pending. */ async () => {
    resolveFile(new Response("print(1)\n"));
  });
  expect(await screen.findByText("print", { selector: "span.hljs-built_in" })).toBeVisible();
  expect(loads()).toEqual([]);
  await act(/** Resolve version metadata. */ async () => {
    resolveVersion(Response.json({ version_id: "1b13b47f-d38e-4d3f-a88d-c935976449dc", name: "my-private", digest: "sha256:abc", parent: null, entrypoint: null, upstream_url: null, upstream_revision: null, created_at: "2026-10-14T12:00:00Z" }));
  });
  expect(await screen.findByRole("heading", { name: "my-private" })).toBeVisible();
  await waitFor(/** Confirm the page_load beacon fired for the private version path. */ () =>
    expect(loads()).toMatchObject([{ path: "/harnesses/versions/private-id", view: null }]),
  );
});

const ADAPTER_TREE = { kind: "harbor", repository: "Installed Harbor source", revision: "sha256:abc", paths: ["adapter.py"], sizes: { "adapter.py": 18 }, entrypoints: ["adapter.py"], view: "adapter" };
const EXTERNAL = "https://huggingface.co/datasets/example/source";

/** A one-file GitHub tree answering *view*, at *revision*. */
function githubTree(view: "original" | "adapter", revision = "a".repeat(40)) {
  return { kind: "github", repository: "https://github.com/example/source", revision, paths: ["src/main.py"], sizes: { "src/main.py": 10 }, entrypoints: ["src/main.py"], view };
}

/** Render the source page while this viewer's replica is starting (or not), with a catalog the test answers later. */
function openSource(props: Partial<Parameters<typeof HarnessSource>[0]> = {}, starting = true, client = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  const state = { starting };
  /** The page under the provider's real startup flag. */
  const page = () => <QueryClientProvider client={client}><ZeroReadStartingContext.Provider value={state.starting}><HarnessSource name="test" {...props} /></ZeroReadStartingContext.Provider></QueryClientProvider>;
  const view = render(page());
  /** The replica has started and the catalog answers with *row*'s fields. */
  const answerCatalog = (row: Partial<typeof catalog> = {}) => {
    Object.assign(catalog, row, { isPending: false });
    state.starting = false;
    view.rerender(page());
  };
  return { ...view, client, answerCatalog };
}

/** Check both controls and the description before and after a view is selected. */
function expectSourceView(view?: "original" | "adapter") {
  for (const [id, name] of [["original", "Original source"], ["adapter", "Harbor adapter"]] as const) {
    const button = screen.getByRole("button", { name });
    expect(button).toBeEnabled();
    expect(button).toHaveAttribute("aria-pressed", String(id === view));
    expect(button).toHaveClass(id === view ? "text-accent" : "text-muted");
  }
  if (!view) expect(screen.queryByText(/^(Original implementation from upstream|Installed Harbor implementation|Harbor integration source)\.$/)).toBeNull();
  else expect(screen.getByText(view === "original" ? "Original implementation from upstream." : "Harbor integration source.")).toBeVisible();
}

it("reads a bare address's default view at mount while the replica starts, and shows it only once the catalog names it", /** The early read overlaps the catalog and stays hidden until confirmed. */ async () => {
  catalog.isPending = true;
  const server = holdRequests();
  visitFresh("/harnesses/test");
  const page = openSource();
  expectSourceView();
  await server.sent(1); // The default read leaves at mount.
  expect(server.urls).toHaveLength(1);
  expect(server.urls[0]).toMatch(/\/harnesses\/test\/tree\?view=default$/);
  await server.answer("/tree", Response.json(ADAPTER_TREE));
  await server.answer("/file?view=adapter&revision=sha256%3Aabc&path=adapter.py", new Response('print("adapter")\n'));
  expect(page.container.querySelector("code.harness-code")).toBeNull();
  expect(screen.queryByText("Installed Harbor source", { exact: false })).not.toBeInTheDocument();
  expect(screen.getByText("Reading source tree…")).toBeVisible();
  expectSourceView();
  expect(loads()).toEqual([]);
  page.answerCatalog({ originalUnavailable: NO_ORIGINAL });
  await appears(/** The confirmed adapter source renders. */ () => page.container.querySelector("code.harness-code")?.textContent?.includes('print("adapter")'));
  expect(page.container.querySelector("code.harness-code")).toHaveTextContent('print("adapter")');
  expectSourceView("adapter");
  expect(window.location.search).toBe("");
  expect(server.urls).toHaveLength(2);
  await loadsSent(1); // One page_load once the confirmed file shows.
  expect(loads()).toHaveLength(1);
});

it.each(["original", "adapter"] as const)("selects %s as soon as the catalog answers, before the tree", /** A slow tree must not delay the catalog's selection. */ (view) => {
  catalog.isPending = true;
  const server = holdRequests();
  const page = openSource();
  page.answerCatalog({ originalUnavailable: view === "adapter" ? NO_ORIGINAL : null });
  expectSourceView(view);
  expect(server.urls).toEqual(["/api/ge/harnesses/test/tree?view=default"]);
});

it.each([
  ["original", "Original source", NO_ORIGINAL],
  ["adapter", "Harbor adapter", null],
] as const)("keeps an explicit %s link or pending choice over a different default", /** Both the address and a deliberate click beat the catalog. */ async (view, name, originalUnavailable) => {
  catalog.isPending = true;
  const server = holdRequests();
  visitFresh(`/harnesses/test?view=${view}`);
  const linked = openSource({ initialView: view });
  expectSourceView(view);
  expect(server.urls).toEqual([]);
  linked.answerCatalog({ originalUnavailable });
  expectSourceView(view);
  linked.unmount();

  catalog.isPending = true;
  visitFresh("/harnesses/test");
  const page = openSource();
  await userEvent.click(screen.getByRole("button", { name }));
  expectSourceView(view);
  expect(window.location.search).toBe(`?view=${view}`);
  page.answerCatalog({ originalUnavailable });
  expectSourceView(view);
  if (view === "original") expect(screen.getByText(NO_ORIGINAL)).toHaveClass("text-muted");
});

it.each(["original", "adapter"] as const)("withholds cached source until the catalog picks %s", /** A disabled tree may still have a file, links and a stale file read. */ async (view) => {
  catalog.isPending = true;
  const server = holdRequests();
  visitFresh("/harnesses/test");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const tree = githubTree("original");
  client.setQueryData(["harness-source", "owner", "test", "original", false, "", true], tree);
  const stale = view === "adapter";
  client.setQueryData(["harness-file", "owner", "test", "original", tree.revision, "src/main.py"], "print(41)\n", { updatedAt: stale ? 1 : Date.now() });
  const page = openSource({}, false, client);
  if (stale) await server.answer("/file?view=original", new Response("print(42)\n"));
  expect(server.urls).toEqual(stale ? [`/api/ge/harnesses/test/file?view=original&revision=${tree.revision}&path=src%2Fmain.py&raw=false`] : []);
  expect(loads()).toEqual([]);
  const pending = page.container.textContent;
  const links = screen.queryAllByRole("link").map((link) => link.textContent);
  page.answerCatalog({ originalUnavailable: view === "adapter" ? NO_ORIGINAL : null });
  if (view === "adapter") {
    await server.answer("/tree?view=adapter", Response.json(ADAPTER_TREE));
    await server.answer("/file?view=adapter", new Response("print(43)\n"));
  }
  await loadsSent(1);
  expectSourceView(view);
  expect(page.container.querySelector("code.harness-code")).toHaveTextContent(view === "adapter" ? "print(43)" : "print(41)");
  expect([server.trees().length, server.files().length, loads().length]).toEqual(stale ? [1, 2, 1] : [1, 0, 1]);
  expect(pending).not.toMatch(/print\(|github.com|Copy clone command/);
  expect(links).toEqual(["← Harnesses"]);
});

it("makes no second request when the catalog agrees while the default read is in flight", /** In-flight agreement adopts the early answer. */ async () => {
  catalog.isPending = true;
  const server = holdRequests();
  const page = openSource();
  await server.sent(1); // The default read leaves at mount.
  expect(server.urls).toHaveLength(1);
  page.answerCatalog();
  await act(/** Let the page react to the catalog. */ async () => undefined);
  expect(server.urls).toHaveLength(1);
  await server.answer("/tree", Response.json(githubTree("original")));
  await server.answer("/file?view=original", new Response("print(42)\n"));
  expect(await appears(() => screen.queryByText("print", { selector: "span.hljs-built_in" }))).toBeVisible();
  expect(server.urls).toHaveLength(2);
});

it("never shows a default the catalog contradicts, and reads the catalog's view instead", /** A mismatch leaves no trace of the early tree. */ async () => {
  catalog.isPending = true;
  const server = holdRequests();
  const shown: string[] = [];
  const observer = new MutationObserver(/** Record what the page showed at each change. */ () => shown.push(document.body.textContent ?? ""));
  observer.observe(document.body, { childList: true, subtree: true, characterData: true });
  visitFresh("/harnesses/test");
  const page = openSource();
  await server.answer("/tree", Response.json(ADAPTER_TREE));
  await server.answer("/file?view=adapter", new Response('print("adapter")\n'));
  page.answerCatalog();
  await server.answer("/tree?view=original", Response.json(githubTree("original")));
  await server.answer("/file?view=original", new Response("print(42)\n"));
  expect(await appears(() => screen.queryByText("print", { selector: "span.hljs-built_in" }))).toBeVisible();
  observer.disconnect();
  for (const text of ['print("adapter")', "Installed Harbor source", "Download adapter source"]) expect(shown.some((body) => body.includes(text))).toBe(false);
  expect([server.trees().length, server.files().length]).toEqual([2, 2]);
  await loadsSent(1); // One page_load, for the catalog's view.
  expect(loads()).toHaveLength(1);
});

it("skips the default's file once the catalog has ruled the default out", /** No obsolete file work after a contradiction. */ async () => {
  catalog.isPending = true;
  const server = holdRequests();
  const page = openSource();
  await server.sent(1); // The default read leaves at mount.
  expect(server.urls).toHaveLength(1);
  page.answerCatalog();
  await server.answer("/tree", Response.json(ADAPTER_TREE));
  await server.answer("/tree?view=original", Response.json(githubTree("original")));
  await server.answer("/file?view=original", new Response("print(42)\n"));
  expect(await appears(() => screen.queryByText("print", { selector: "span.hljs-built_in" }))).toBeVisible();
  expect(server.files()).toHaveLength(1);
});

it("skips the default's file once the reader has picked the other view", /** A tab click before the catalog rules the default out. */ async () => {
  catalog.isPending = true;
  const server = holdRequests();
  const page = openSource();
  await server.sent(1); // The default read leaves at mount.
  expect(server.urls).toHaveLength(1);
  await userEvent.click(screen.getByRole("button", { name: "Harbor adapter" }));
  await server.answer("/tree", Response.json(githubTree("original")));
  await act(/** Let the page react to the answer. */ async () => undefined);
  expect(server.files()).toEqual([]);
  page.answerCatalog();
  await server.answer("/tree?view=adapter", Response.json(ADAPTER_TREE));
  await server.answer("/file?view=adapter", new Response('print("adapter")\n'));
  await appears(/** The chosen adapter renders. */ () => page.container.querySelector("code.harness-code")?.textContent?.includes('print("adapter")'));
  expect(page.container.querySelector("code.harness-code")).toHaveTextContent('print("adapter")');
  expect([server.trees().length, server.files().length]).toEqual([2, 1]);
});

it("skips the default's file once the catalog says its view can't be browsed", /** No obsolete file work for an unbrowsable view. */ async () => {
  catalog.isPending = true;
  const server = holdRequests();
  const page = openSource();
  await server.sent(1); // The default read leaves at mount.
  expect(server.urls).toHaveLength(1);
  page.answerCatalog({ originalUnavailable: NO_ORIGINAL, adapterUnavailable: NO_ADAPTER });
  await server.answer("/tree", Response.json(githubTree("original")));
  expect(await appears(() => screen.queryByText(NO_ORIGINAL))).toHaveClass("text-muted");
  await act(/** Let the page react to the answer. */ async () => undefined);
  expect(server.urls).toHaveLength(1);
});

it("reads a Refresh pressed before the catalog from the API, not from the default", /** Refresh asks for the latest upstream, which the early read is not. */ async () => {
  catalog.isPending = true;
  const server = holdRequests();
  const page = openSource();
  await server.sent(1); // The default read leaves at mount.
  expect(server.urls).toHaveLength(1);
  await userEvent.click(screen.getByRole("button", { name: "Refresh upstream" }));
  await server.answer("/tree?view=default", Response.json(githubTree("original")));
  page.answerCatalog();
  await server.answer("refresh=true", Response.json(githubTree("original", "c".repeat(40))));
  await server.answer(`revision=${"c".repeat(40)}`, new Response("print(43)\n"));
  expect(await appears(() => screen.queryByText("cccccccccccc", { exact: false }))).toBeVisible();
  expect([server.trees().length, server.files().length]).toEqual([2, 1]);
});

it("reads a dropped default's view from the API when the reader opens it later", /** A dropped early tree and its file are never used. */ async () => {
  catalog.isPending = true;
  const server = holdRequests();
  const page = openSource();
  await server.sent(1); // The default read leaves at mount.
  expect(server.urls).toHaveLength(1);
  page.answerCatalog();
  await server.answer("/tree?view=default", Response.json(ADAPTER_TREE));
  await server.answer("/tree?view=original", Response.json(githubTree("original")));
  await server.answer("/file?view=original", new Response("print(42)\n"));
  expect(await appears(() => screen.queryByText("print", { selector: "span.hljs-built_in" }))).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "Harbor adapter" }));
  await server.answer("/tree?view=adapter", Response.json({ ...ADAPTER_TREE, revision: "sha256:def" }));
  await server.answer("/file?view=adapter&revision=sha256%3Adef", new Response('print("adapter")\n'));
  await appears(/** The adapter read from the API renders. */ () => page.container.querySelector("code.harness-code")?.textContent?.includes('print("adapter")'));
  expect(page.container.querySelector("code.harness-code")).toHaveTextContent('print("adapter")');
  expect([server.trees().length, server.files().length]).toEqual([3, 2]);
});

it("reads the adopted view's tree from the API once its cached copy is gone", /** The early tree is served once, never again. */ async () => {
  catalog.isPending = true;
  const server = holdRequests();
  const page = openSource();
  await server.answer("/tree", Response.json(githubTree("original")));
  await server.answer("/file", new Response("print(42)\n"));
  page.answerCatalog();
  expect(await appears(() => screen.queryByText("print", { selector: "span.hljs-built_in" }))).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "Harbor adapter" }));
  await server.answer("/tree?view=adapter", Response.json(ADAPTER_TREE));
  await server.answer("/file?view=adapter", new Response('print("adapter")\n'));
  page.client.removeQueries({ queryKey: ["harness-source", "owner", "test", "original"] });
  await userEvent.click(screen.getByRole("button", { name: "Original source" }));
  await server.answer("/tree?view=original", Response.json(githubTree("original")));
  expect(server.trees().filter((url) => url.includes("view=original"))).toHaveLength(1);
});

it.each([
  ["has a reason", { originalUnavailable: NO_ORIGINAL, adapterUnavailable: NO_ADAPTER }, NO_ORIGINAL],
  ["is hosted outside GitHub", { upstreamUrl: EXTERNAL, adapterUnavailable: NO_ADAPTER }, /In-app source browsing currently supports GitHub/],
] as const)("drops an early tree whose view the catalog says %s", /** Browsability must be confirmed too. */ async (_case, row, notice) => {
  catalog.isPending = true;
  const server = holdRequests();
  visitFresh("/harnesses/test");
  const page = openSource();
  await server.answer("/tree", Response.json(githubTree("original")));
  await server.answer("/file", new Response("print(42)\n"));
  page.answerCatalog(row);
  expect(await appears(() => screen.queryByText(notice))).toHaveClass("text-muted");
  await loadsSent(1); // The settled notice is the page's content.
  expect(loads()).toHaveLength(1);
  expect(page.container.querySelector("code.harness-code")).toBeNull();
  expect(screen.queryByRole("link", { name: "Download harness source" })).not.toBeInTheDocument();
  expect(server.urls).toHaveLength(2);
});

it.each([
  ["has a reason", "before that answer", { originalUnavailable: NO_ORIGINAL, adapterUnavailable: NO_ADAPTER }],
  ["has a reason", "after that answer", { originalUnavailable: NO_ORIGINAL, adapterUnavailable: NO_ADAPTER }],
  ["has a reason", "after the view opened", { originalUnavailable: NO_ORIGINAL, adapterUnavailable: NO_ADAPTER }],
  ["is hosted outside GitHub", "before that answer", { upstreamUrl: EXTERNAL, adapterUnavailable: NO_ADAPTER }],
  ["is hosted outside GitHub", "after that answer", { upstreamUrl: EXTERNAL, adapterUnavailable: NO_ADAPTER }],
  ["is hosted outside GitHub", "after the view opened", { upstreamUrl: EXTERNAL, adapterUnavailable: NO_ADAPTER }],
] as const)("reads the current tree when the live catalog opens a view it first said %s, with the default answered %s", /** The first catalog answer that rules the default out discards it for good. */ async (_case, early, row) => {
  catalog.isPending = true;
  const server = holdRequests();
  const shown: string[] = [];
  const observer = new MutationObserver(/** Record what the page showed at each change. */ () => shown.push(document.body.textContent ?? ""));
  observer.observe(document.body, { childList: true, subtree: true, characterData: true });
  const page = openSource();
  if (early === "before that answer") {
    await server.answer("/tree?view=default", Response.json(githubTree("original")));
    await server.answer("/file", new Response("print(41)\n"));
  }
  page.answerCatalog(row);
  if (early === "after that answer") await server.answer("/tree?view=default", Response.json(githubTree("original")));
  await act(/** Let the page react to the catalog. */ async () => undefined);
  page.answerCatalog({ upstreamUrl: "javascript:alert(1)", originalUnavailable: null });
  if (early === "after the view opened") await server.answer("/tree?view=default", Response.json(githubTree("original")));
  await server.answer("/tree?view=original", Response.json(githubTree("original", "b".repeat(40))));
  await server.answer(`revision=${"b".repeat(40)}`, new Response("print(42)\n"));
  expect(await appears(() => screen.queryByText("bbbbbbbbbbbb", { exact: false }))).toBeVisible();
  observer.disconnect();
  for (const text of ["aaaaaaaaaaaa", "print(41)"]) expect(shown.some((body) => body.includes(text))).toBe(false);
  expect(screen.getByRole("link", { name: "Download harness source" })).toHaveAttribute("href", expect.stringContaining("b".repeat(40)));
  expect([server.trees().length, server.files().length]).toEqual([2, early === "before that answer" ? 2 : 1]);
});

it.each(["failed", "no row"] as const)("drops the default when the catalog answers %s, reading the page's own tree as before", /** Only a row for this harness confirms. */ async (answer) => {
  catalog.isPending = true;
  const server = holdRequests();
  const page = openSource();
  await server.answer("/tree", Response.json(githubTree("original")));
  await server.answer("/file", new Response("print(41)\n"));
  page.answerCatalog({ answer });
  await server.answer("/tree?view=original", Response.json(githubTree("original", "b".repeat(40))));
  await server.answer(`revision=${"b".repeat(40)}`, new Response("print(42)\n"));
  expect(await appears(() => screen.queryByText("bbbbbbbbbbbb", { exact: false }))).toBeVisible();
  expect(document.body.textContent).not.toContain("print(41)");
  expect([server.trees().length, server.files().length]).toEqual([2, 2]);
});

it("shows nothing from a default with no source here, and reads nothing more", /** The reason answer stays invisible; the catalog's state shows. */ async () => {
  catalog.isPending = true;
  const server = holdRequests();
  visitFresh("/harnesses/test");
  const page = openSource();
  const reason = `In-app source browsing currently supports GitHub repositories and installed packages. Browse the upstream source at ${EXTERNAL}`;
  await server.answer("/tree", Response.json({ view: "original", unavailable: reason }));
  await act(/** Let the page react to the answer. */ async () => undefined);
  expect(screen.queryByText(reason)).not.toBeInTheDocument();
  page.answerCatalog({ upstreamUrl: EXTERNAL, originalUnavailable: reason, adapterUnavailable: NO_ADAPTER });
  expect(await appears(() => screen.queryByText(/Use Upstream to browse/))).toHaveClass("text-muted");
  await loadsSent(1); // The external notice is the page's content.
  expect(loads()).toHaveLength(1);
  expect(screen.queryByText(reason)).not.toBeInTheDocument();
  expect(server.urls).toHaveLength(1);
});

it.each([500, 422])("hides a default read that failed with %i and reads the catalog's view", /** An early failure is never shown. */ async (status) => {
  catalog.isPending = true;
  const server = holdRequests();
  const page = openSource();
  await server.answer("/tree", Response.json({ detail: "Not this way" }, { status }));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  page.answerCatalog();
  await server.answer("/tree?view=original", Response.json(githubTree("original")));
  await server.answer("/file?view=original", new Response("print(42)\n"));
  expect(await appears(() => screen.queryByText("print", { selector: "span.hljs-built_in" }))).toBeVisible();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect([server.trees().length, server.files().length]).toEqual([2, 1]);
});

it("reads the file again when the default's file read failed, and shows that answer", /** The page's own file read owns the refusal. */ async () => {
  catalog.isPending = true;
  const server = holdRequests();
  const page = openSource();
  await server.answer("/tree", Response.json(githubTree("original")));
  await server.answer("/file", Response.json({ detail: "File is binary; download its archive" }, { status: 422 }));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  page.answerCatalog();
  await server.answer("/file", Response.json({ detail: "File is binary; download its archive" }, { status: 422 }));
  expect(await appears(() => screen.queryByRole("alert"))).toHaveTextContent("File is binary");
  expect([server.trees().length, server.files().length]).toEqual([1, 2]);
});

it("holds the picked view's tree until the default tree settles, then reads it", /** Select the adapter while the initial tree read is pending. */ async () => {
  catalog.isPending = true;
  const server = holdRequests();
  const page = openSource();
  await server.sent(1); // The default read leaves at mount.
  expect(server.urls).toHaveLength(1);
  page.answerCatalog();
  await userEvent.click(screen.getByRole("button", { name: "Harbor adapter" }));
  expect(server.trees()).toHaveLength(1);
  await server.answer("/tree", Response.json(githubTree("original")));
  await server.answer("/tree?view=adapter", Response.json(ADAPTER_TREE));
  await server.answer("/file?view=adapter", new Response('print("adapter")\n'));
  await appears(/** The picked adapter renders. */ () => page.container.querySelector("code.harness-code")?.textContent?.includes('print("adapter")'));
  expect(page.container.querySelector("code.harness-code")).toHaveTextContent('print("adapter")');
  expect([server.trees().length, server.files().length]).toEqual([2, 1]);
});

it("starts the picked view's tree without waiting for the default's file, and its file after it", /** The tree can load while the initial file read is pending. */ async () => {
  catalog.isPending = true;
  const server = holdRequests();
  const page = openSource();
  await server.answer("/tree", Response.json(githubTree("original")));
  await server.sent(2); // The default's file is on its way.
  expect(server.files()).toHaveLength(1);
  await userEvent.click(screen.getByRole("button", { name: "Harbor adapter" }));
  page.answerCatalog();
  await server.answer("/tree?view=adapter", Response.json(ADAPTER_TREE));
  expect(await appears(() => screen.queryByText("Installed Harbor source", { exact: false }))).toBeVisible();
  await act(/** Let the page react to the tree. */ async () => undefined);
  expect(server.files()).toHaveLength(1);
  await server.answer("/file?view=original", new Response("print(42)\n"));
  await server.answer("/file?view=adapter", new Response('print("adapter")\n'));
  await appears(/** The picked adapter renders. */ () => page.container.querySelector("code.harness-code")?.textContent?.includes('print("adapter")'));
  expect(page.container.querySelector("code.harness-code")).toHaveTextContent('print("adapter")');
  expect(document.body.textContent).not.toContain("print(42)");
});

it.each([
  ["a connected replica (a soft visit)", {}, false, true],
  ["a catalog that has answered", {}, true, false],
  ["an explicit view", { initialView: "original" as const }, true, true],
  ["a deep-linked revision", { initialRevision: "b".repeat(40) }, true, true],
  ["a deep-linked file", { initialPath: "src/main.py" }, true, true],
] as const)("reads no default with %s", /** Every other open reads as before. */ async (_case, props, starting, pending) => {
  catalog.isPending = pending;
  const server = holdRequests();
  const page = openSource(props, starting);
  if (pending) {
    await act(/** Let the page mount its reads. */ async () => undefined);
    expect(server.urls).toEqual([]);
    page.answerCatalog();
  }
  await server.answer("/tree?view=original", Response.json(githubTree("original", "b".repeat(40))));
  await server.answer("/file", new Response("print(42)\n"));
  expect(await appears(() => screen.queryByText("print", { selector: "span.hljs-built_in" }))).toBeVisible();
  expect(server.urls.some((url) => url.includes("view=default"))).toBe(false);
  expect([server.trees().length, server.files().length]).toEqual([1, 1]);
});

it("reads no default for an explicit view the catalog can't browse", /** An unbrowsable view keeps asking nothing. */ async () => {
  catalog.isPending = true;
  const server = holdRequests();
  const page = openSource({ initialView: "adapter" });
  await act(/** Let the page mount its reads. */ async () => undefined);
  page.answerCatalog({ originalUnavailable: NO_ORIGINAL, adapterUnavailable: NO_ADAPTER });
  expect(await appears(() => screen.queryByText(NO_ADAPTER))).toHaveClass("text-muted");
  expect(server.urls).toEqual([]);
});

it("reads no default for a private version", /** Private versions keep their own reads. */ async () => {
  catalog.isPending = true;
  const server = holdRequests();
  openSource({ privateVersion: true });
  await act(/** Let the page mount its reads. */ async () => undefined);
  expect(server.urls.some((url) => url.includes("view=default"))).toBe(false);
});

it("cancels the default read when the page closes", /** Leaving aborts the early request. */ async () => {
  catalog.isPending = true;
  const server = holdRequests();
  const page = openSource();
  await server.sent(1); // The default read leaves at mount.
  expect(server.held).toHaveLength(1);
  page.unmount();
  expect(server.held[0]!.signal?.aborted).toBe(true);
});

it("keeps Refresh, refetch and view switches on the page's own reads after adopting the default", /** The adopted tree is an ordinary cached read. */ async () => {
  catalog.isPending = true;
  const server = holdRequests();
  const page = openSource();
  await server.answer("/tree", Response.json(githubTree("original")));
  await server.answer("/file", new Response("print(42)\n"));
  page.answerCatalog();
  expect(await appears(() => screen.queryByText("print", { selector: "span.hljs-built_in" }))).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "Harbor adapter" }));
  await server.answer("/tree?view=adapter", Response.json(ADAPTER_TREE));
  await server.answer("/file?view=adapter", new Response('print("adapter")\n'));
  await userEvent.click(screen.getByRole("button", { name: "Original source" }));
  await server.answer("/file?view=original", new Response("print(42)\n"));
  expect(await appears(() => screen.queryByText("print", { selector: "span.hljs-built_in" }))).toBeVisible();
  // The cached tree shows while the unnamed revision is revalidated.
  await server.answer("/tree?view=original", Response.json(githubTree("original")));
  expect([server.trees().length, server.files().length]).toEqual([3, 3]);
  await userEvent.click(screen.getByRole("button", { name: "Refresh upstream" }));
  await server.answer("refresh=true", Response.json(githubTree("original", "c".repeat(40))));
  await server.answer(`revision=${"c".repeat(40)}`, new Response("print(43)\n"));
  await userEvent.click(screen.getByRole("button", { name: "Refresh upstream" }));
  await server.answer("refresh=true", Response.json(githubTree("original", "c".repeat(40))));
  expect(server.trees().filter((url) => url.includes("refresh=true"))).toHaveLength(2);
  expect(server.urls.filter((url) => url.includes("view=default"))).toHaveLength(1);
});

it("keeps the adopted tree to its own reader", /** Another reader on the same client reads its own tree. */ async () => {
  catalog.isPending = true;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const server = holdRequests();
  const first = openSource({}, true, client);
  await server.answer("/tree", Response.json(githubTree("original")));
  await server.answer("/file", new Response("print(42)\n"));
  first.answerCatalog();
  expect(await appears(() => screen.queryByText("print", { selector: "span.hljs-built_in" }))).toBeVisible();
  first.unmount();
  viewer.userId = "other";
  openSource({}, false, client);
  await server.answer("/tree?view=original", Response.json(githubTree("original")));
  expect(server.trees()).toHaveLength(2);
});

/** How each row of the shared mark table puts the harness source view in its state. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "default read before the catalog": async () => {
    catalog.isPending = true;
    const server = holdRequests();
    openSource();
    await server.answer("/tree", Response.json(ADAPTER_TREE));
    await server.answer("/file", new Response('print("adapter")\n'));
    expect(screen.getByText("Reading source tree…")).toBeVisible();
  },
  "default read the catalog confirms": async () => {
    catalog.isPending = true;
    const server = holdRequests();
    const page = openSource();
    await server.answer("/tree", Response.json(ADAPTER_TREE));
    await server.answer("/file", new Response('print("adapter")\n'));
    page.answerCatalog({ originalUnavailable: NO_ORIGINAL });
    await appears(/** The confirmed adapter source renders. */ () => document.querySelector("code.harness-code")?.textContent?.includes('print("adapter")'));
  expect(document.querySelector("code.harness-code")).toHaveTextContent('print("adapter")');
  },
  "catalog pending": async () => {
    catalog.isPending = true;
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(() => undefined)));
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="test" /></QueryClientProvider>);
    expect(screen.getByText("Reading source tree…")).toBeVisible();
  },
  "tree pending": async () => {
    vi.stubGlobal("fetch", vi.fn(/** Keep tree loading pending. */ () => new Promise<Response>(() => undefined)));
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="test" /></QueryClientProvider>);
    expect(screen.getByText("Reading source tree…")).toBeVisible();
  },
  "tree read failed": async () => {
    vi.stubGlobal("fetch", vi.fn(/** Return HTTP 404 for an unavailable original tree. */ async () =>
      Response.json({ detail: "Original source unavailable" }, { status: 404 }),
    ));
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="test" /></QueryClientProvider>);
    await screen.findByRole("alert");
  },
  "file pending": async () => {
    vi.stubGlobal("fetch", vi.fn(/** Serve tree immediately and keep file pending. */ (url: string) =>
      url.includes("/tree")
        ? Promise.resolve(Response.json({ kind: "github", repository: "https://github.com/example/source", revision: "a".repeat(40), paths: ["src/main.py"], sizes: { "src/main.py": 10 }, entrypoints: ["src/main.py"], view: "original" }))
        : new Promise<Response>(() => undefined),
    ));
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="test" /></QueryClientProvider>);
    await screen.findByText("Loading file…");
  },
  "file read failed": async () => {
    renderSource("github", 422);
    await screen.findByRole("alert");
  },
  "empty tree": async () => {
    vi.stubGlobal("fetch", vi.fn(/** Serve an empty source tree. */ async () =>
      Response.json({ kind: "github", repository: "https://github.com/example/source", revision: "a".repeat(40), paths: [], sizes: {}, entrypoints: [], view: "original" }),
    ));
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="test" /></QueryClientProvider>);
    await screen.findByText("0–0 of 0 files");
  },
  "tree and file read": async () => {
    renderSource("github");
    await screen.findByText("print", { selector: "span.hljs-built_in" });
  },
  "tree cached with a retained failure": async () => {
    let treeCalls = 0;
    vi.stubGlobal("fetch", vi.fn(/** Serve tree on first call, fail tree refresh, and keep serving file preview. */ async (url: string) => {
      if (url.includes("/tree")) {
        treeCalls += 1;
        return treeCalls === 1
          ? Response.json({ kind: "github", repository: "https://github.com/example/source", revision: "a".repeat(40), paths: ["src/main.py"], sizes: { "src/main.py": 10 }, entrypoints: ["src/main.py"], view: "original" })
          : Response.json({ detail: "Refresh failed" }, { status: 500 });
      }
      return new Response("print(42)\n");
    }));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    await openWithRetainedFailure({
      ui: <QueryClientProvider client={client}><HarnessSource name="test" /></QueryClientProvider>,
      client,
      key: ["harness-source", "owner", "test", "original", false, ""],
      url: "/harnesses/test",
      loaded: () => screen.findByText("print", { selector: "span.hljs-built_in" }),
      failed: () => screen.findByRole("alert"),
    });
  },
  "external-only original source": async () => {
    catalog.upstreamUrl = "https://huggingface.co/datasets/example/source";
    vi.stubGlobal("fetch", vi.fn());
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="test" /></QueryClientProvider>);
    await screen.findByText(/In-app source browsing currently supports GitHub/);
  },
  "view with no source here": async () => {
    catalog.originalUnavailable = NO_ORIGINAL;
    catalog.adapterUnavailable = NO_ADAPTER;
    vi.stubGlobal("fetch", vi.fn());
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="test" /></QueryClientProvider>);
    await screen.findByText(NO_ORIGINAL);
  },
  "private version metadata pending": async () => {
    vi.stubGlobal("fetch", vi.fn(/** Serve tree and file while holding version metadata pending. */ (url: string) => {
      if (url.includes("/tree")) return Promise.resolve(Response.json({ kind: "private", repository: "Private upload", revision: "sha256:abc", paths: ["main.py"], sizes: { "main.py": 8 }, entrypoints: ["main.py"], view: "private" }));
      if (url.includes("/file")) return Promise.resolve(new Response("print(1)\n"));
      return new Promise<Response>(() => undefined);
    }));
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="private-id" privateVersion /></QueryClientProvider>);
    await screen.findByText("print", { selector: "span.hljs-built_in" });
  },
  "private version metadata failed": async () => {
    vi.stubGlobal("fetch", vi.fn(/** Serve tree and file while failing version metadata. */ async (url: string) => {
      if (url.includes("/tree")) return Response.json({ kind: "private", repository: "Private upload", revision: "sha256:abc", paths: ["main.py"], sizes: { "main.py": 8 }, entrypoints: ["main.py"], view: "private" });
      if (url.includes("/file")) return new Response("print(1)\n");
      return Response.json({ detail: "Version not found" }, { status: 404 });
    }));
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="private-id" privateVersion /></QueryClientProvider>);
    await screen.findByRole("alert");
  },
  "private version tree and file read": async () => {
    vi.stubGlobal("fetch", vi.fn(/** Serve private version metadata, tree, and file. */ async (url: string) => {
      if (url.includes("/tree")) return Response.json({ kind: "private", repository: "Private upload", revision: "sha256:abc", paths: ["main.py"], sizes: { "main.py": 8 }, entrypoints: ["main.py"], view: "private" });
      if (url.includes("/file")) return new Response("print(1)\n");
      return Response.json({ version_id: "1b13b47f-d38e-4d3f-a88d-c935976449dc", name: "private", digest: "sha256:abc", parent: null, entrypoint: null, upstream_url: null, upstream_revision: null, created_at: "2026-10-14T12:00:00Z" });
    }));
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="private-id" privateVersion /></QueryClientProvider>);
    await screen.findByText("print", { selector: "span.hljs-built_in" });
  },
};

it("has an arrangement for every harnesses-source row of the mark table", /** Keep test cases aligned with mark-cases.ts. */ () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("harnesses-source").map((row) => row.state).sort());
});

it.each(markCases("harnesses-source"))("sends $marks page_load with $state", /** Assert each source state sends the expected page_load count. */ async ({ state, marks }) => {
  visitFresh(state.startsWith("private version") ? "/harnesses/versions/private-id" : "/harnesses/test");
  await MARK_STATES[state]!();
  if (marks) await waitFor(/** Wait for expected page_load beacons. */ () => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});

it("opens the reviewed GitHub commit after refreshing the original", /** The recorded revision remains reachable after a refresh. */ async () => {
  catalog.upstreamUrl = "https://github.com/example/source";
  const requests: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (!url.includes("/tree")) return new Response("print(42)\n");
    requests.push(url);
    const revision = new URL(url, "http://localhost").searchParams.get("revision");
    return Response.json(githubTree("original", revision ?? "a".repeat(40)));
  }));
  visitFresh("/harnesses/test");
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="test" /></QueryClientProvider>);
  await screen.findByRole("button", { name: "Refresh upstream" });
  await userEvent.click(screen.getByRole("button", { name: "Refresh upstream" }));
  await userEvent.click(screen.getByText("Integration details"));
  await userEvent.click(screen.getByRole("link", { name: "d".repeat(40) }));
  await waitFor(() => expect(requests.some((url) => url.includes(`revision=${"d".repeat(40)}`))).toBe(true));
  expect(screen.queryByText(/Latest upstream preview/)).not.toBeInTheDocument();
});

it.each([
  ["benchmark_native", "https://github.com/example/source", "d".repeat(40), true],
  ["harbor_native", "https://github.com/example/source", "d".repeat(40), false],
  ["benchmark_native", "https://huggingface.co/example/source", "d".repeat(40), false],
  ["benchmark_native", "https://github.com/example/source", null, false],
] as const)("offers the reviewed link only for a pinned GitHub benchmark: %s %s", /** The metadata pin is not always an upstream commit. */ async (origin, upstreamUrl, revision, linked) => {
  Object.assign(catalog, { origin, upstreamUrl, revision });
  renderSource("github");
  await userEvent.click(screen.getByText("Integration details"));
  const link = screen.queryByRole("link", { name: "d".repeat(40) });
  if (linked) expect(link).toHaveAttribute("href", `?view=original&revision=${"d".repeat(40)}`);
  else expect(link).not.toBeInTheDocument();
});

it("returns to the reviewed original from the adapter and after another refresh", /** Repeated selection clears tab and refresh state. */ async () => {
  catalog.upstreamUrl = "https://github.com/example/source";
  const requests: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (!url.includes("/tree")) return new Response("print(42)\n");
    requests.push(url);
    const query = new URL(url, "http://localhost").searchParams;
    if (query.get("view") === "adapter") return Response.json(ADAPTER_TREE);
    return Response.json(githubTree("original", query.get("revision") ?? "a".repeat(40)));
  }));
  visitFresh("/harnesses/test");
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="test" /></QueryClientProvider>);
  await screen.findByRole("button", { name: "Harbor adapter" });
  await userEvent.click(screen.getByRole("button", { name: "Harbor adapter" }));
  await userEvent.click(screen.getByText("Integration details"));
  await userEvent.click(screen.getByRole("link", { name: "d".repeat(40) }));
  await waitFor(() => expect(requests.some((url) => url.includes(`revision=${"d".repeat(40)}`))).toBe(true));
  expect(screen.getByRole("button", { name: "Original source" })).toHaveAttribute("aria-pressed", "true");
  await userEvent.click(screen.getByRole("button", { name: "Refresh upstream" }));
  await waitFor(() => expect(requests.some((url) => url.includes("refresh=true"))).toBe(true));
  await userEvent.click(screen.getByRole("link", { name: "d".repeat(40) }));
  await waitFor(() => expect(screen.getByText(/dddddddddddd/, { selector: "span" })).toBeVisible());
});

it.each([false, true])("revalidates unnamed trees on revisit and keeps named trees cached (named=%s)", /** The shared query client keeps immutable revisions but rechecks HEAD. */ async (named) => {
  let trees = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (!url.includes("/tree")) return new Response("print(42)\n");
    trees += 1;
    return Response.json(githubTree("original", named ? "d".repeat(40) : (trees === 1 ? "a" : "c").repeat(40)));
  }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const props = named ? { initialView: "original" as const, initialRevision: "d".repeat(40) } : {};
  const first = openSource(props, false, client);
  await screen.findByText(named ? /dddddddddddd/ : /aaaaaaaaaaaa/, { selector: "span" });
  first.unmount();
  openSource(props, false, client);
  if (named) {
    await screen.findByText(/dddddddddddd/, { selector: "span" });
    expect(trees).toBe(1);
  } else {
    await screen.findByText(/cccccccccccc/);
    expect(trees).toBe(2);
  }
});

it("does not adopt an early default tree after selecting a reviewed revision", /** An in-flight early HEAD must not replace the selected commit. */ async () => {
  catalog.isPending = true;
  catalog.upstreamUrl = "https://github.com/example/source";
  const server = holdRequests();
  const page = openSource();
  await server.sent(1);
  page.answerCatalog();
  await userEvent.click(screen.getByText("Integration details"));
  await userEvent.click(screen.getByRole("link", { name: "d".repeat(40) }));
  await waitFor(() => expect(server.trees().some((url) => url.includes(`revision=${"d".repeat(40)}`))).toBe(true));
  await server.answer("view=default", Response.json(githubTree("original")));
  await server.answer(`revision=${"d".repeat(40)}`, Response.json(githubTree("original", "d".repeat(40))));
  await server.answer(`revision=${"d".repeat(40)}&path=`, new Response('print("reviewed")\n'));
  expect(await screen.findByText(/dddddddddddd/, { selector: "span" })).toBeVisible();
  await waitFor(() => expect(page.container.querySelector("code.harness-code")).toHaveTextContent('print("reviewed")'));
});

it("opens a reviewed file while the early default file is still pending", /** An obsolete preview must not hold the reviewed commit's file. */ async () => {
  catalog.isPending = true;
  catalog.upstreamUrl = "https://github.com/example/source";
  const server = holdRequests();
  const page = openSource();
  await server.answer("view=default", Response.json(githubTree("original")));
  await server.sent(2);
  page.answerCatalog();
  await userEvent.click(screen.getByText("Integration details"));
  await userEvent.click(screen.getByRole("link", { name: "d".repeat(40) }));
  await server.answer(`revision=${"d".repeat(40)}`, Response.json(githubTree("original", "d".repeat(40))));
  await waitFor(() => expect(server.files().some((url) => url.includes(`revision=${"d".repeat(40)}`))).toBe(true));
  await server.answer(`revision=${"d".repeat(40)}&path=`, new Response('print("reviewed")\n'));
  await waitFor(() => expect(page.container.querySelector("code.harness-code")).toHaveTextContent('print("reviewed")'));
});

it("keeps a file selection on its displayed revision while a HEAD refresh is pending", /** The URL and displayed tree must remain the same immutable source. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const previous = githubTree("original", "a".repeat(40));
  client.setQueryData(["harness-source", "owner", "test", "original", false, "", true], previous);
  let resolveHead!: (response: Response) => void;
  vi.stubGlobal("fetch", vi.fn((url: string) => {
    if (!url.includes("/tree")) return Promise.resolve(new Response("print(42)\n"));
    if (url.includes("revision=")) return Promise.resolve(Response.json(previous));
    return new Promise<Response>((resolve) => { resolveHead = resolve; });
  }));
  visitFresh("/harnesses/test");
  const page = openSource({}, false, client);
  await waitFor(() => expect(resolveHead).toBeDefined());
  await userEvent.click(screen.getByTitle("src/main.py"));
  expect(window.location.search).toContain(`revision=${"a".repeat(40)}`);
  await act(async () => resolveHead(Response.json(githubTree("original", "b".repeat(40)))));
  await waitFor(() => expect(client.isFetching({ queryKey: ["harness-source"] })).toBe(0));
  expect(page.container.textContent).not.toContain("bbbbbbbbbbbb");
  expect(window.location.search).toContain(`revision=${"a".repeat(40)}`);
});

it.each(["success", "denied"])("clears %s copy feedback when selecting the reviewed revision again", /** The new source must not inherit another revision's clipboard status. */ async (result) => {
  const user = userEvent.setup();
  const writeText = vi.spyOn(navigator.clipboard, "writeText");
  if (result === "success") writeText.mockResolvedValue(undefined);
  else writeText.mockRejectedValue(new Error("Clipboard access denied"));
  catalog.upstreamUrl = "https://github.com/example/source";
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (!url.includes("/tree")) return new Response('print("source")\n');
    const query = new URL(url, "http://localhost").searchParams;
    return Response.json(githubTree("original", query.get("revision") ?? "a".repeat(40)));
  }));
  visitFresh(`/harnesses/test?view=original&revision=${"d".repeat(40)}`);
  openSource({ initialView: "original", initialRevision: "d".repeat(40) }, false);
  await user.click(await screen.findByRole("button", { name: "Refresh upstream" }));
  await user.click(await screen.findByRole("button", { name: "Copy" }));
  if (result === "success") expect(screen.getAllByRole("button", { name: "Copied" }).length).toBeGreaterThan(0);
  else expect(await screen.findByRole("alert")).toHaveTextContent("Could not copy");
  await user.click(screen.getByText("Integration details"));
  await user.click(screen.getByRole("link", { name: "d".repeat(40) }));
  expect(screen.queryAllByRole("button", { name: "Copied" })).toHaveLength(0);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});


it("keeps a selected file revision after reconnect", /** Reconnection must not replace the tree named by the file URL. */ async () => {
  onlineManager.setOnline(true);
  let unnamedReads = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (!url.includes("/tree")) return new Response("print(42)\n");
    const revision = new URL(url, "http://localhost").searchParams.get("revision");
    if (revision) return Response.json(githubTree("original", revision));
    unnamedReads += 1;
    return Response.json(githubTree("original", (unnamedReads === 1 ? "a" : "b").repeat(40)));
  }));
  visitFresh("/harnesses/test");
  const page = openSource({}, false);
  await screen.findByText(/aaaaaaaaaaaa/, { selector: "span" });
  await userEvent.click(screen.getByTitle("src/main.py"));
  await waitFor(() => expect(page.client.isFetching({ queryKey: ["harness-source"] })).toBe(0));
  await act(async () => { onlineManager.setOnline(false); onlineManager.setOnline(true); });
  await waitFor(() => expect(page.client.isFetching({ queryKey: ["harness-source"] })).toBe(0));
  expect(page.container.textContent).not.toContain("bbbbbbbbbbbb");
  expect(window.location.search).toContain(`revision=${"a".repeat(40)}`);
});
