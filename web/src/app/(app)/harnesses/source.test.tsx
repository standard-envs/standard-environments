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
