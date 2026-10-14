import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { HarnessSource } from "./source";

const catalog = vi.hoisted(() => ({ upstreamUrl: "javascript:alert(1)" }));
beforeEach(() => { catalog.upstreamUrl = "javascript:alert(1)"; });

vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: "owner" } }) }));
vi.mock("@/data/agent-catalog-hooks", () => ({
  useAgentCatalog: () => ({ data: { items: [{ id: "test", name: "Test harness", upstreamUrl: catalog.upstreamUrl, blockers: [], license: "MIT" }] } }),
}));
afterEach(() => vi.unstubAllGlobals());

/** Render the actual source client against a controlled HTTP boundary. */
function renderSource(kind: "github" | "harbor", fileStatus = 200) {
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.includes("/tree")) return Response.json({ kind, repository: kind === "github" ? "https://github.com/example/source" : "Renamed installed source", revision: kind === "github" ? "a".repeat(40) : "sha256:abc", paths: ["src/main.py"], sizes: { "src/main.py": 10 }, entrypoints: ["src/main.py"], view: "original" });
    return fileStatus === 200 ? new Response("print(42)\n") : Response.json({ detail: "File is binary; download its archive" }, { status: fileStatus });
  }));
  return render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="test" /></QueryClientProvider>);
}

it("renders original Python with revision-bound downloads", async () => {
  renderSource("github");
  expect(await screen.findByText("print", { selector: "span.hljs-built_in" })).toBeVisible();
  expect(screen.getByRole("link", { name: "Download harness source" })).toHaveAttribute("href", `https://github.com/example/source/archive/${"a".repeat(40)}.tar.gz`);
  expect(screen.getByRole("link", { name: "Raw / download" })).toHaveAttribute("href", expect.stringContaining("path=src%2Fmain.py"));
});

it("uses the source kind despite a renamed label and hides unsafe links", async () => {
  renderSource("harbor");
  expect(await screen.findByRole("link", { name: "Download installed source" })).toHaveAttribute("href", "/api/ge/harnesses/test/archive?view=original&revision=sha256%3Aabc");
  expect(screen.queryByRole("link", { name: "Upstream ↗" })).not.toBeInTheDocument();
});

it("shows a refused file while keeping its archive downloadable", async () => {
  renderSource("github", 422);
  expect(await screen.findByRole("alert")).toHaveTextContent("File is binary");
  expect(screen.getByRole("link", { name: "Download harness source" })).toBeVisible();
});


it("does not offer Harbor as an unavailable original project", async () => {
  catalog.upstreamUrl = "https://github.com/example/harbor";
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ detail: "Original source unavailable" }, { status: 404 })));
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><HarnessSource name="test" /></QueryClientProvider>);
  expect(await screen.findByRole("alert")).toHaveTextContent("Original source unavailable");
  expect(screen.queryByRole("link", { name: "Upstream ↗" })).not.toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "Fork" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Copy clone command" })).not.toBeInTheDocument();
});

