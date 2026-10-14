import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { HarnessLibrary } from "./library";

vi.mock("@/lib/identity", () => ({
  useIdentity: () => ({ identity: { userId: "owner" } }),
}));
const catalog = vi.hoisted(() => ({
  initialData: true,
  fetch: vi.fn(),
  items: [
    { id: "codex", name: "Codex", family: "harbor", origin: "harbor_native", description: "Native coding harness" },
    { id: "archipelago-loop", name: "Archipelago Loop", family: "archipelago", origin: "benchmark_native", description: "Loop implementation" },
  ],
}));
vi.mock("@/data/agent-catalog-hooks", async () => {
  const { useQuery } = await import("@tanstack/react-query");
  return {
    useAgentCatalog: (userId: string) => useQuery({
      queryKey: ["agent-catalog", userId],
      queryFn: catalog.fetch,
      initialData: catalog.initialData ? { items: catalog.items } : undefined,
    }),
  };
});
vi.mock("@/data/repo-sources-client", () => ({
  fetchRepoSources: async () => [{ source_id: "source-one", full_name: "owner/harness" }],
}));

const savedVersion = {
  version_id: "1b13b47f-d38e-4d3f-a88d-c935976449dc",
  name: "my-codex",
  digest: "sha256:abc",
  parent: null,
  upstream_url: null,
  upstream_revision: null,
  entrypoint: null,
  created_at: "2026-10-14T12:00:00Z",
};
beforeEach(() => {
  catalog.initialData = true;
  catalog.fetch.mockReset().mockResolvedValue({ items: catalog.items });
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([savedVersion])));
});
afterEach(() => vi.unstubAllGlobals());

/** Render a fresh cache so private and catalog states stay independent. */
function renderLibrary() {
  return render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <HarnessLibrary />
    </QueryClientProvider>,
  );
}

it("searches a compact harness library and links to source files", async () => {
  renderLibrary();
  expect(screen.getByRole("heading", { name: "Harnesses" })).toBeVisible();
  await userEvent.type(
    screen.getByRole("searchbox", { name: "Search harnesses" }),
    "archipelago",
  );
  expect(
    screen.getByRole("link", { name: /Archipelago Loop/ }),
  ).toHaveAttribute("href", "/harnesses/archipelago-loop");
  expect(
    screen.queryByRole("heading", { name: "Codex" }),
  ).not.toBeInTheDocument();
});

it("makes uploaded private versions browsable and downloadable", async () => {
  renderLibrary();
  await userEvent.click(screen.getByRole("button", { name: "My harnesses" }));
  expect(await screen.findByRole("link", { name: "my-codex" })).toHaveAttribute(
    "href",
    "/harnesses/versions/1b13b47f-d38e-4d3f-a88d-c935976449dc",
  );
  expect(
    screen.getByRole("link", { name: "Download version" }),
  ).toHaveAttribute("href", "/api/ge/harnesses/versions/1b13b47f-d38e-4d3f-a88d-c935976449dc/archive");
  expect(screen.getByRole("button", { name: "Import version" })).toBeDisabled();
});

/** Hold a mutation response so loading and cache refresh are observable. */
function mutationResponse() {
  let complete!: (response: Response) => void;
  const response = new Promise<Response>((resolve) => { complete = resolve; });
  let saved = false;
  const fetch = vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      const result = await response;
      saved = result.ok;
      return result;
    }
    return Response.json(saved ? [savedVersion] : []);
  });
  vi.stubGlobal("fetch", fetch);
  return { fetch, complete };
}

it("imports the selected connected repository revision and refreshes saved versions", async () => {
  const user = userEvent.setup();
  const request = mutationResponse();
  renderLibrary();
  await user.click(screen.getByRole("button", { name: "My harnesses" }));
  await screen.findByRole("option", { name: "owner/harness" });
  await user.selectOptions(screen.getByRole("combobox", { name: "Connected repository" }), "source-one");
  await user.type(screen.getByRole("textbox", { name: "Repository revision" }), "release/v2");
  await user.click(screen.getByRole("button", { name: "Import version" }));
  expect(request.fetch).toHaveBeenCalledWith("/api/ge/harnesses/imports", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ source_id: "source-one", ref: "release/v2" }),
  });
  expect(screen.getByRole("button", { name: "Import version" })).toBeDisabled();
  expect(screen.getByLabelText("Uploading…")).toBeDisabled();
  await act(async () => request.complete(Response.json(savedVersion)));
  expect(await screen.findByRole("link", { name: "my-codex" })).toHaveAttribute("href", "/harnesses/versions/1b13b47f-d38e-4d3f-a88d-c935976449dc");
  expect(screen.getByRole("button", { name: "Import version" })).toBeEnabled();
  expect(screen.getByLabelText("Upload .tar.gz")).toBeEnabled();
});

