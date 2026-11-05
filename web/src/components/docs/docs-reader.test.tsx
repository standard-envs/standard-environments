import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, expect, it, vi } from "vitest";
import { DocsReader, fetchDocsTree } from "./docs-reader";

const state = vi.hoisted(/** Create the pages test state. */ () => ({ pages: vi.fn(), page: vi.fn(), request: vi.fn(), select: vi.fn() }));
vi.mock("@/lib/identity", /** Provide the identity test mock. */ () => ({ useIdentity: /** Return the mocked identity. */ () => ({ identity: { userId: "reader" } }) }));
vi.mock("@/lib/live-events", /** Provide the live events test mock. */ () => ({ useLiveSubjects: vi.fn() }));
vi.mock("@/lib/docs-context", /** Provide the docs context test mock. */ () => ({ useDocs: /** Return the mocked docs. */ () => ({ slug: "guide", select: state.select }) }));
vi.mock("@/data/docs-client", /** Provide the docs client test mock. */ async (original) => ({ ...await original<typeof import("@/data/docs-client")>(), fetchDocsPages: state.pages, fetchDocsPage: state.page, docsRequest: state.request }));
const summary = { id: "page", slug: "guide", title: "Guide", parent_id: null, position: 0, revision_id: "revision", published_revision_id: "revision", targets: [], updated_at: "2026-11-05T12:00:00Z" };
/** Mount the reader with retry-free cached queries. */
function mount() { return render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><DocsReader slug="guide" /></QueryClientProvider>); }
beforeEach(/** Reset reader fixtures before each test. */ () => {
  vi.clearAllMocks(); localStorage.clear();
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

it.each(["a", "x".repeat(201)])("rejects out-of-range search input without making an API request", /** Rejects out-of-range search input without making an API request. */ async (query) => {
  mount();
  fireEvent.change(screen.getByLabelText("Search documentation"), { target: { value: query } });
  fireEvent.click(screen.getByRole("button", { name: "Search" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Enter 2 to 200 characters");
  expect(state.request).not.toHaveBeenCalled();
});
