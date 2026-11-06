import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, expect, it, vi } from "vitest";
import { DocsReader, fetchDocsTree } from "./docs-reader";

const state = vi.hoisted(/** Create the pages test state. */ () => ({ pages: vi.fn(), page: vi.fn(), request: vi.fn(), select: vi.fn(), pathname: "/benchmarks", admin: false, follow: false, contextTarget: undefined as string | undefined }));
vi.mock("next/navigation", /** Provide the navigation test mock. */ () => ({ usePathname: /** Return the mocked pathname. */ () => state.pathname }));
vi.mock("@/lib/identity", /** Provide the identity test mock. */ () => ({ useIdentity: /** Return the mocked identity. */ () => ({ identity: { userId: "reader" }, capabilities: { isAdmin: state.admin } }) }));
vi.mock("@/lib/live-events", /** Provide the live events test mock. */ () => ({ useLiveSubjects: vi.fn() }));
vi.mock("@/lib/docs-context", /** Provide the docs context test mock. */ () => ({ useDocs: /** Return the mocked docs. */ () => ({ slug: "guide", select: state.select, follow: state.follow, contextTarget: state.contextTarget, showInApp: vi.fn() }) }));
vi.mock("@/data/docs-client", /** Provide the docs client test mock. */ async (original) => ({ ...await original<typeof import("@/data/docs-client")>(), fetchDocsPages: state.pages, fetchDocsPage: state.page, docsRequest: state.request }));
const summary = { id: "page", slug: "guide", title: "Guide", parent_id: null, position: 0, revision_id: "revision", published_revision_id: "revision", targets: [], updated_at: "2026-11-05T12:00:00Z" };
/** Mount the reader with retry-free cached queries. */
function mount() { const client = new QueryClient({ defaultOptions: { queries: { retry: false } } }); return { client, ...render(<QueryClientProvider client={client}><DocsReader slug="guide" /></QueryClientProvider>) }; }
beforeEach(/** Reset reader fixtures before each test. */ () => {
  vi.clearAllMocks(); localStorage.clear(); state.pathname = "/benchmarks"; state.admin = false; state.follow = false; state.contextTarget = undefined; window.history.replaceState(null, "", "/benchmarks");
  state.pages.mockResolvedValue({ items: [summary], total: 1, offset: 0, limit: 100 });
  state.page.mockResolvedValue({ ...summary, blocks: [{ id: "section", type: "heading", content: [{ type: "text", text: "First section" }] }] });
  state.request.mockResolvedValue({ items: [{ ...summary, excerpt: "Matching content" }], total: 1 });
});
it("loads the complete hierarchy in sequential bounded pages", /** Loads the complete hierarchy in sequential bounded pages. */ async () => {
  state.pages.mockResolvedValueOnce({ items: [summary], total: 2 }).mockResolvedValueOnce({ items: [{ ...summary, id: "child" }], total: 2 });
  expect(await fetchDocsTree("published")).toHaveLength(2);
  expect(state.pages.mock.calls.map(/** Read the requested page offset. */ (call) => call[2])).toEqual([0, 1]);
});
it("shows navigation, preserves manual collapse across remounts, and selects sections", /** Shows navigation, preserves manual collapse across remounts, and selects sections. */ async () => {
  const view = mount();
  fireEvent.click(await screen.findByRole("link", { name: "First section" }));
  expect(state.select).toHaveBeenCalledWith("guide", "section");
  fireEvent.click(screen.getByRole("button", { name: "Collapse guide navigation" }));
  expect(screen.queryByRole("navigation", { name: "Documentation pages" })).not.toBeInTheDocument();
  view.unmount(); mount();
  expect(await screen.findByRole("button", { name: "Expand guide navigation" })).toBeVisible();
});
it("searches and selects a metadata-only match", /** Searches and selects a metadata-only match. */ async () => {
  mount();
  fireEvent.change(screen.getByLabelText("Search documentation"), { target: { value: "matching" } });
  fireEvent.click(screen.getByRole("button", { name: "Search" }));
  fireEvent.click(await screen.findByRole("button", { name: "Guide Matching content" }));
  expect(state.select).toHaveBeenCalledWith("guide", undefined);
});