it("reports clipboard denial and lets the user retry copying", async () => {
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


it("offers external source browsing without GitHub-only controls or requests", async () => {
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

it("shows a recoverable error for malformed source metadata", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ paths: null })));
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

it("switches between original source and Harbor adapter with their own revisions", async () => {
  const user = userEvent.setup();
  const originalRevision = "a".repeat(40);
  const adapterRevision = `sha256:${"b".repeat(64)}`;
  const requests: URL[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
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
  await waitFor(() => expect(container.querySelector("code.harness-code"))
    .toHaveTextContent('print("original")'));
  const originalDownload = `https://github.com/example/source/archive/${originalRevision}.tar.gz`;
  expect(screen.getByRole("link", { name: "Download harness source" }))
    .toHaveAttribute("href", originalDownload);

  await user.click(screen.getByRole("button", { name: "Harbor adapter" }));
  await waitFor(() => expect(container.querySelector("code.harness-code"))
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
  await waitFor(() => expect(container.querySelector("code.harness-code"))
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
  expect(requests.filter((url) => url.pathname.endsWith("/tree"))
    .map((url) => url.searchParams.get("view")))
    .toEqual(["original", "adapter"]);
  expect(requests.filter((url) => url.pathname.endsWith("/file"))
    .map((url) => Object.fromEntries(url.searchParams)))
    .toEqual(expect.arrayContaining([
      { view: "original", revision: originalRevision, path: "src/main.py", raw: "false" },
      { view: "adapter", revision: adapterRevision, path: "adapter/wrapper.py", raw: "false" },
    ]));
});

it("bounds large source trees while search and paging retain every file", async () => {
  const user = userEvent.setup();
  const paths = Array.from({ length: 1200 }, (_, index) => `file-${String(index).padStart(4, "0")}.py`);
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.includes("/tree")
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

it("makes private raw files downloadable even when preview is refused", async () => {
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.includes("/tree")) return Response.json({ kind: "private", repository: "Private upload", revision: "sha256:abc", paths: ["data.bin"], sizes: { "data.bin": 3 }, entrypoints: [], view: "private" });
    if (url.includes("/file")) return Response.json({ detail: "File is binary" }, { status: 422 });
    return Response.json({ version_id: "1b13b47f-d38e-4d3f-a88d-c935976449dc", name: "private", digest: "sha256:abc", parent: null, entrypoint: null, upstream_url: null, upstream_revision: null, created_at: "2026-10-14T12:00:00Z" });
  }));
  render(<QueryClientProvider client={new QueryClient()}><HarnessSource name="private-id" privateVersion /></QueryClientProvider>);
  expect(await screen.findByRole("alert")).toHaveTextContent("File is binary");
  expect(screen.getByRole("link", { name: "Raw / download" })).toHaveAttribute(
    "href", "/api/ge/harnesses/versions/private-id/file?path=data.bin&raw=true",
  );
});

it("opens a deep-linked file on its page at the requested revision", async () => {
  const revision = "c".repeat(40);
  const selected = "src/nested/selected.py";
  const paths = [...Array.from({ length: 600 }, (_, index) => `file-${index}.py`), selected];
  const requests: URL[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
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
  await waitFor(() => expect(requests.filter((url) => url.pathname.endsWith("/file")))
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

it("keeps deeply nested paths selectable without constructing an unbounded tree", async () => {
  const path = `${"d/".repeat(2100)}main.py`;
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.includes("/tree")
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

it("cancels an abandoned tree request when switching views and loads the next view", async () => {
  const user = userEvent.setup();
  const aborted = vi.fn();
  const fetcher = vi.fn((url: string, init?: RequestInit): Promise<Response> => {
    const request = new URL(url, "http://localhost");
    if (request.pathname.endsWith("/tree") && request.searchParams.get("view") === "original") {
      return new Promise((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => {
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
  await waitFor(() => expect(fetcher).toHaveBeenCalledOnce());
  await user.click(screen.getByRole("button", { name: "Harbor adapter" }));
  await waitFor(() => expect(aborted).toHaveBeenCalledOnce());
  await waitFor(() => expect(container.querySelector("code.harness-code"))
    .toHaveTextContent('print("adapter loaded")'));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("cancels pending private tree and version requests on unmount", async () => {
  const aborted: string[] = [];
  const fetcher = vi.fn((url: string, init?: RequestInit): Promise<Response> =>
    new Promise((_resolve, reject) => {
      init?.signal?.addEventListener("abort", () => {
        aborted.push(new URL(url, "http://localhost").pathname);
        reject(new DOMException("Cancelled", "AbortError"));
      }, { once: true });
    }));
  vi.stubGlobal("fetch", fetcher);
  const { unmount } = render(<QueryClientProvider client={new QueryClient()}>
    <HarnessSource name="private-id" privateVersion />
  </QueryClientProvider>);
  await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2));
  unmount();
  expect(aborted.sort()).toEqual([
    "/api/ge/harnesses/versions/private-id",
    "/api/ge/harnesses/versions/private-id/tree",
  ]);
});
