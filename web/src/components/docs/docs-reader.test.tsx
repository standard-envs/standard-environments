import { act, createEvent, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, expect, it, vi } from "vitest";
import { ApiRequestError } from "@/data/client";
import { DocsReader, fetchDocsTree } from "./docs-reader";

const state = vi.hoisted(/** Create the pages test state. */ () => ({ pages: vi.fn(), updateFromRepo: vi.fn(), page: vi.fn(), admin: false, owner: false, canWrite: true, request: vi.fn(), search: vi.fn(), select: vi.fn(), showInApp: vi.fn(), currentSlug: "guide", pathname: "/benchmarks", follow: false, blockId: undefined as string | undefined, contextTarget: undefined as string | undefined, followedTarget: undefined as { key: string; source: string; arrived: boolean } | undefined, clearFollowedTarget: vi.fn() }));
vi.mock("next/navigation", /** Provide the navigation test mock. */ () => ({ usePathname: /** Return the mocked pathname. */ () => state.pathname, useSearchParams: /** Return the current query parameters. */ () => new URLSearchParams(window.location.search) }));
vi.mock("@/lib/identity", /** Provide the identity test mock. */ () => ({ useIdentity: /** Return the mocked identity. */ () => ({ identity: { userId: "reader" }, capabilities: { isAdmin: state.admin, isOwner: state.owner, canWrite: state.canWrite } }) }));
vi.mock("@/lib/live-events", /** Provide the live events test mock. */ () => ({ useLiveSubjects: vi.fn() }));
vi.mock("@/lib/docs-context", /** Provide the docs context test mock. */ () => ({ useDocs: /** Return the mocked docs. */ () => ({ slug: state.currentSlug, selectedSlug: state.currentSlug, blockId: state.blockId, select: state.select, follow: state.follow, contextTarget: state.contextTarget, followedTarget: state.followedTarget, clearFollowedTarget: state.clearFollowedTarget, showInApp: state.showInApp }) }));
vi.mock("@/data/docs-client", /** Provide the docs client test mock. */ async (original) => ({ ...await original<typeof import("@/data/docs-client")>(), updateDocsFromRepo: state.updateFromRepo, fetchDocsPages: state.pages, fetchDocsPage: state.page, docsRequest: state.request, searchDocs: state.search }));
vi.mock("./docs-table-extension", /** Expose extension props passed by the signed-in reader. */ () => ({
  DocsTableExtension: /** Render the received guide slug and block ID as a marker. */ ({ slug, blockId }: { slug: string; blockId: string }) => <div data-testid="table-ext" data-slug={slug} data-block-id={blockId} />,
}));
const summary = { id: "page", slug: "guide", title: "Guide", parent_id: null, position: 0, revision_id: "revision", published_revision_id: "revision", targets: [], updated_at: "2026-11-05T12:00:00Z" };
/** Mount the reader with retry-free cached queries. */
function mount() { const client = new QueryClient({ defaultOptions: { queries: { retry: false } } }); return { client, ...render(<QueryClientProvider client={client}><DocsReader slug="guide" /></QueryClientProvider>) }; }
beforeEach(/** Reset reader fixtures before each test. */ () => {
  vi.clearAllMocks(); localStorage.clear(); state.pathname = "/benchmarks"; state.admin = false; state.owner = false; state.canWrite = true; state.follow = false; state.contextTarget = undefined; state.followedTarget = undefined; window.history.replaceState(null, "", "/benchmarks"); state.currentSlug = "guide"; state.blockId = undefined; Element.prototype.scrollIntoView = vi.fn();
  state.pages.mockResolvedValue({ items: [summary], total: 1, offset: 0, limit: 100 });
  state.page.mockResolvedValue({ ...summary, blocks: [{ id: "section", type: "heading", content: [{ type: "text", text: "First section" }] }] });
  state.search.mockResolvedValue({ items: [{ ...summary, excerpt: "Matching content" }], total: 1 });
});
it("keeps the current workspace and selected passage in editor links", /** Return operators to their current app context. */ async () => {
  state.admin = true; state.pathname = "/settings"; state.blockId = "section";
  window.history.replaceState(null, "", "/settings?tab=profile#security");
  mount();
  const create = await screen.findByRole("link", { name: "Create page" });
  expect(new URL(create.getAttribute("href")!, window.location.origin).searchParams.get("returnTo")).toBe("/settings?tab=profile&docs=guide&docsBlock=section#security");
  expect(new URL((await screen.findByRole("link", { name: "Edit draft" })).getAttribute("href")!, window.location.origin).searchParams.get("returnTo")).toBe("/settings?tab=profile&docs=guide&docsBlock=section#security");
});