it("resolves a followed target after its page metadata arrives", /** Resolves a followed target after its page metadata arrives. */ async () => {
  let finish!: (value: unknown) => void;
  state.pages.mockImplementation(/** Hold the page-tree response until the test resolves it. */ () => new Promise(/** Retain the resolver for the pending request. */ (resolve) => { finish = resolve; }));
  mount();
  await waitFor(/** Wait for the page-tree request. */ () => expect(state.pages).toHaveBeenCalled());
  act(/** Dispatch the target event inside React. */ () => window.dispatchEvent(new CustomEvent("ge:docs-target", { detail: "benchmarks" })));
  await act(/** Resolve the pending request inside React. */ async () => finish({ items: [{ ...summary, targets: [{ key: "benchmarks", block_id: "section" }] }], total: 1 }));
  await waitFor(/** Wait for the guide selection. */ () => expect(state.select).toHaveBeenCalledWith("guide", "section", "replace"));
});

it("abandons a followed target when navigation leaves its route before metadata arrives", /** Abandons a followed target when navigation leaves its route before metadata arrives. */ async () => {
  let finish!: (value: unknown) => void;
  state.pages.mockImplementation(/** Hold the page-tree response until the test resolves it. */ () => new Promise(/** Retain the resolver for the pending request. */ (resolve) => { finish = resolve; }));
  const view = mount();
  await waitFor(/** Wait for the page-tree request. */ () => expect(state.pages).toHaveBeenCalled());
  act(/** Dispatch the target event inside React. */ () => window.dispatchEvent(new CustomEvent("ge:docs-target", { detail: "benchmarks" })));
  state.pathname = "/settings"; window.history.pushState(null, "", "/settings");
  view.rerender(<QueryClientProvider client={view.client}><DocsReader slug="guide" /></QueryClientProvider>);
  await act(/** Resolve the pending request inside React. */ async () => finish({ items: [{ ...summary, targets: [{ key: "benchmarks", block_id: "section" }] }], total: 1 }));
  expect(state.select).not.toHaveBeenCalled();
});


it("shows creation and stable-ID draft links to operators only", /** Shows creation and stable-ID draft links to operators only. */ async () => {
  state.admin = true;
  const view = mount();
  expect(await screen.findByRole("link", { name: "Edit draft" })).toHaveAttribute("href", "/docs/page/edit");
  expect(screen.getByRole("link", { name: "Create page" })).toHaveAttribute("href", "/docs/new/edit");
  state.admin = false;
  view.rerender(<QueryClientProvider client={view.client}><DocsReader slug="guide" /></QueryClientProvider>);
  expect(screen.queryByRole("link", { name: "Edit draft" })).not.toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "Create page" })).not.toBeInTheDocument();
});

it.each(["a", "x".repeat(201)])("rejects out-of-range search input without making an API request", /** Rejects out-of-range search input without making an API request. */ async (query) => {
  mount();
  fireEvent.change(screen.getByLabelText("Search documentation"), { target: { value: query } });
  fireEvent.click(screen.getByRole("button", { name: "Search" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Enter 2 to 200 characters");
  expect(state.request).not.toHaveBeenCalled();
});

it("lets operators reopen never-published drafts without exposing them to readers", /** Provide a stable editor link to each private draft. */ async () => {
  state.admin = true;
  state.pages.mockImplementation(/** Return the separate published and draft lists. */ async (view: string) => ({ items: view === "draft" ? [{ ...summary, id: "private-page", slug: "private", title: "Unpublished guide", published_revision_id: null }] : [summary], total: 1, offset: 0, limit: 100 }));
  const view = mount();
  fireEvent.click(await screen.findByRole("button", { name: "Drafts" }));
  expect(await screen.findByRole("link", { name: "Unpublished guide" })).toHaveAttribute("href", "/docs/private-page/edit");
  state.admin = false;
  view.rerender(<QueryClientProvider client={view.client}><DocsReader slug="guide" /></QueryClientProvider>);
  expect(screen.queryByRole("link", { name: "Unpublished guide" })).not.toBeInTheDocument();
});
