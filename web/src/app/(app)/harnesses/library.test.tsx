import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { DocsProvider, useDocs } from "@/lib/docs-context";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { openWithRetainedFailure } from "@/test/retained-failure";
import { HarnessLibrary } from "./library";

const urlListeners = vi.hoisted(/** Notify mocked useSearchParams readers when replaceState runs. */ () => new Set<() => void>());
vi.mock("next/navigation", /** Provide reactive navigation hooks matching Next.js replaceState behavior. */ async () => {
  const { useSyncExternalStore } = await import("react");
  /** Subscribe to URL updates emitted by this test suite's patched history. */
  const subscribe = (listener: () => void) => {
    urlListeners.add(listener);
    return () => { urlListeners.delete(listener); };
  };
  return {
    usePathname: /** Return the harness library route. */ () => "/harnesses",
    useSearchParams: /** Return reactive URL query parameters. */ () => new URLSearchParams(useSyncExternalStore(subscribe, () => window.location.search)),
    useRouter: /** Return a router stub. */ () => ({ push: vi.fn() }),
  };
});
const rawReplaceState = window.history.replaceState.bind(window.history);
/** Update location and notify subscribers as Next.js 16 does. */
function notifyUrl() {
  for (const listener of urlListeners) listener();
}
window.history.replaceState = (data, unused, url) => {
  rawReplaceState(data, unused, url);
  notifyUrl();
};