it("uploads archive bytes and refreshes the private version list", async () => {
  const user = userEvent.setup();
  const request = mutationResponse();
  renderLibrary();
  await user.click(screen.getByRole("button", { name: "My harnesses" }));
  const file = new File([new Uint8Array([31, 139, 8])], "harness.tar.gz", { type: "application/gzip" });
  await user.upload(screen.getByLabelText("Upload .tar.gz"), file);
  expect(request.fetch).toHaveBeenCalledWith("/api/ge/harnesses/versions", {
    method: "POST",
    body: file,
    headers: { "Content-Type": "application/gzip" },
  });
  expect(screen.getByLabelText("Uploading…")).toBeDisabled();
  await act(async () => request.complete(Response.json(savedVersion)));
  expect(await screen.findByRole("link", { name: "my-codex" })).toBeVisible();
  expect(screen.getByRole("link", { name: "Download version" })).toHaveAttribute("href", "/api/ge/harnesses/versions/1b13b47f-d38e-4d3f-a88d-c935976449dc/archive");
  expect(screen.getByLabelText("Upload .tar.gz")).toBeEnabled();
});

it.each(["import", "upload"])("recovers from a refused %s and allows retry", async (operation) => {
  const user = userEvent.setup();
  const request = mutationResponse();
  renderLibrary();
  await user.click(screen.getByRole("button", { name: "My harnesses" }));
  await screen.findByRole("option", { name: "owner/harness" });
  await user.selectOptions(screen.getByRole("combobox", { name: "Connected repository" }), "source-one");
  const file = new File(["archive"], "harness.tar.gz", { type: "application/gzip" });
  if (operation === "import") await user.click(screen.getByRole("button", { name: "Import version" }));
  else await user.upload(screen.getByLabelText("Upload .tar.gz"), file);
  await act(async () => request.complete(Response.json({ detail: "Source validation failed" }, { status: 422 })));
  expect(await screen.findByRole("alert")).toHaveTextContent("Source validation failed");
  expect(screen.getByRole("button", { name: "Import version" })).toBeEnabled();
  expect(screen.getByLabelText("Upload .tar.gz")).toBeEnabled();
  expect(screen.queryByRole("link", { name: "my-codex" })).not.toBeInTheDocument();
  request.fetch.mockImplementation(async (_url: string, init?: RequestInit) => Response.json(init?.method === "POST" ? savedVersion : [savedVersion]));
  if (operation === "import") await user.click(screen.getByRole("button", { name: "Import version" }));
  else await user.upload(screen.getByLabelText("Upload .tar.gz"), file);
  expect(await screen.findByRole("link", { name: "my-codex" })).toBeVisible();
  await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
});