it("updates guides from the repo only after an operator confirms", /** Replacing drafts takes a second, explicit choice. */ async () => {
  state.admin = true;
  state.updateFromRepo.mockResolvedValue({ created: ["a"], updated: ["b", "c"], unchanged: [], published: ["a", "b", "c"] });
  mount();
  fireEvent.click(await screen.findByRole("button", { name: "Update from repo" }));
  expect(state.updateFromRepo).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Update and publish" }));
  expect(await screen.findByText("1 created, 2 updated, 0 unchanged, 3 published")).toBeInTheDocument();
  expect(state.updateFromRepo).toHaveBeenCalledWith(true);
});
it("updates only the drafts when the operator asks for that", /** Drafts stay private until published. */ async () => {
  state.admin = true;
  state.updateFromRepo.mockResolvedValue({ created: [], updated: ["b"], unchanged: [], published: [] });
  mount();
  fireEvent.click(await screen.findByRole("button", { name: "Update from repo" }));
  fireEvent.click(screen.getByRole("button", { name: "Update drafts" }));
  expect(await screen.findByText("0 created, 1 updated, 0 unchanged, 0 published")).toBeInTheDocument();
  expect(state.updateFromRepo).toHaveBeenCalledWith(false);
});
it("reports a failed repo update and offers no update to readers", /** Errors stay visible and readers see no control. */ async () => {
  state.admin = true;
  state.updateFromRepo.mockRejectedValue(new Error("a contextual help key already belongs to another page"));
  const view = mount();
  fireEvent.click(await screen.findByRole("button", { name: "Update from repo" }));
  fireEvent.click(screen.getByRole("button", { name: "Update drafts" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("already belongs");
  view.unmount();
  state.admin = false;
  mount();
  await screen.findByRole("link", { name: "First section" });
  expect(screen.queryByRole("button", { name: "Update from repo" })).not.toBeInTheDocument();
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
  expect(state.search).toHaveBeenCalledWith("matching", expect.any(AbortSignal));
});

it("resolves a followed target after its page metadata arrives", /** Resolves a followed target after its page metadata arrives. */ async () => {
  let finish!: (value: unknown) => void;
  state.pages.mockImplementation(/** Hold the page-tree response until the test resolves it. */ () => new Promise(/** Retain the resolver for the pending request. */ (resolve) => { finish = resolve; }));
  state.followedTarget = { key: "benchmarks", source: "/benchmarks", arrived: true };
  mount();
  await waitFor(/** Wait for the page-tree request. */ () => expect(state.pages).toHaveBeenCalled());
  await act(/** Resolve the pending request inside React. */ async () => finish({ items: [{ ...summary, targets: [{ key: "benchmarks", block_id: "section" }] }], total: 1 }));
  await waitFor(/** Wait for the guide selection. */ () => expect(state.select).toHaveBeenCalledWith("guide", "section", "replace"));
});

it("abandons a followed target when navigation leaves its route before metadata arrives", /** Abandons a followed target when navigation leaves its route before metadata arrives. */ async () => {
  let finish!: (value: unknown) => void;
  state.pages.mockImplementation(/** Hold the page-tree response until the test resolves it. */ () => new Promise(/** Retain the resolver for the pending request. */ (resolve) => { finish = resolve; }));
  state.followedTarget = { key: "benchmarks", source: "/benchmarks", arrived: true };
  const view = mount();
  await waitFor(/** Wait for the page-tree request. */ () => expect(state.pages).toHaveBeenCalled());
  state.pathname = "/settings"; window.history.pushState(null, "", "/settings");
  view.rerender(<QueryClientProvider client={view.client}><DocsReader slug="guide" /></QueryClientProvider>);
  await act(/** Resolve the pending request inside React. */ async () => finish({ items: [{ ...summary, targets: [{ key: "benchmarks", block_id: "section" }] }], total: 1 }));
  expect(state.select).not.toHaveBeenCalled();
});


it("shows creation and stable-ID draft links to operators only", /** Shows creation and stable-ID draft links to operators only. */ async () => {
  state.admin = true;
  const view = mount();
  expect(new URL((await screen.findByRole("link", { name: "Edit draft" })).getAttribute("href")!, window.location.origin).pathname).toBe("/docs/page/edit");
  expect(new URL(screen.getByRole("link", { name: "Create page" }).getAttribute("href")!, window.location.origin).pathname).toBe("/docs/new/edit");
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
  expect(state.search).not.toHaveBeenCalled();
});

it("opens inline guide links inside the reader without navigating the workspace", /** Check ordinary guide links select the dock guide. */ async () => {
  state.page.mockResolvedValue({ ...summary, blocks: [{ id: "intro", type: "paragraph", content: [{ type: "link", href: "/docs/other#part", content: [{ type: "text", text: "Other guide" }] }] }] });
  mount();
  const link = await screen.findByRole("link", { name: "Other guide" });
  const click = createEvent.click(link, { button: 0 }); fireEvent(link, click);
  expect(click.defaultPrevented).toBe(true);
  expect(state.select).toHaveBeenCalledWith("other", "part");
});

it("keeps modified clicks on guide links available to the browser", /** Check new-tab intent is not intercepted. */ async () => {
  mount();
  const link = await screen.findByRole("link", { name: "Guide" });
  const click = createEvent.click(link, { button: 0, ctrlKey: true }); fireEvent(link, click);
  expect(click.defaultPrevented).toBe(false);
  expect(state.select).not.toHaveBeenCalled();
});

it("scrolls to the same section when its outline link is clicked again", /** Check repeat selections still reveal the passage. */ async () => {
  const view = mount();
  const link = await screen.findByRole("link", { name: "First section" });
  fireEvent.click(link);
  state.blockId = "section";
  view.rerender(<QueryClientProvider client={view.client}><DocsReader slug="guide" /></QueryClientProvider>);
  vi.mocked(Element.prototype.scrollIntoView).mockClear();
  fireEvent.click(link);
  expect(Element.prototype.scrollIntoView).toHaveBeenCalled();
});

it("gives an empty heading a named outline link", /** Check empty saved headings remain accessible. */ async () => {
  state.page.mockResolvedValue({ ...summary, blocks: [{ id: "empty", type: "heading", content: [] }] });
  mount();
  expect(await screen.findByRole("link", { name: "Section" })).toBeVisible();
});

it("resets the reader scroll when switching guides without a passage", /** Check a new guide opens at its title. */ async () => {
  state.page.mockImplementation(/** Return a distinct guide for each slug. */ async (slug: string) => ({ ...summary, id: slug, slug, title: slug === "guide" ? "Guide" : "Other", blocks: [] }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(<QueryClientProvider client={client}><div data-docs-scroll><DocsReader slug="guide" /></div></QueryClientProvider>);
  await screen.findByRole("heading", { name: "Guide" });
  const scroll = view.container.querySelector<HTMLElement>("[data-docs-scroll]")!; scroll.scrollTop = 240;
  view.rerender(<QueryClientProvider client={client}><div data-docs-scroll><DocsReader slug="other" /></div></QueryClientProvider>);
  await screen.findByRole("heading", { name: "Other" });
  await waitFor(/** Wait until the new guide resets its scroll. */ () => expect(scroll.scrollTop).toBe(0));
});

it("renders and selects a nested guide", /** Check children remain reachable in the hierarchy. */ async () => {
  state.pages.mockResolvedValue({ items: [summary, { ...summary, id: "child", slug: "child", title: "Child", parent_id: "page" }], total: 2, offset: 0, limit: 100 });
  mount();
  fireEvent.click(await screen.findByRole("link", { name: "Child" }));
  expect(state.select).toHaveBeenCalledWith("child", undefined);
});

it("marks the canonical tree entry when a historical slug resolves", /** Keep the active navigation marker on the returned page. */ async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  state.page.mockResolvedValue({ ...summary, blocks: [] });
  render(<QueryClientProvider client={client}><DocsReader slug="old-guide" /></QueryClientProvider>);
  expect(await screen.findByRole("heading", { name: "Guide" })).toBeVisible();
  expect(screen.getByRole("link", { name: "Guide" })).toHaveAttribute("aria-current", "page");
});

it("resets the reader scroll when a historical slug resolves to a current guide", /** Reveal the title even when the API canonicalizes an old slug. */ async () => {
  let finish!: (page: unknown) => void;
  state.page.mockImplementation(/** Hold the response until the reader is scrolled. */ () => new Promise(/** Capture the response resolver. */ (resolve) => { finish = resolve; }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(<QueryClientProvider client={client}><div data-docs-scroll><DocsReader slug="old-guide" /></div></QueryClientProvider>);
  const scroll = view.container.querySelector<HTMLElement>("[data-docs-scroll]")!; scroll.scrollTop = 240;
  await waitFor(/** Wait for the page request to start. */ () => expect(state.page).toHaveBeenCalled());
  finish({ ...summary, blocks: [] });
  await screen.findByRole("heading", { name: "Guide" });
  await waitFor(/** Wait for the canonical guide to reset its scroll. */ () => expect(scroll.scrollTop).toBe(0));
});

it("lets operators reopen never-published drafts without exposing them to readers", /** Provide a stable editor link to each private draft. */ async () => {
  state.admin = true;
  state.pages.mockImplementation(/** Return the separate published and draft lists. */ async (view: string) => ({ items: view === "draft" ? [{ ...summary, id: "private-page", slug: "private", title: "Unpublished guide", published_revision_id: null }] : [summary], total: 1, offset: 0, limit: 100 }));
  const view = mount();
  fireEvent.click(await screen.findByRole("button", { name: "Drafts" }));
  expect(new URL((await screen.findByRole("link", { name: "Unpublished guide" })).getAttribute("href")!, window.location.origin).pathname).toBe("/docs/private-page/edit");
  state.admin = false;
  view.rerender(<QueryClientProvider client={view.client}><DocsReader slug="guide" /></QueryClientProvider>);
  expect(screen.queryByRole("link", { name: "Unpublished guide" })).not.toBeInTheDocument();
});

it("preserves workspace query parameters in section links", /** Keep modified-click destinations in the same app view. */ async () => {
  window.history.replaceState(null, "", "/benchmarks?view=qa&issue=case&q=filter#workspace-one");
  mount();
  const link = await screen.findByRole("link", { name: "First section" });
  const url = new URL(link.getAttribute("href")!, window.location.href);
  expect(url.searchParams.get("view")).toBe("qa");
  expect(url.searchParams.get("issue")).toBe("case");
  expect(url.searchParams.get("q")).toBe("filter");
  expect(url.searchParams.get("docsBlock")).toBe("section");
  expect(url.hash).toBe("#workspace-one");
  act(/** Signal an app fragment change. */ () => { window.history.replaceState(null, "", "/benchmarks?view=qa&issue=case&q=filter#workspace-two"); fireEvent(window, new HashChangeEvent("hashchange")); });
  expect(new URL(link.getAttribute("href")!, window.location.href).hash).toBe("#workspace-two");
});

it("does not report an empty catalog when hierarchy loading fails", /** Distinguish an outage from an empty published catalog. */ async () => {
  state.pages.mockRejectedValue(new Error("Hierarchy unavailable"));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><DocsReader /></QueryClientProvider>);
  expect(await screen.findByRole("alert")).toHaveTextContent("Hierarchy unavailable");
  expect(screen.queryByText("No documentation has been published yet.")).not.toBeInTheDocument();
});

it("opens a collapsed heading when selecting a nested passage", /** Make outline destinations visible inside authored disclosures. */ async () => {
  state.page.mockResolvedValue({ ...summary, blocks: [{ id: "outer", type: "heading", props: { isToggleable: true, level: 1 }, content: [{ type: "text", text: "Outer" }], children: [{ id: "nested", type: "heading", content: [{ type: "text", text: "Nested" }] }] }] });
  mount();
  const link = await screen.findByRole("link", { name: "Nested" });
  const details = screen.getByText("Outer", { selector: "h2" }).closest("details")!;
  fireEvent.click(details.querySelector("summary")!);
  expect(details).not.toHaveAttribute("open");
  fireEvent.click(link);
  expect(details).toHaveAttribute("open");
  expect(Element.prototype.scrollIntoView).toHaveBeenCalled();
});


it("keeps the inferred guide when the hierarchy is reordered", /** Avoid replacing the guide a person is reading during live refresh. */ async () => {
  state.currentSlug = "missing-default";
  const first = { ...summary, id: "first", slug: "first", title: "First" };
  const newer = { ...summary, id: "new", slug: "new", title: "New", position: -1 };
  state.pages.mockResolvedValue({ items: [first], total: 1 });
  state.page.mockImplementation(/** Return the requested guide. */ async (slug: string) => ({ ...(slug === "first" ? first : newer), blocks: [] }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><DocsReader /></QueryClientProvider>);
  await screen.findByRole("heading", { name: "First" });
  act(/** Publish a reordered hierarchy. */ () => client.setQueryData(["docs", "pages", "published", "reader"], [newer, first]));
  await waitFor(/** Wait until the new guide is present in the tree. */ () => expect(screen.getByRole("link", { name: "New" })).toBeVisible());
  expect(screen.getByRole("heading", { name: "First" })).toBeVisible();
});

it("hides cached content after a published guide becomes unavailable", /** Do not expose a page after a definitive access failure. */ async () => {
  const view = mount();
  await screen.findByText("First section", { selector: "h2" });
  state.page.mockRejectedValue(new ApiRequestError("Guide not found", 404));
  await act(/** Refetch the open guide after unpublishing. */ async () => { await view.client.refetchQueries({ queryKey: ["docs", "page", "guide", "published", "reader"] }); });
  expect(await screen.findByRole("alert")).toHaveTextContent("Guide not found");
  expect(screen.queryByText("First section", { selector: "h2" })).not.toBeInTheDocument();
});


it("reveals a renamed guide's target after its alias resolves", /** Preserve follow intent while an old slug loads. */ async () => {
  state.follow = true;
  state.page.mockImplementation(/** Return a linked guide under its canonical slug. */ async (slug: string) => slug === "old-guide" ? { ...summary, id: "other", slug: "other", title: "Other", targets: [{ key: "settings", block_id: null }], blocks: [] } : { ...summary, blocks: [{ id: "intro", type: "paragraph", content: [{ type: "link", href: "/docs/old-guide", content: [{ type: "text", text: "Old guide" }] }] }] });
  const view = mount();
  fireEvent.click(await screen.findByRole("link", { name: "Old guide" }));
  view.rerender(<QueryClientProvider client={view.client}><DocsReader slug="old-guide" /></QueryClientProvider>);
  await screen.findByRole("heading", { name: "Other" });
  await waitFor(/** Wait for the canonical page binding to reveal its control. */ () => expect(state.showInApp).toHaveBeenCalledWith("settings"));
});

it("does not offer an admin-only Task QA target to other readers", /** Avoid revealing a control the reader cannot access. */ async () => {
  state.admin = false; state.follow = true;
  const restricted = { ...summary, targets: [{ key: "task-qa", block_id: null }] };
  state.pages.mockResolvedValue({ items: [restricted], total: 1 });
  state.page.mockResolvedValue({ ...restricted, blocks: [] });
  mount();
  await screen.findByRole("heading", { name: "Guide" });
  expect(screen.queryByRole("button", { name: "Show Task QA conversation in app" })).not.toBeInTheDocument();
  fireEvent.click(await screen.findByRole("link", { name: "Guide" }));
  expect(state.showInApp).not.toHaveBeenCalled();
});


it("does not anchor discussion to a missing linked passage", /** Keep stale links navigable without submitting invalid anchors. */ async () => {
  state.page.mockResolvedValue({ ...summary, blocks: [{ id: "intro", type: "paragraph", content: [{ type: "link", href: "#missing", content: [{ type: "text", text: "Old section" }] }] }] });
  mount();
  fireEvent.click(await screen.findByRole("link", { name: "Old section" }));
  expect(state.select).toHaveBeenCalledWith("guide", "missing");
  fireEvent.click(screen.getByRole("button", { name: "Discussion (0)" }));
  expect(screen.getByLabelText("Comment on this page")).toBeVisible();
  expect(screen.queryByLabelText("Comment on selected section")).not.toBeInTheDocument();
});

it("validates a linked passage after another guide resolves", /** Do not assign a missing cross-guide block to its resolved revision. */ async () => {
  let finish!: (value: unknown) => void;
  state.page.mockImplementation(/** Hold the destination guide until after navigation. */ (slug: string) => slug === "guide"
    ? Promise.resolve({ ...summary, blocks: [{ id: "intro", type: "paragraph", content: [{ type: "link", href: "/docs/other#missing", content: [{ type: "text", text: "Old destination" }] }] }] })
    : new Promise(/** Retain the destination response. */ (resolve) => { finish = resolve; }));
  const view = mount();
  fireEvent.click(await screen.findByRole("link", { name: "Old destination" }));
  view.rerender(<QueryClientProvider client={view.client}><DocsReader slug="other" /></QueryClientProvider>);
  await waitFor(/** Wait until the destination request starts. */ () => expect(finish).toBeDefined());
  await act(/** Resolve the new guide without the linked block. */ async () => finish({ ...summary, id: "other", slug: "other", blocks: [{ id: "new", type: "heading", content: [{ type: "text", text: "New section" }] }] }));
  expect(await screen.findByText("New section", { selector: "h2" })).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Discussion (0)" }));
  expect(screen.getByLabelText("Comment on this page")).toBeVisible();
  expect(screen.queryByLabelText("Comment on selected section")).not.toBeInTheDocument();
});

it("nests level-3 headings under level-2 headings in the tree and falls back to the parent section target", /** Render nested tree headings across 3 levels and reveal the parent section target for unbound subsections. */ async () => {
  state.currentSlug = "credentials";
  state.follow = true;
  const credSummary = { ...summary, id: "cred", slug: "credentials", title: "Settings", targets: [{ key: "settings-credentials", block_id: "sec-cred" }] };
  state.pages.mockResolvedValue({ items: [credSummary], total: 1 });
  state.page.mockResolvedValue({
    ...credSummary,
    blocks: [
      { id: "sec-root", type: "heading", props: { level: 1 }, content: [{ type: "text", text: "Settings overview" }] },
      { id: "sec-cred", type: "heading", props: { level: 2 }, content: [{ type: "text", text: "Credentials" }] },
      { id: "sub-relay", type: "heading", props: { level: 3 }, content: [{ type: "text", text: "Connect with the se relay" }] },
    ],
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><DocsReader slug="credentials" /></QueryClientProvider>);
  const parentLink = await screen.findByRole("link", { name: "Credentials" });
  const childLink = await screen.findByRole("link", { name: "Connect with the se relay" });
  expect(parentLink.closest("li")?.contains(childLink)).toBe(true);
  expect(parentLink).toHaveAttribute("href", "?docs=credentials&docsBlock=sec-cred");
  expect(childLink).toHaveAttribute("href", "?docs=credentials&docsBlock=sub-relay");
  fireEvent.click(screen.getByRole("button", { name: "Collapse Credentials" }));
  expect(screen.queryByRole("link", { name: "Connect with the se relay" })).not.toBeInTheDocument();
  fireEvent.click(screen.getByText("Connect with the se relay", { selector: "h4" }));
  expect(state.select).toHaveBeenCalledWith("credentials", "sub-relay");
  expect(state.showInApp).toHaveBeenCalledWith("settings-credentials");
  expect(await screen.findByRole("link", { name: "Connect with the se relay" })).toBeVisible();
});

it("waits for destination guide blocks before resolving a cross-guide subsection's parent target", /** Defer parent heading target fallback until the linked guide loads. */ async () => {
  state.follow = true;
  const credSummary = { ...summary, id: "cred", slug: "credentials", title: "Settings", targets: [{ key: "settings-credentials", block_id: "sec-cred" }] };
  state.pages.mockResolvedValue({ items: [summary, credSummary], total: 2 });
  state.page.mockImplementation(/** Return the origin guide or the destination Settings guide. */ async (slug: string) => slug === "credentials"
    ? {
        ...credSummary,
        blocks: [
          { id: "sec-cred", type: "heading", props: { level: 2 }, content: [{ type: "text", text: "Credentials" }] },
          { id: "sub-relay", type: "heading", props: { level: 3 }, content: [{ type: "text", text: "Connect with the se relay" }] },
          { id: "sub-relay-body", type: "paragraph", content: [{ type: "text", text: "Relay details" }] },
        ],
      }
    : {
        ...summary,
        blocks: [{ id: "intro", type: "paragraph", content: [{ type: "link", href: "/docs/credentials#sub-relay-body", content: [{ type: "text", text: "Relay setup" }] }] }],
      });
  const view = mount();
  fireEvent.click(await screen.findByRole("link", { name: "Relay setup" }));
  expect(state.showInApp).not.toHaveBeenCalled();
  view.rerender(<QueryClientProvider client={view.client}><DocsReader slug="credentials" /></QueryClientProvider>);
  await screen.findByRole("heading", { name: "Connect with the se relay" });
  await waitFor(/** Wait for the destination guide's parent section target to reveal. */ () => expect(state.showInApp).toHaveBeenCalledWith("settings-credentials"));
});

it("prefers a mounted target when a section binds multiple targets and reveals even when Follow is off", /** Fall through to a visible mounted target when an earlier binding is absent. */ async () => {
  state.currentSlug = "tasks";
  state.follow = false;
  const tasksSummary = {
    ...summary,
    id: "tasks",
    slug: "tasks",
    title: "Tasks",
    targets: [
      { key: "tasks-forks", block_id: "sub-tables" },
      { key: "tasks-table", block_id: "sub-tables" },
    ],
  };
  state.pages.mockResolvedValue({ items: [tasksSummary], total: 1 });
  state.page.mockResolvedValue({
    ...tasksSummary,
    blocks: [
      { id: "sec-scope", type: "heading", props: { level: 1 }, content: [{ type: "text", text: "My tasks" }] },
      { id: "sub-tables", type: "heading", props: { level: 2 }, content: [{ type: "text", text: "Forks and My tasks tables" }] },
    ],
  });
  const mountedTable = document.createElement("div");
  mountedTable.dataset.docsTarget = "tasks-table";
  document.body.append(mountedTable);
  try {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={client}><DocsReader slug="tasks" /></QueryClientProvider>);
    fireEvent.click(await screen.findByRole("link", { name: "Forks and My tasks tables" }));
    expect(state.showInApp).toHaveBeenCalledWith("tasks-table");
  } finally {
    mountedTable.remove();
  }
});

it("expands a collapsed parent guide when its child guide becomes selected and handles article heading clicks", /** Keep active child guides visible in the tree and select plain article headings unless text is highlighted or inside a disclosure summary. */ async () => {
  const child = { ...summary, id: "child", slug: "child", title: "Child guide", parent_id: "page" };
  state.pages.mockResolvedValue({ items: [summary, child], total: 2 });
  state.page.mockImplementation(/** Return the requested guide with a toggleable heading and a plain heading. */ async (slug: string) => ({
    ...(slug === "child" ? child : summary),
    blocks: [
      { id: "toggle-sec", type: "heading", props: { isToggleable: true, level: 2 }, content: [{ type: "text", text: "Toggleable section" }], children: [{ id: "toggle-body", type: "paragraph", content: [{ type: "text", text: "Inside toggle" }] }] },
      { id: "plain-sec", type: "heading", props: { level: 2 }, content: [{ type: "text", text: "Plain section" }] },
    ],
  }));
  const view = mount();
  fireEvent.click(await screen.findByRole("button", { name: "Collapse Guide" }));
  expect(screen.getByRole("button", { name: "Expand Guide" })).toHaveClass("h-6", "w-6");
  expect(screen.queryByRole("link", { name: "Child guide" })).not.toBeInTheDocument();
  fireEvent.click(screen.getByText("Toggleable section", { selector: "h2" }));
  expect(state.select).not.toHaveBeenCalled();
  const selection = vi.spyOn(window, "getSelection").mockReturnValue({ isCollapsed: false } as Selection);
  fireEvent.click(screen.getByText("Plain section", { selector: "h2" }));
  expect(state.select).not.toHaveBeenCalled();
  selection.mockReturnValue({ isCollapsed: true } as Selection);
  fireEvent.click(screen.getByText("Plain section", { selector: "h2" }));
  expect(state.select).toHaveBeenCalledWith("guide", "plain-sec");
  selection.mockRestore();
  state.blockId = "plain-sec";
  view.rerender(<QueryClientProvider client={view.client}><DocsReader slug="guide" /></QueryClientProvider>);
  expect(await screen.findByRole("link", { name: "Plain section" })).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Collapse Guide" }));
  state.currentSlug = "child";
  view.rerender(<QueryClientProvider client={view.client}><DocsReader slug="child" /></QueryClientProvider>);
  expect(await screen.findByRole("link", { name: "Child guide" })).toBeVisible();
});

it("resolves the nearest lower-level parent heading target and falls back from write-only targets for read-only users", /** Walk ancestor headings from nearest parent outward and skip inaccessible write-only targets. */ async () => {
  state.currentSlug = "credentials";
  state.admin = false;
  state.canWrite = false;
  const credSummary = {
    ...summary,
    id: "cred",
    slug: "credentials",
    title: "Settings",
    targets: [
      { key: "settings", block_id: "h1-root" },
      { key: "settings-api-keys", block_id: "h2-keys" },
      { key: "settings-api-keys-create", block_id: "h3-create" },
      { key: "settings-task-orgs", block_id: "h2-orgs" },
      { key: "settings-task-orgs-members", block_id: "h3-members" },
      { key: "settings-plugins", block_id: "h2-plugins" },
    ],
  };
  state.pages.mockResolvedValue({ items: [credSummary], total: 1 });
  state.page.mockResolvedValue({
    ...credSummary,
    blocks: [
      { id: "h1-root", type: "heading", props: { level: 1 }, content: [{ type: "text", text: "Settings overview" }] },
      { id: "h2-keys", type: "heading", props: { level: 2 }, content: [{ type: "text", text: "API keys" }] },
      { id: "h3-create", type: "heading", props: { level: 3 }, content: [{ type: "text", text: "Create a key" }] },
      { id: "h2-orgs", type: "heading", props: { level: 2 }, content: [{ type: "text", text: "Organizations" }] },
      { id: "h3-members", type: "heading", props: { level: 3 }, content: [{ type: "text", text: "Organization members" }] },
      { id: "h2-plugins", type: "heading", props: { level: 2 }, content: [{ type: "text", text: "Plugins" }] },
    ],
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><DocsReader slug="credentials" /></QueryClientProvider>);
  fireEvent.click(await screen.findByRole("link", { name: "Create a key" }));
  expect(state.showInApp).toHaveBeenCalledWith("settings-api-keys");
  fireEvent.click(await screen.findByRole("link", { name: "Organization members" }));
  expect(state.showInApp).toHaveBeenLastCalledWith("settings");
  fireEvent.click(await screen.findByRole("link", { name: "Plugins" }));
  expect(state.showInApp).toHaveBeenLastCalledWith("settings-plugins");
});

it.each([[true, "settings-activity"], [false, "settings"]])("reveals an owner-only section only for an owner (owner: %s)", /** Hold the reader to the registry's owner audience. */ async (owner, revealed) => {
  state.currentSlug = "settings-admin";
  state.admin = true;
  state.owner = owner;
  const adminSummary = { ...summary, id: "admin", slug: "settings-admin", title: "Admin settings", targets: [{ key: "settings", block_id: "h1-root" }, { key: "settings-activity", block_id: "h2-activity" }] };
  state.pages.mockResolvedValue({ items: [adminSummary], total: 1 });
  state.page.mockResolvedValue({
    ...adminSummary,
    blocks: [
      { id: "h1-root", type: "heading", props: { level: 1 }, content: [{ type: "text", text: "Admin settings" }] },
      { id: "h2-activity", type: "heading", props: { level: 2 }, content: [{ type: "text", text: "Activity" }] },
    ],
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><DocsReader slug="settings-admin" /></QueryClientProvider>);
  fireEvent.click(await screen.findByRole("link", { name: "Activity" }));
  expect(state.showInApp).toHaveBeenLastCalledWith(revealed);
});

it("cancels a deferred cross-guide reveal when history leaves the destination before its blocks load", /** Do not repeat an abandoned cross-guide reveal when Forward returns to that guide. */ async () => {
  let resolveCred!: (value: unknown) => void;
  const credSummary = { ...summary, id: "cred", slug: "credentials", title: "Settings", targets: [{ key: "settings-credentials", block_id: "sec-cred" }] };
  state.pages.mockResolvedValue({ items: [summary, credSummary], total: 2 });
  state.page.mockImplementation(/** Hold the destination guide until after Back and Forward navigation. */ (slug: string) => slug === "credentials"
    ? new Promise(/** Capture the destination guide resolver. */ (resolve) => { resolveCred = resolve; })
    : Promise.resolve({
        ...summary,
        blocks: [{ id: "intro", type: "paragraph", content: [{ type: "link", href: "/docs/credentials#sub-relay", content: [{ type: "text", text: "Relay setup" }] }] }],
      }));
  const view = mount();
  fireEvent.click(await screen.findByRole("link", { name: "Relay setup" }));
  view.rerender(<QueryClientProvider client={view.client}><DocsReader slug="credentials" /></QueryClientProvider>);
  await waitFor(/** Wait for the destination guide request to start. */ () => expect(resolveCred).toBeDefined());
  fireEvent.popState(window);
  view.rerender(<QueryClientProvider client={view.client}><DocsReader slug="guide" /></QueryClientProvider>);
  view.rerender(<QueryClientProvider client={view.client}><DocsReader slug="credentials" /></QueryClientProvider>);
  await act(/** Resolve the destination guide after Forward navigation. */ async () => resolveCred({
    ...credSummary,
    blocks: [
      { id: "sec-cred", type: "heading", props: { level: 2 }, content: [{ type: "text", text: "Credentials" }] },
      { id: "sub-relay", type: "heading", props: { level: 3 }, content: [{ type: "text", text: "Connect with the se relay" }] },
    ],
  }));
  await screen.findByRole("heading", { name: "Connect with the se relay" });
  expect(state.showInApp).not.toHaveBeenCalled();
});

it("mounts DocsTableExtension beneath top-level tables in the signed-in reader", /** Confirm reader passes slug and blockId while keeping table anchor and discussion. */ async () => {
  const sandboxesSummary = { ...summary, id: "sb", slug: "sandboxes", title: "Agent Control Plane" };
  state.currentSlug = "sandboxes";
  state.pages.mockResolvedValue({ items: [sandboxesSummary], total: 1 });
  state.page.mockResolvedValue({
    ...sandboxesSummary,
    blocks: [
      { id: "sandboxes-sizes", type: "heading", props: { level: 2 }, content: [{ type: "text", text: "Sizes" }] },
      { id: "sandboxes-sizes-table", type: "table", content: { type: "tableContent", headerRows: 1, rows: [{ cells: [[{ type: "text", text: "Size" }]] }] } },
      { id: "sandboxes-disk-p", type: "paragraph", content: [{ type: "text", text: "Disk note" }] },
    ],
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { container } = render(<QueryClientProvider client={client}><DocsReader slug="sandboxes" /></QueryClientProvider>);
  const ext = await screen.findByTestId("table-ext");
  expect(ext).toHaveAttribute("data-slug", "sandboxes");
  expect(ext).toHaveAttribute("data-block-id", "sandboxes-sizes-table");
  const tableBlock = container.querySelector<HTMLElement>('[data-doc-block-id="sandboxes-sizes-table"]')!;
  const diskNote = container.querySelector<HTMLElement>('[data-doc-block-id="sandboxes-disk-p"]')!;
  expect(tableBlock.nextElementSibling).toBe(ext);
  expect(ext.nextElementSibling).toBe(diskNote);
  expect(tableBlock.querySelector('button[aria-label="Discuss this table block"]')).not.toBeNull();
});

/** Load DocsReader with the tasks extension supplying the sandboxes section. */
async function loadSandboxReader() {
  vi.resetModules();
  vi.doMock("@/app/(app)/tasks/tasks-extensions", /** Supply the optional sandbox Hub section in this test build. */ () => ({
    EXTRA_TASKS_SECTIONS: [{ id: "sandboxes", label: "Agent Control Plane", audience: "owner" }],
  }));
  const loaded = await import("./docs-reader");
  return loaded.DocsReader;
}

/** Restore the public module graph after a stale-link test mocks the tasks extension. */
function unloadSandboxReader() {
  vi.doUnmock("@/app/(app)/tasks/tasks-extensions");
  vi.resetModules();
}

const STALE_TRIGGER_URL = "/tasks?section=sandboxes&tab=triggers&docs=tasks&docsBlock=tasks-new-task";
const sandboxesSummary = {
  ...summary,
  id: "sb",
  slug: "sandboxes",
  title: "Agent Control Plane",
  targets: [{ key: "sandboxes-triggers", block_id: "sandboxes-trig-head" }],
};

/** Mount a reader component against the stale trigger URL's published tree. */
function mountStaleUrl(Reader: typeof DocsReader, url = STALE_TRIGGER_URL, sandboxTargets = sandboxesSummary.targets, initialSlug = "tasks", initialBlockId = "tasks-new-task") {
  window.history.replaceState(null, "", url);
  state.pathname = "/tasks";
  state.currentSlug = initialSlug;
  state.blockId = initialBlockId;
  state.pages.mockResolvedValue({ items: [{ ...summary, id: "tasks", slug: "tasks", title: "Hub" }, { ...sandboxesSummary, targets: sandboxTargets }], total: 2 });
  state.page.mockResolvedValue({ ...summary, slug: "tasks", blocks: [] });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return { client, ...render(<QueryClientProvider client={client}><Reader slug={initialSlug} /></QueryClientProvider>) };
}

it("replaces the exact retired tasks-new-task link on Triggers for an owner with the extension and published binding", /** Redirect only the exact stale link to the published Triggers passage. */ async () => {
  const Reader = await loadSandboxReader();
  try {
    state.owner = true;
    mountStaleUrl(Reader);
    await waitFor(/** Wait for the published tree to trigger the replacement. */ () => expect(state.select).toHaveBeenCalledWith("sandboxes", "sandboxes-trig-head", "replace"));
  } finally {
    vi.doUnmock("@/app/(app)/tasks/tasks-extensions");
    vi.resetModules();
  }
});

it.each([
  ["a non-owner", { owner: false, path: STALE_TRIGGER_URL, published: true }],
  ["an owner without the published binding", { owner: true, path: STALE_TRIGGER_URL, published: false }],
  ["an owner with an unrelated explicit link on Tasks", { owner: true, path: "/tasks?section=tasks&tab=drafts&docs=tasks&docsBlock=tasks-new-task", published: true }],
])("preserves the explicit link for %s", /** Keep every link outside the exact owner-and-published-binding case. */ async (_name, { owner, path, published }) => {
  const Reader = await loadSandboxReader();
  try {
    state.owner = owner;
    mountStaleUrl(Reader, path, published ? sandboxesSummary.targets : []);
    await screen.findByRole("link", { name: "Hub" });
    await act(/** Flush effects after the published tree arrives. */ async () => { await Promise.resolve(); });
    expect(state.select).not.toHaveBeenCalled();
  } finally {
    unloadSandboxReader();
  }
});

it("replaces the retired link while keeping an extra query parameter", /** Redirect the retired passage even when the page URL carries another query parameter. */ async () => {
  const Reader = await loadSandboxReader();
  try {
    state.owner = true;
    mountStaleUrl(Reader, `${STALE_TRIGGER_URL}&view=files`);
    await waitFor(/** Wait for the published tree to trigger the replacement. */ () => expect(state.select).toHaveBeenCalledWith("sandboxes", "sandboxes-trig-head", "replace"));
  } finally {
    unloadSandboxReader();
  }
});

it("preserves the stale link on a public build without the extension", /** A public build does not redirect the Agent Control Plane link. */ async () => {
  state.owner = true;
  mountStaleUrl(DocsReader);
  await screen.findByRole("link", { name: "Hub" });
  await act(/** Flush effects after the published tree arrives. */ async () => { await Promise.resolve(); });
  expect(state.select).not.toHaveBeenCalled();
});

it("keeps an explicit Drafts passage chosen while the Triggers tab is open", /** Do not replace the stale URL when a reader chooses that passage after mount. */ async () => {
  const Reader = await loadSandboxReader();
  try {
    state.owner = true;
    const view = mountStaleUrl(Reader, "/tasks?section=sandboxes&tab=triggers&docs=results&docsBlock=score", sandboxesSummary.targets, "results", "score");
    await screen.findByRole("link", { name: "Hub" });
    state.currentSlug = "tasks";
    state.blockId = "tasks-new-task";
    window.history.replaceState(null, "", STALE_TRIGGER_URL);
    view.rerender(<QueryClientProvider client={view.client}><Reader slug="tasks" /></QueryClientProvider>);
    await act(/** Flush effects after the explicit passage selection. */ async () => { await Promise.resolve(); });
    expect(state.select).not.toHaveBeenCalled();
  } finally {
    unloadSandboxReader();
  }
});

it("keeps the open and URL write for a followed target already selected", /** Run the replace selection even when the followed target passage is already active. */ async () => {
  state.followedTarget = { key: "benchmarks", source: "/benchmarks", arrived: true };
  state.currentSlug = "guide";
  state.blockId = "section";
  state.pages.mockResolvedValue({ items: [{ ...summary, targets: [{ key: "benchmarks", block_id: "section" }] }], total: 1, offset: 0, limit: 100 });
  mount();
  await waitFor(/** Wait for the followed selection to run. */ () => expect(state.select).toHaveBeenCalledWith("guide", "section", "replace"));
});

it("replaces the retired link when an already open reader navigates onto it", /** Redirect when client navigation reaches the stale URL while the reader stays mounted. */ async () => {
  const Reader = await loadSandboxReader();
  try {
    state.owner = true;
    state.pathname = "/benchmarks";
    state.currentSlug = "results";
    state.blockId = "score";
    window.history.replaceState(null, "", "/benchmarks?docs=results&docsBlock=score");
    state.pages.mockResolvedValue({ items: [{ ...summary, id: "tasks", slug: "tasks", title: "Hub" }, sandboxesSummary], total: 2 });
    state.page.mockResolvedValue({ ...summary, slug: "results", blocks: [] });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const view = render(<QueryClientProvider client={client}><Reader slug="results" /></QueryClientProvider>);
    await screen.findByRole("link", { name: "Hub" });
    state.pathname = "/tasks";
    state.currentSlug = "tasks";
    state.blockId = "tasks-new-task";
    window.history.replaceState(null, "", STALE_TRIGGER_URL);
    view.rerender(<QueryClientProvider client={client}><Reader slug="tasks" /></QueryClientProvider>);
    await waitFor(/** Wait for the arrived retired URL to redirect once. */ () => expect(state.select).toHaveBeenCalledWith("sandboxes", "sandboxes-trig-head", "replace"));
  } finally {
    unloadSandboxReader();
  }
});

it("clears a prior TOC anchor highlight when following another section in the same guide", /** Clear stale anchorSelection on followedTarget, contextTarget, and popstate updates. */ async () => {
  state.pathname = "/tasks";
  state.currentSlug = "tasks";
  state.blockId = "tasks-my-benchmarks";
  const blocks = [
    { id: "tasks-build-with-agent", type: "heading", props: { level: 2 }, content: [{ type: "text", text: "Build with agent" }] },
    { id: "tasks-agent-traces", type: "heading", props: { level: 2 }, content: [{ type: "text", text: "Agent traces" }] },
    { id: "tasks-evals", type: "heading", props: { level: 2 }, content: [{ type: "text", text: "Evals" }] },
  ];
  const tasksSummary = {
    ...summary,
    id: "tasks",
    slug: "tasks",
    title: "Hub",
    targets: [
      { key: "tasks-agent-traces", block_id: "tasks-agent-traces" },
      { key: "tasks-evals", block_id: "tasks-evals" },
    ],
  };
  state.pages.mockResolvedValue({ items: [tasksSummary], total: 1, offset: 0, limit: 100 });
  state.page.mockResolvedValue({ ...tasksSummary, blocks });
  state.select.mockImplementation((slug: string, blockId?: string) => {
    state.currentSlug = slug;
    state.blockId = blockId;
  });
  state.clearFollowedTarget.mockImplementation(() => { state.followedTarget = undefined; });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(<QueryClientProvider client={client}><DocsReader slug="tasks" /></QueryClientProvider>);
  const buildLink = await screen.findByRole("link", { name: "Build with agent" });
  const tracesLink = screen.getByRole("link", { name: "Agent traces" });
  const evalsLink = screen.getByRole("link", { name: "Evals" });

  fireEvent.click(buildLink);
  view.rerender(<QueryClientProvider client={client}><DocsReader slug="tasks" /></QueryClientProvider>);
  expect(buildLink.className).toContain("font-medium");

  state.followedTarget = { key: "tasks-agent-traces", source: "/tasks", arrived: true };
  view.rerender(<QueryClientProvider client={client}><DocsReader slug="tasks" /></QueryClientProvider>);
  await waitFor(() => expect(state.select).toHaveBeenCalledWith("tasks", "tasks-agent-traces", "replace"));
  view.rerender(<QueryClientProvider client={client}><DocsReader slug="tasks" /></QueryClientProvider>);
  expect(tracesLink.className).toContain("font-medium");
  expect(buildLink.className).not.toContain("font-medium");

  fireEvent.click(buildLink);
  view.rerender(<QueryClientProvider client={client}><DocsReader slug="tasks" /></QueryClientProvider>);
  expect(buildLink.className).toContain("font-medium");

  state.contextTarget = "tasks-evals";
  view.rerender(<QueryClientProvider client={client}><DocsReader slug="tasks" /></QueryClientProvider>);
  await waitFor(() => expect(state.select).toHaveBeenCalledWith("tasks", "tasks-evals", "replace", "automatic"));
  view.rerender(<QueryClientProvider client={client}><DocsReader slug="tasks" /></QueryClientProvider>);
  expect(evalsLink.className).toContain("font-medium");
  expect(buildLink.className).not.toContain("font-medium");

  state.contextTarget = undefined;
  fireEvent.click(buildLink);
  view.rerender(<QueryClientProvider client={client}><DocsReader slug="tasks" /></QueryClientProvider>);
  expect(buildLink.className).toContain("font-medium");

  // Unrelated popstate (same docs slug and blockId) preserves the reader's anchor selection.
  expect(screen.getByText("Section selected")).toBeInTheDocument();
  act(() => { window.dispatchEvent(new PopStateEvent("popstate")); });
  view.rerender(<QueryClientProvider client={client}><DocsReader slug="tasks" /></QueryClientProvider>);
  expect(screen.getByText("Section selected")).toBeInTheDocument();
  expect(buildLink.className).toContain("font-medium");

  state.blockId = "tasks-agent-traces";
  act(() => { window.dispatchEvent(new PopStateEvent("popstate")); });
  view.rerender(<QueryClientProvider client={client}><DocsReader slug="tasks" /></QueryClientProvider>);
  expect(tracesLink.className).toContain("font-medium");
  expect(buildLink.className).not.toContain("font-medium");
});