vi.mock("@/lib/identity", /** Provide the authenticated identity fixture. */ () => ({
  useIdentity: /** Return the private-source owner identity. */ () => ({ identity: { userId: "owner" } }),
}));
const catalog = vi.hoisted(/** Share catalog fixtures with hoisted mocks. */ () => ({
  initialData: true,
  fetch: vi.fn(),
  items: [
    { id: "codex", name: "Codex", family: "harbor", origin: "harbor_native", description: "Native coding harness", benchmarkIds: [] },
    { id: "archipelago-loop", name: "Archipelago Loop", family: "archipelago", origin: "benchmark_native", description: "Loop implementation", benchmarkIds: [] },
    { id: "internal-tool-42", name: "Independent Tool", family: "custom", origin: "benchmark_native", description: "General implementation", benchmarkIds: ["swe-bench-verified"] },
  ],
}));
vi.mock("@/data/agent-catalog-hooks", /** Keep real query lifecycle behavior behind the catalog mock. */ async () => {
  const { useQuery } = await import("@tanstack/react-query");
  return {
    useAgentCatalog: /** Observe fixture catalog data through the query cache. */ (userId: string) => useQuery({
      queryKey: ["agent-catalog", userId],
      queryFn: catalog.fetch,
      initialData: catalog.initialData ? { items: catalog.items } : undefined,
    }),
  };
});
vi.mock("@/data/repo-sources-client", /** Provide the connected-repository client fixture. */ () => ({
  fetchRepoSources: /** List the repository available for import. */ async () => [{ source_id: "source-one", full_name: "owner/harness" }],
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
beforeEach(/** Reset catalog, URL query, and version responses before each test. */ () => {
  window.history.replaceState(null, "", "/harnesses");
  catalog.initialData = true;
  catalog.fetch.mockReset().mockResolvedValue({ items: catalog.items });
  vi.stubGlobal("fetch", vi.fn(/** Serve the initial private-version list. */ async () => Response.json([savedVersion])));
});
afterEach(/** Restore global fetch after each test. */ () => vi.unstubAllGlobals());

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

it("owns its scroll container because the app shell clips overflow", /** Verify the library root scrolls inside the clipped shell. */ () => {
  const { container } = renderLibrary();
  expect(container.firstElementChild).toHaveClass("h-full", "overflow-y-auto");
});

it("opens on the library controls without a second header", /** Keep a page heading for screen readers. */ () => {
  const { container } = renderLibrary();
  expect(container.querySelector(".workspace-header")).toBeNull();
  expect(screen.getByRole("heading", { level: 1, name: "Harnesses" })).toBeVisible();
  expect(screen.getByRole("heading", { level: 1, name: "Harnesses" })).not.toHaveClass("sr-only");
  expect(screen.getByRole("tab", { name: "Library", selected: true })).toBeVisible();
  expect(screen.getByRole("tab", { name: "Library" })).toHaveAttribute("aria-controls", "harnesses-library-panel");
  expect(screen.getByRole("tab", { name: "My harnesses" })).toBeVisible();
  expect(screen.getByRole("tab", { name: "My harnesses" })).not.toHaveAttribute("aria-controls");
  expect(screen.getByRole("tab", { name: "Library" })).toHaveClass("font-bold", "border-accent", "text-accent");
  expect(screen.getByRole("tab", { name: "My harnesses" })).toHaveClass("font-bold", "border-transparent");
  const search = screen.getByRole("searchbox", { name: "Search harnesses" });
  expect(search).toBeVisible();
  expect(search).toHaveClass("border-field-border");
});

it("searches a compact harness library and links to source files", /** Check catalog filtering retains matching source links. */ async () => {
  renderLibrary();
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

it("makes uploaded private versions browsable and downloadable", /** Check private versions expose browsing and archive links. */ async () => {
  renderLibrary();
  await userEvent.click(screen.getByRole("tab", { name: "My harnesses" }));
  expect(await screen.findByRole("link", { name: "my-codex" })).toHaveAttribute(
    "href",
    "/harnesses/versions/1b13b47f-d38e-4d3f-a88d-c935976449dc",
  );
  expect(
    screen.getByRole("link", { name: "Download version" }),
  ).toHaveAttribute("href", "/api/ge/harnesses/versions/1b13b47f-d38e-4d3f-a88d-c935976449dc/archive");
  expect(screen.getByRole("button", { name: "Import version" })).toBeDisabled();
});

it("shows the HTTP 402 remedy when downloading a private harness version is refused", /** Check private version archive 402 stays on the page. */ async () => {
  const remedy =
    "The organization paying for this download has no prepaid credit left. Ask an owner to add credit in Settings → Usage, then retry.";
  renderLibrary();
  await userEvent.click(screen.getByRole("tab", { name: "My harnesses" }));
  const link = await screen.findByRole("link", { name: "Download version" });
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      new Response(JSON.stringify({ detail: remedy }), {
        status: 402,
        headers: { "content-type": "application/json" },
      }),
    ),
  );
  await userEvent.click(link);
  expect(await screen.findByRole("alert")).toHaveTextContent(remedy);
});

it("clears a refused version download when the list changes", /** Check the refusal does not return with its row. */ async () => {
  const remedy = "Ask an owner to add credit in Settings → Usage, then retry.";
  vi.stubGlobal("fetch", vi.fn(/** List the version and refuse its archive. */ async (url: string) =>
    url.endsWith("/archive") ? Response.json({ detail: remedy }, { status: 402 }) : Response.json([savedVersion])));
  renderLibrary();
  await userEvent.click(screen.getByRole("tab", { name: "My harnesses" }));
  await userEvent.click(await screen.findByRole("link", { name: "Download version" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(remedy);

  await userEvent.click(screen.getByRole("tab", { name: "Library" }));
  await userEvent.click(screen.getByRole("tab", { name: "My harnesses" }));
  const link = await screen.findByRole("link", { name: "Download version" });
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();

  await userEvent.click(link);
  expect(await screen.findByRole("alert")).toHaveTextContent(remedy);
  await userEvent.type(screen.getByRole("searchbox", { name: "Search harnesses" }), "m");
  expect(await screen.findByRole("link", { name: "Download version" })).toBeVisible();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

/** Hold a mutation response so loading and cache refresh are observable. */
function mutationResponse() {
  let complete!: (response: Response) => void;
  const response = new Promise<Response>(/** Expose the pending mutation resolver. */ (resolve) => { complete = resolve; });
  let saved = false;
  const fetch = vi.fn(/** Publish the saved version only after mutation succeeds. */ async (_url: string, init?: RequestInit) => {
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

it("imports the selected connected repository revision and refreshes saved versions", /** Verify selected repository and revision reach the import request. */ async () => {
  const user = userEvent.setup();
  const request = mutationResponse();
  renderLibrary();
  await user.click(screen.getByRole("tab", { name: "My harnesses" }));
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
  await act(/** Complete the successful import within React updates. */ async () => request.complete(Response.json(savedVersion)));
  expect(await screen.findByRole("link", { name: "my-codex" })).toHaveAttribute("href", "/harnesses/versions/1b13b47f-d38e-4d3f-a88d-c935976449dc");
  expect(screen.getByRole("button", { name: "Import version" })).toBeEnabled();
  expect(screen.getByLabelText("Upload .tar.gz")).toBeEnabled();
});

it("uploads archive bytes and refreshes the private version list", /** Verify upload bytes and refreshed saved versions. */ async () => {
  const user = userEvent.setup();
  const request = mutationResponse();
  renderLibrary();
  await user.click(screen.getByRole("tab", { name: "My harnesses" }));
  const file = new File([new Uint8Array([31, 139, 8])], "harness.tar.gz", { type: "application/gzip" });
  await user.upload(screen.getByLabelText("Upload .tar.gz"), file);
  expect(request.fetch).toHaveBeenCalledWith("/api/ge/harnesses/versions", {
    method: "POST",
    body: file,
    headers: { "Content-Type": "application/gzip" },
  });
  expect(screen.getByLabelText("Uploading…")).toBeDisabled();
  await act(/** Complete the successful upload within React updates. */ async () => request.complete(Response.json(savedVersion)));
  expect(await screen.findByRole("link", { name: "my-codex" })).toBeVisible();
  expect(screen.getByRole("link", { name: "Download version" })).toHaveAttribute("href", "/api/ge/harnesses/versions/1b13b47f-d38e-4d3f-a88d-c935976449dc/archive");
  expect(screen.getByLabelText("Upload .tar.gz")).toBeEnabled();
});

it.each(["import", "upload"])("recovers from a refused %s and allows retry", /** Verify refused saves restore controls and allow retry. */ async (operation) => {
  const user = userEvent.setup();
  const request = mutationResponse();
  renderLibrary();
  await user.click(screen.getByRole("tab", { name: "My harnesses" }));
  await screen.findByRole("option", { name: "owner/harness" });
  await user.selectOptions(screen.getByRole("combobox", { name: "Connected repository" }), "source-one");
  const file = new File(["archive"], "harness.tar.gz", { type: "application/gzip" });
  if (operation === "import") await user.click(screen.getByRole("button", { name: "Import version" }));
  else await user.upload(screen.getByLabelText("Upload .tar.gz"), file);
  await act(/** Complete the refused save within React updates. */ async () => request.complete(Response.json({ detail: "Source validation failed" }, { status: 422 })));
  expect(await screen.findByRole("alert")).toHaveTextContent("Source validation failed");
  expect(screen.getByRole("button", { name: "Import version" })).toBeEnabled();
  expect(screen.getByLabelText("Upload .tar.gz")).toBeEnabled();
  expect(screen.queryByRole("link", { name: "my-codex" })).not.toBeInTheDocument();
  request.fetch.mockImplementation(/** Serve a successful retry and refreshed list. */ async (_url: string, init?: RequestInit) => Response.json(init?.method === "POST" ? savedVersion : [savedVersion]));
  if (operation === "import") await user.click(screen.getByRole("button", { name: "Import version" }));
  else await user.upload(screen.getByLabelText("Upload .tar.gz"), file);
  expect(await screen.findByRole("link", { name: "my-codex" })).toBeVisible();
  await waitFor(/** Wait for the previous save error to clear. */ () => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
});

it("scopes private upload and import error alerts to the My harnesses tab without masking catalog errors", /** Verify F3 mutation errors stay inside My harnesses. */ async () => {
  const user = userEvent.setup();
  catalog.initialData = false;
  catalog.fetch.mockRejectedValue(new Error("Catalog temporarily unavailable"));
  const request = mutationResponse();
  renderLibrary();
  expect(await screen.findByRole("alert")).toHaveTextContent("Catalog temporarily unavailable");
  await user.click(screen.getByRole("tab", { name: "My harnesses" }));
  await screen.findByRole("option", { name: "owner/harness" });
  await user.upload(screen.getByLabelText("Upload .tar.gz"), new File(["archive"], "harness.tar.gz", { type: "application/gzip" }));
  await act(/** Fail the upload request inside React updates. */ async () => request.complete(Response.json({ detail: "Source validation failed" }, { status: 422 })));
  const minePanel = screen.getByRole("tabpanel", { name: "My harnesses" });
  const uploadAlert = await within(minePanel).findByRole("alert");
  expect(uploadAlert).toHaveTextContent("Source validation failed");

  await user.click(screen.getByRole("tab", { name: "Library" }));
  const alerts = await screen.findAllByRole("alert");
  expect(alerts).toHaveLength(1);
  expect(alerts[0]).toHaveTextContent("Catalog temporarily unavailable");
  expect(screen.queryByText("Source validation failed")).not.toBeInTheDocument();
});

it("shows an actionable error for malformed private-version metadata", /** Check malformed version metadata produces a visible error. */ async () => {
  vi.stubGlobal("fetch", vi.fn(/** Serve a version with an invalid name. */ async () =>
    Response.json([{ ...savedVersion, name: null }]),
  ));
  renderLibrary();
  await userEvent.click(screen.getByRole("tab", { name: "My harnesses" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Harness response was invalid. Reload and try again.",
  );
  expect(screen.queryByRole("link", { name: "my-codex" })).not.toBeInTheDocument();
});

it("pages beyond 200 saved versions and searches across pages", /** Verify pagination and search reach older saved versions. */ async () => {
  const user = userEvent.setup();
  const page = Array.from({ length: 200 }, /** Generate a full page of distinct version fixtures. */ (_, index) => ({
    ...savedVersion,
    version_id: `00000000-0000-4000-8000-${String(index).padStart(12, "0")}`,
    name: `version-${index}`,
  }));
  const older = { ...savedVersion, name: "older-version" };
  const fetch = vi.fn(/** Serve an older version for its page or search query. */ async (url: string) => {
    const params = new URL(url, "https://app.test").searchParams;
    return Response.json(params.get("q") === "older" || params.get("offset") === "200" ? [older] : page);
  });
  vi.stubGlobal("fetch", fetch);
  renderLibrary();
  await user.click(screen.getByRole("tab", { name: "My harnesses" }));
  await screen.findByRole("link", { name: "version-0" });
  await user.click(screen.getByRole("button", { name: "Next page" }));
  expect(await screen.findByRole("link", { name: "older-version" })).toBeVisible();
  expect(screen.queryByRole("link", { name: "version-0" })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Next page" })).toBeDisabled();
  await user.type(screen.getByRole("searchbox", { name: "Search harnesses" }), "older");
  expect(await screen.findByRole("link", { name: "older-version" })).toBeVisible();
  await waitFor(/** Wait for the search request to carry its filter. */ () => expect(fetch).toHaveBeenCalledWith("/api/ge/harnesses/versions?limit=200&offset=0&q=older", { signal: expect.any(AbortSignal) }));
  expect(screen.getByRole("button", { name: "Previous page" })).toBeDisabled();
});

it.each(["import", "upload"])("returns to fresh first-page results after %s on a later page", /** Verify saves from later pages refresh first-page results. */ async (operation) => {
  const user = userEvent.setup();
  let published = false;
  const first = Array.from({ length: 200 }, /** Generate distinct versions filling the first page. */ (_, index) => ({
    ...savedVersion, version_id: `00000000-0000-4000-8000-${String(index).padStart(12, "0")}`, name: `version-${index}`,
  }));
  vi.stubGlobal("fetch", vi.fn(/** Switch list responses after a successful save. */ async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") { published = true; return Response.json(savedVersion); }
    const offset = new URL(url, "https://app.test").searchParams.get("offset");
    return Response.json(offset === "200" ? [{ ...savedVersion, name: "older-version" }] : published ? [savedVersion] : first);
  }));
  renderLibrary();
  await user.click(screen.getByRole("tab", { name: "My harnesses" }));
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

it("cancels a superseded private-version search request", /** Verify search changes cancel superseded requests. */ async () => {
  const user = userEvent.setup();
  let firstSignal: AbortSignal | null | undefined;
  const fetch = vi.fn(/** Hold the first search while later searches complete. */ (_url: string, init?: RequestInit) => {
    if (fetch.mock.calls.length === 1) {
      firstSignal = init?.signal;
      return new Promise<Response>(/** Keep the first response pending for cancellation. */ () => {});
    }
    return Promise.resolve(Response.json([savedVersion]));
  });
  vi.stubGlobal("fetch", fetch);
  renderLibrary();
  await user.click(screen.getByRole("tab", { name: "My harnesses" }));
  await waitFor(/** Wait for the initial list request to start. */ () => expect(fetch).toHaveBeenCalledTimes(1));
  await user.type(screen.getByRole("searchbox", { name: "Search harnesses" }), "m");
  expect(await screen.findByRole("link", { name: "my-codex" })).toBeVisible();
  expect(firstSignal?.aborted).toBe(true);
});


it("shows catalog loading in a persistent status region without premature zero count", /** Check pending catalog data suppresses 0 harnesses and announces state. */ async () => {
  catalog.initialData = false;
  catalog.fetch.mockImplementation(/** Hold catalog loading open for pending-state assertions. */ () => new Promise(/** Leave the catalog response pending for loading assertions. */ () => {}));
  renderLibrary();
  const status = screen.getByRole("status");
  expect(status).toHaveTextContent("Loading harnesses…");
  expect(status).not.toHaveTextContent("0 harnesses");
  expect(screen.queryByText("No harnesses match your search.")).not.toBeInTheDocument();
});

it("persists My harnesses tab selection in ?tab=mine and groups Library into TileGrid categories", /** Check URL persistence and categorized grid rendering. */ async () => {
  window.history.replaceState(null, "", "/harnesses");
  const { unmount } = renderLibrary();
  expect(screen.getByRole("heading", { level: 1, name: "Harnesses" })).not.toHaveClass("sr-only");
  expect(screen.getByRole("heading", { level: 2, name: /Harbor built-ins/ })).toBeVisible();
  expect(screen.getByRole("heading", { level: 2, name: /Benchmark-native/ })).toBeVisible();
  await userEvent.click(screen.getByRole("tab", { name: "My harnesses" }));
  expect(window.location.search).toBe("?tab=mine");
  unmount();

  renderLibrary();
  expect(screen.getByRole("tab", { name: "My harnesses", selected: true })).toBeVisible();
  expect(await screen.findByRole("link", { name: "my-codex" })).toBeVisible();

  await act(/** Simulate an external navigation back to /harnesses while mounted. */ async () => {
    window.history.replaceState(null, "", "/harnesses");
  });
  expect(screen.getByRole("tab", { name: "Library", selected: true })).toBeVisible();
  expect(screen.getByRole("status")).toHaveTextContent("3 harnesses");
  expect(screen.getByRole("status")).not.toHaveTextContent("Original source and Harbor integrations");
  window.history.replaceState(null, "", "/harnesses");
});

it("shows catalog loading without a premature empty state", /** Check pending catalog data does not imply an empty library. */ async () => {
  catalog.initialData = false;
  catalog.fetch.mockImplementation(/** Hold catalog loading open for pending-state assertions. */ () => new Promise(/** Leave the catalog response pending for loading assertions. */ () => {}));
  renderLibrary();
  expect(screen.getByText("Loading harnesses…")).toBeVisible();
  expect(screen.queryByText("No harnesses match your search.")).not.toBeInTheDocument();
});

it("shows an empty catalog after loading succeeds", /** Check successful empty catalogs have their own empty state. */ async () => {
  catalog.initialData = false;
  catalog.fetch.mockResolvedValue({ items: [] });
  renderLibrary();
  expect(await screen.findByText("No harnesses match your search.")).toBeVisible();
  expect(screen.queryByText("Loading harnesses…")).not.toBeInTheDocument();
});

it("retries a failed catalog query and renders its recovered results", /** Verify retry replaces a catalog error with recovered data. */ async () => {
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

it("keeps a catalog failure out of the private-version view", /** Check catalog errors do not obscure private versions. */ async () => {
  catalog.initialData = false;
  catalog.fetch.mockRejectedValue(new Error("Catalog temporarily unavailable"));
  renderLibrary();
  await screen.findByRole("alert");
  await userEvent.click(screen.getByRole("tab", { name: "My harnesses" }));
  expect(await screen.findByRole("link", { name: "my-codex" })).toBeVisible();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});


it.each(["  INTERNAL-TOOL-42  ", "  SWE-BENCH-VERIFIED  "])(
  "finds catalog-only identifiers and benchmarks for %s",
  /** Match hidden catalog metadata regardless of query casing and surrounding spaces. */
  async (query) => {
    renderLibrary();
    await userEvent.type(screen.getByRole("searchbox", { name: "Search harnesses" }), query);
    expect(screen.getByRole("link", { name: /Independent Tool/ })).toHaveAttribute(
      "href", "/harnesses/internal-tool-42",
    );
    expect(screen.queryByRole("heading", { name: "Codex" })).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Archipelago Loop" })).not.toBeInTheDocument();
  },
);

it("activates the My harnesses tab and focuses its panel when revealed from Docs", /** Verify showInApp('harnesses-mine') switches the tab and focuses the private-versions panel. */ async () => {
  Element.prototype.scrollIntoView = vi.fn();
  /** Trigger a reveal of My harnesses against the real HarnessLibrary component. */
  function RevealMyHarnesses() {
    const docs = useDocs();
    return <button onClick={/** Reveal the My harnesses section. */ () => docs.showInApp("harnesses-mine")}>Show my harnesses</button>;
  }
  const { container } = render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <DocsProvider>
        <RevealMyHarnesses />
        <HarnessLibrary />
      </DocsProvider>
    </QueryClientProvider>,
  );
  expect(container.querySelector('[data-docs-target="harnesses-library"]')).toBeInTheDocument();
  expect(container.querySelector('[data-docs-target="harnesses-mine"]')).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Show my harnesses" }));
  await waitFor(/** Wait for the My harnesses panel to mount and receive focus. */ () => {
    const minePanel = container.querySelector<HTMLElement>('[data-docs-target="harnesses-mine"]');
    expect(minePanel).toBeInTheDocument();
    expect(minePanel).toHaveFocus();
  });
  expect(screen.getByRole("tab", { name: "My harnesses" })).toHaveAttribute("aria-selected", "true");
});

it("sends one page_load once the harness catalog appears, and not before", /** Verify page_load waits for pending catalog data before firing. */ async () => {
  let resolveCatalog!: (value: { items: typeof catalog.items }) => void;
  catalog.initialData = false;
  catalog.fetch.mockImplementation(/** Hold catalog resolution until released. */ () =>
    new Promise((resolve) => { resolveCatalog = resolve; }),
  );
  visitFresh("/harnesses");
  renderLibrary();
  expect(screen.getByText("Loading harnesses…")).toBeVisible();
  expect(loads()).toEqual([]);
  await act(/** Resolve the pending catalog fetch. */ async () => resolveCatalog({ items: catalog.items }));
  expect(await screen.findByRole("heading", { name: "Codex" })).toBeVisible();
  await waitFor(/** Confirm the page_load beacon fired for /harnesses. */ () =>
    expect(loads()).toMatchObject([{ path: "/harnesses", view: null }]),
  );
});

/** How each row of the shared mark table puts the harness library in its state. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "catalog pending": async () => {
    catalog.initialData = false;
    catalog.fetch.mockImplementation(/** Keep catalog pending. */ () => new Promise(() => undefined));
    renderLibrary();
    expect(screen.getByText("Loading harnesses…")).toBeVisible();
  },
  "catalog read failed": async () => {
    catalog.initialData = false;
    catalog.fetch.mockRejectedValue(new Error("Catalog unavailable"));
    renderLibrary();
    await screen.findByRole("alert");
  },
  "catalog empty": async () => {
    catalog.initialData = false;
    catalog.fetch.mockResolvedValue({ items: [] });
    renderLibrary();
    await screen.findByText("No harnesses match your search.");
  },
  "catalog read": async () => {
    catalog.initialData = false;
    catalog.fetch.mockResolvedValue({ items: catalog.items });
    renderLibrary();
    await screen.findByRole("heading", { name: "Codex" });
  },
  "catalog cached with a retained failure": async () => {
    catalog.initialData = false;
    catalog.fetch
      .mockResolvedValueOnce({ items: catalog.items })
      .mockRejectedValue(new Error("Catalog refresh failed"));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    await openWithRetainedFailure({
      ui: <QueryClientProvider client={client}><HarnessLibrary /></QueryClientProvider>,
      client,
      key: ["agent-catalog", "owner"],
      url: "/harnesses",
      loaded: () => screen.findByRole("heading", { name: "Codex" }),
      failed: () => screen.findByRole("alert"),
    });
  },
  "private versions pending": async () => {
    catalog.initialData = false;
    catalog.fetch.mockImplementation(/** Keep catalog pending before switching tabs. */ () => new Promise(() => undefined));
    vi.stubGlobal("fetch", vi.fn(/** Keep private versions pending. */ () => new Promise<Response>(() => undefined)));
    renderLibrary();
    await userEvent.click(screen.getByRole("tab", { name: "My harnesses" }));
    expect(screen.getByText("Loading your harnesses…")).toBeVisible();
  },
  "private versions read failed": async () => {
    catalog.initialData = false;
    catalog.fetch.mockImplementation(/** Keep catalog pending before switching tabs. */ () => new Promise(() => undefined));
    vi.stubGlobal("fetch", vi.fn(/** Fail the private versions fetch. */ async () => Response.json({ detail: "Private list failed" }, { status: 500 })));
    renderLibrary();
    await userEvent.click(screen.getByRole("tab", { name: "My harnesses" }));
    await screen.findByRole("alert");
  },
  "private versions empty": async () => {
    catalog.initialData = false;
    catalog.fetch.mockImplementation(/** Keep catalog pending before switching tabs. */ () => new Promise(() => undefined));
    vi.stubGlobal("fetch", vi.fn(/** Serve an empty private version list. */ async () => Response.json([])));
    renderLibrary();
    await userEvent.click(screen.getByRole("tab", { name: "My harnesses" }));
    await screen.findByText(/Your modified harnesses will appear here/);
  },
  "private versions read": async () => {
    catalog.initialData = false;
    catalog.fetch.mockImplementation(/** Keep catalog pending before switching tabs. */ () => new Promise(() => undefined));
    renderLibrary();
    await userEvent.click(screen.getByRole("tab", { name: "My harnesses" }));
    await screen.findByRole("link", { name: "my-codex" });
  },
  "private versions cached with a retained failure": async () => {
    catalog.initialData = false;
    catalog.fetch.mockImplementation(/** Keep catalog pending so switching tabs drives the mark. */ () => new Promise(() => undefined));
    let calls = 0;
    vi.stubGlobal("fetch", vi.fn(/** Serve private versions once, then fail their reread. */ async (url: string) => {
      if (url.includes("/versions")) {
        calls += 1;
        return calls === 1 ? Response.json([savedVersion]) : Response.json({ detail: "Private refresh failed" }, { status: 500 });
      }
      return Response.json([]);
    }));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const ui = <QueryClientProvider client={client}><HarnessLibrary /></QueryClientProvider>;
    const first = render(ui);
    await userEvent.click(screen.getByRole("tab", { name: "My harnesses" }));
    await screen.findByRole("link", { name: "my-codex" });
    await act(/** Refetch private versions to retain cached rows alongside an error. */ async () => {
      await client.refetchQueries({ queryKey: ["harness-versions", "owner", 0, ""] });
    });
    await screen.findByRole("alert");
    first.unmount();
    vi.mocked(navigator.sendBeacon).mockClear();
    visitFresh("/harnesses");
    render(ui);
    await userEvent.click(screen.getByRole("tab", { name: "My harnesses" }));
    await screen.findByRole("alert");
    expect(screen.getByRole("link", { name: "my-codex" })).toBeVisible();
  },
};

it("has an arrangement for every harnesses-library row of the mark table", /** Keep test cases aligned with mark-cases.ts. */ () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("harnesses-library").map((row) => row.state).sort());
});

it.each(markCases("harnesses-library"))("sends $marks page_load with $state", /** Assert each library state sends the expected page_load count. */ async ({ state, marks }) => {
  visitFresh("/harnesses");
  await MARK_STATES[state]!();
  if (marks) await waitFor(/** Wait for expected page_load beacons. */ () => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});