it("shows an actionable error for malformed private-version metadata", async () => {
  vi.stubGlobal("fetch", vi.fn(async () =>
    Response.json([{ ...savedVersion, name: null }]),
  ));
  renderLibrary();
  await userEvent.click(screen.getByRole("button", { name: "My harnesses" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Harness response was invalid. Reload and try again.",
  );
  expect(screen.queryByRole("link", { name: "my-codex" })).not.toBeInTheDocument();
});

it("pages beyond 200 saved versions and searches across pages", async () => {
  const user = userEvent.setup();
  const page = Array.from({ length: 200 }, (_, index) => ({
    ...savedVersion,
    version_id: `00000000-0000-4000-8000-${String(index).padStart(12, "0")}`,
    name: `version-${index}`,
  }));
  const older = { ...savedVersion, name: "older-version" };
  const fetch = vi.fn(async (url: string) => {
    const params = new URL(url, "https://app.test").searchParams;
    return Response.json(params.get("q") === "older" || params.get("offset") === "200" ? [older] : page);
  });
  vi.stubGlobal("fetch", fetch);
  renderLibrary();
  await user.click(screen.getByRole("button", { name: "My harnesses" }));
  await screen.findByRole("link", { name: "version-0" });
  await user.click(screen.getByRole("button", { name: "Next page" }));
  expect(await screen.findByRole("link", { name: "older-version" })).toBeVisible();
  expect(screen.queryByRole("link", { name: "version-0" })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Next page" })).toBeDisabled();
  await user.type(screen.getByRole("searchbox", { name: "Search harnesses" }), "older");
  expect(await screen.findByRole("link", { name: "older-version" })).toBeVisible();
  await waitFor(() => expect(fetch).toHaveBeenCalledWith("/api/ge/harnesses/versions?limit=200&offset=0&q=older", { signal: expect.any(AbortSignal) }));
  expect(screen.getByRole("button", { name: "Previous page" })).toBeDisabled();
});

it.each(["import", "upload"])("returns to fresh first-page results after %s on a later page", async (operation) => {
  const user = userEvent.setup();
  let published = false;
  const first = Array.from({ length: 200 }, (_, index) => ({
    ...savedVersion, version_id: `00000000-0000-4000-8000-${String(index).padStart(12, "0")}`, name: `version-${index}`,
  }));
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") { published = true; return Response.json(savedVersion); }
    const offset = new URL(url, "https://app.test").searchParams.get("offset");
    return Response.json(offset === "200" ? [{ ...savedVersion, name: "older-version" }] : published ? [savedVersion] : first);
  }));
  renderLibrary();
  await user.click(screen.getByRole("button", { name: "My harnesses" }));
  await screen.findByRole("link", { name: "version-0" });
  await user.click(screen.getByRole("button", { name: "Next page" }));
  await screen.findByRole("link", { name: "older-version" });
  if (operation === "import") {
    await user.selectOptions(screen.getByRole("combobox", { name: "Connected repository" }), "source-one");
    await user.click(screen.getByRole("button", { name: "Import version" }));
  } else {
    await user.upload(screen.getByLabelText("Upload .tar.gz"), new File(["archive"], "source.tar.gz", { type: "application/gzip" }));
  }
  expect(await screen.findByRole("link", { name: "my-codex" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Previous page" })).toBeDisabled();
  expect(screen.queryByRole("link", { name: "older-version" })).not.toBeInTheDocument();
});

it("cancels a superseded private-version search request", async () => {
  const user = userEvent.setup();
  let firstSignal: AbortSignal | null | undefined;
  const fetch = vi.fn((_url: string, init?: RequestInit) => {
    if (fetch.mock.calls.length === 1) {
      firstSignal = init?.signal;
      return new Promise<Response>(() => {});
    }
    return Promise.resolve(Response.json([savedVersion]));
  });
  vi.stubGlobal("fetch", fetch);
  renderLibrary();
  await user.click(screen.getByRole("button", { name: "My harnesses" }));
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
  await user.type(screen.getByRole("searchbox", { name: "Search harnesses" }), "m");
  expect(await screen.findByRole("link", { name: "my-codex" })).toBeVisible();
  expect(firstSignal?.aborted).toBe(true);
});


it("shows catalog loading without a premature empty state", async () => {
  catalog.initialData = false;
  catalog.fetch.mockImplementation(() => new Promise(() => {}));
  renderLibrary();
  expect(screen.getByText("Loading harnesses…")).toBeVisible();
  expect(screen.queryByText("No harnesses match your search.")).not.toBeInTheDocument();
});

it("shows an empty catalog after loading succeeds", async () => {
  catalog.initialData = false;
  catalog.fetch.mockResolvedValue({ items: [] });
  renderLibrary();
  expect(await screen.findByText("No harnesses match your search.")).toBeVisible();
  expect(screen.queryByText("Loading harnesses…")).not.toBeInTheDocument();
});

it("retries a failed catalog query and renders its recovered results", async () => {
  catalog.initialData = false;
  catalog.fetch.mockRejectedValueOnce(new Error("Catalog temporarily unavailable"))
    .mockResolvedValueOnce({ items: catalog.items });
  renderLibrary();
  expect(await screen.findByRole("alert")).toHaveTextContent("Catalog temporarily unavailable");
  expect(screen.queryByText("No harnesses match your search.")).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Retry library" }));
  expect(await screen.findByRole("heading", { name: "Codex" })).toBeVisible();
  expect(catalog.fetch).toHaveBeenCalledTimes(2);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("keeps a catalog failure out of the private-version view", async () => {
  catalog.initialData = false;
  catalog.fetch.mockRejectedValue(new Error("Catalog temporarily unavailable"));
  renderLibrary();
  await screen.findByRole("alert");
  await userEvent.click(screen.getByRole("button", { name: "My harnesses" }));
  expect(await screen.findByRole("link", { name: "my-codex" })).toBeVisible();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});
