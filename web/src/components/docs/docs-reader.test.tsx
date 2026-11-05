import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useState } from "react";
import type { DocsPage, DocsPageSummary } from "@/data/docs-client";
import { DocsBlocks } from "./docs-blocks";
import { DocsDiscussion } from "./docs-discussion";
import { DocsFeedbackQueue, DocsProposals } from "./docs-feedback";
import { DocsReader, fetchDocsTree, selectedDocsAnchor } from "./docs-reader";
import type { DocsComment, DocsProposal } from "./docs-discussions-client";

const state = vi.hoisted(() => ({
  admin: true, request: vi.fn(), page: vi.fn(), pages: vi.fn(), push: vi.fn(), select: vi.fn(), showInApp: vi.fn(),
  selectedSlug: "guide", blockId: undefined as string | undefined,
  contextTarget: undefined as string | undefined,
  contextValue: undefined as Record<string, unknown> | undefined,
  follow: false,
}));
vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: "reader" }, capabilities: { isAdmin: state.admin } }) }));
vi.mock("@/lib/live-events", () => ({ useLiveSubjects: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: state.push }) }));
vi.mock("@/lib/docs-context", () => ({ useDocs: () => state.contextValue ?? ({ slug: state.selectedSlug, blockId: state.blockId, contextTarget: state.contextTarget, select: state.select, showInApp: state.showInApp, follow: state.follow }) }));
vi.mock("@/data/docs-client", async (original) => ({ ...await original<typeof import("@/data/docs-client")>(), docsRequest: state.request, fetchDocsPage: state.page, fetchDocsPageById: state.page, fetchDocsPages: state.pages }));

/** Keep fixtures identical to the persisted API envelopes. */
function page(revision = "revision-current"): DocsPage {
  return { id: "page-id", slug: "guide", title: "Guide", parent_id: null, position: 0, revision_id: revision,
    published_revision_id: revision, blocks: [{ id: "section", type: "heading", content: [{ type: "text", text: "First section" }] }], targets: [], updated_at: "2026-11-05T12:00:00Z" };
}

/** Metadata lists deliberately omit the stored document body. */
function summary(): DocsPageSummary {
  return { id: "page-id", slug: "guide", title: "Guide", parent_id: null, position: 0, revision_id: "revision-current", published_revision_id: "revision-current", targets: [], updated_at: "2026-11-05T12:00:00Z" };
}

/** Retain an old root revision for reply and earlier-text behavior. */
function comment(): DocsComment {
  return { id: "comment-id", page_id: "page-id", revision_id: "revision-earlier", block_id: "removed", quote: "Earlier quote", start: 0, end: 13,
    original_text: "Earlier quote", body: "Please clarify", parent_id: null, resolved: false, created_at: "2026-11-05T12:00:00Z", author_id: "someone", author_name: "Sam", anchor_status: "earlier" };
}

/** Describe a section suggestion against the publication the author read. */
function proposal(): DocsProposal {
  return { id: "proposal-id", page_id: "page-id", base_revision_id: "revision-current", kind: "replace", target_block_id: "section",
    blocks: [{ id: "section", type: "paragraph", content: [{ type: "text", text: "Suggested section" }] }], title: null, slug: null, parent_id: null,
    position: 0, status: "pending", created_at: "2026-11-05T12:00:00Z", author_id: "someone", author_name: "Sam", accepted_revision_id: null, decision_note: null };
}

/** Mount event-driven readers without retries hiding a failed request. */
function mount(children: React.ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  clients.push(client);
  return { client, ...render(<QueryClientProvider client={client}>{children}</QueryClientProvider>) };
}
const clients: QueryClient[] = [];
afterEach(() => { clients.splice(0).forEach((client) => client.clear()); });

beforeEach(() => {
  vi.resetAllMocks(); state.admin = true; state.selectedSlug = "guide"; state.blockId = undefined; state.contextTarget = undefined; state.contextValue = undefined; state.follow = false;
  state.page.mockResolvedValue(page());
  state.pages.mockResolvedValue({ items: [summary()], total: 1, limit: 100, offset: 0 });
  state.request.mockImplementation(async (path: string) => path.endsWith("/accept") ? page() : ({ items: path.startsWith("/proposals") ? [proposal()] : [], total: path.startsWith("/proposals") ? 1 : 0, limit: 30, offset: 0 }));
  window.history.replaceState(null, "", "/docs/guide");
  Element.prototype.scrollIntoView = vi.fn();
});

describe("documentation reader", () => {
  it("keeps one discussion through repeated Docs context toggles without posting comments", async () => {
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    /** Rerender the real reader with controlled shell state while preserving its mounted identity. */
    function Shell() {
      const [clicks, setClicks] = useState(0);
      state.contextValue = { slug: "guide", blockId: undefined, contextTarget: undefined, select: state.select, showInApp: state.showInApp, open: clicks % 2 === 0, follow: clicks % 2 === 1 };
      return <><button onClick={() => setClicks((value) => value + 1)}>Docs</button><DocsReader slug="guide" compact /></>;
    }
    mount(<Shell />);
    await screen.findByRole("region", { name: "Documentation discussion" });
    for (let index = 0; index < 8; index += 1) {
      fireEvent.click(screen.getByRole("button", { name: "Docs" }));
      expect(screen.getAllByRole("region", { name: "Documentation discussion" })).toHaveLength(1);
    }
    expect(errors.mock.calls.filter((call) => /same key|unique.*key/i.test(String(call[0])))).toEqual([]);
    expect(state.request.mock.calls.filter((call) => call[1]?.method === "POST")).toEqual([]);
  });

  it("loads the complete tree through sequential bounded pages", async () => {
    state.pages.mockResolvedValueOnce({ items: [summary()], total: 2, limit: 1, offset: 0 }).mockResolvedValueOnce({ items: [{ ...summary(), id: "child", parent_id: "page-id" }], total: 2, limit: 1, offset: 1 });
    expect(await fetchDocsTree("published")).toHaveLength(2);
    expect(state.pages.mock.calls.map((call) => call[2])).toEqual([0, 1]);
  });

  it("anchors selected Unicode text without counting Discuss controls", () => {
    const { container } = render(<DocsBlocks blocks={[{ id: "p", type: "paragraph", content: [{ type: "text", text: "🙂 Repeat repeat" }] }]} onBlockClick={vi.fn()} />);
    const text = container.querySelector("p")!.firstChild!;
    const range = document.createRange(); range.setStart(text, 10); range.setEnd(text, 16);
    const selection = window.getSelection()!; selection.removeAllRanges(); selection.addRange(range);
    expect(selectedDocsAnchor(container, selection)).toEqual({ block_id: "p", quote: "repeat", start: 9, end: 15 });
    selection.removeAllRanges();
  });

  it("rejects a selection spanning multiple blocks", () => {
    const { container } = render(<DocsBlocks blocks={[{ id: "one", type: "paragraph", content: [{ type: "text", text: "One" }] }, { id: "two", type: "paragraph", content: [{ type: "text", text: "Two" }] }]} />);
    const paragraphs = container.querySelectorAll("p");
    const range = document.createRange(); range.setStart(paragraphs[0].firstChild!, 0); range.setEnd(paragraphs[1].firstChild!, 3);
    const selection = window.getSelection()!; selection.removeAllRanges(); selection.addRange(range);
    expect(selectedDocsAnchor(container, selection)).toBeUndefined(); selection.removeAllRanges();
  });

  it("keeps section navigation inside the dock without replacing the app route", async () => {
    mount(<DocsReader slug="guide" />);
    fireEvent.click(await screen.findByRole("link", { name: "First section" }));
    expect(state.select).toHaveBeenCalledWith("guide", "section");
    expect(state.push).not.toHaveBeenCalled();
    expect(state.showInApp).not.toHaveBeenCalled();
    expect(screen.queryByRole("link", { name: "Full page" })).not.toBeInTheDocument();
  });

  it("shows guide navigation without opening a disclosure", async () => {
    mount(<DocsReader slug="guide" />);
    await screen.findByRole("heading", { name: "Guide" });
    const guideNavigation = await screen.findByRole("navigation", { name: "Documentation pages" });
    expect(guideNavigation).toBeVisible();
    expect(guideNavigation.closest("aside")).toHaveAttribute("data-collapsed", "false");
    expect(screen.queryByRole("button", { name: "Browse guides" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Collapse guide navigation" })).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("link", { name: "Guide" })).toHaveAttribute("aria-current", "page");
  });

  it("preserves the selected guide and app state across manual collapse and expansion", async () => {
    mount(<DocsReader slug="guide" />);
    const guide = await screen.findByRole("heading", { name: "Guide" });
    fireEvent.click(screen.getByRole("button", { name: "Collapse guide navigation" }));
    expect(screen.queryByRole("navigation", { name: "Documentation pages" })).not.toBeInTheDocument();
    expect(guide).toBeVisible();
    expect(state.select).not.toHaveBeenCalled();
    expect(state.showInApp).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Expand guide navigation" }));
    expect(await screen.findByRole("navigation", { name: "Documentation pages" })).toBeVisible();
    fireEvent.click(screen.getByRole("link", { name: "Guide" }));
    expect(state.select).toHaveBeenCalledWith("guide", undefined);
    expect(screen.getByRole("navigation", { name: "Documentation pages" })).toBeVisible();
    expect(state.showInApp).not.toHaveBeenCalled();
  });

  it("resolves a followed control through editor-assigned metadata after it loads", async () => {
    state.follow = true;
    let finish!: (value: unknown) => void;
    state.pages.mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
    mount(<DocsReader slug="guide" compact />);
    await waitFor(() => expect(state.pages).toHaveBeenCalled());
    act(() => { window.dispatchEvent(new CustomEvent("ge:docs-target", { detail: "benchmarks" })); });
    await act(async () => { finish({ items: [{ ...summary(), slug: "custom-guide", targets: [{ key: "benchmarks", block_id: "section" }] }], total: 1, limit: 100, offset: 0 }); });
    await waitFor(() => expect(state.select).toHaveBeenCalledWith("custom-guide", "section", "replace"));
    expect(state.showInApp).not.toHaveBeenCalled();
  });

  it("prefers the clicked section's registered app binding when following is enabled", async () => {
    state.follow = true;
    state.pages.mockResolvedValue({ items: [{ ...summary(), targets: [{ key: "benchmarks", block_id: null }, { key: "settings", block_id: "section" }] }], total: 1, limit: 100, offset: 0 });
    mount(<DocsReader slug="guide" compact />);
    fireEvent.click(await screen.findByRole("link", { name: "First section" }));
    expect(state.showInApp).toHaveBeenCalledWith("settings");
  });

  it("keeps an unbound section selected without revealing an unrelated app target", async () => {
    state.follow = true;
    state.pages.mockResolvedValue({ items: [{ ...summary(), targets: [{ key: "settings", block_id: "another-section" }] }], total: 1, limit: 100, offset: 0 });
    mount(<DocsReader slug="guide" compact />);
    fireEvent.click(await screen.findByRole("link", { name: "First section" }));
    expect(state.select).toHaveBeenCalledWith("guide", "section");
    expect(state.showInApp).not.toHaveBeenCalled();
  });

  it("honors initial route context while retaining explicit guide navigation", async () => {
    state.contextTarget = "benchmarks";
    state.pages.mockResolvedValue({ items: [{ ...summary(), slug: "custom-guide", targets: [{ key: "benchmarks", block_id: "section" }] }], total: 1, limit: 100, offset: 0 });
    mount(<DocsReader slug="guide" compact />);
    await waitFor(() => expect(state.select).toHaveBeenCalledWith("custom-guide", "section", "replace"));
  });

  it("searches metadata-only results and opens the matching guide", async () => {
    state.request.mockImplementation(async (path: string) => ({ items: path.startsWith("/search") ? [{ ...summary(), excerpt: "Matching content" }] : [], total: path.startsWith("/search") ? 1 : 0, limit: 100, offset: 0 }));
    mount(<DocsReader slug="guide" />);
    fireEvent.change(screen.getByLabelText("Search documentation"), { target: { value: "matching" } });
    fireEvent.click(screen.getByRole("button", { name: "Search" }));
    fireEvent.click(await screen.findByRole("button", { name: "Guide Matching content" }));
    expect(state.select).toHaveBeenCalledWith("guide", undefined);
    expect(state.push).not.toHaveBeenCalled();
  });
});

describe("documentation contributions", () => {
  it("keeps earlier text explicit and replies against the original thread revision", async () => {
    state.admin = false;
    state.request.mockResolvedValue({ items: [comment()], total: 1, offset: 0, limit: 30 });
    mount(<DocsDiscussion page={page()} onLocate={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: "Discussion (1)" }));
    expect(await screen.findByText(/Earlier text —/)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Resolve" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Go to section" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Reply" }));
    fireEvent.change(screen.getByLabelText("Reply"), { target: { value: "My reply" } });
    fireEvent.click(screen.getByRole("button", { name: "Post reply" }));
    await waitFor(() => expect(state.request).toHaveBeenCalledWith("/pages/page-id/comments", expect.objectContaining({ method: "POST" })));
    const posted = state.request.mock.calls.find((call) => call[1]?.method === "POST");
    expect(JSON.parse(posted![1].body)).toEqual({ revision_id: "revision-earlier", body: "My reply", parent_id: "comment-id" });
  });

  it("opens the comment composer only after its section icon is activated", async () => {
    mount(<DocsReader slug="guide" compact />);
    expect(await screen.findByRole("button", { name: "Discussion (0)" })).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("textbox", { name: "Comment on this page" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Discuss this heading block" }));
    expect(screen.getByRole("button", { name: "Discussion (0)" })).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("textbox", { name: "Comment on selected section" })).toBeVisible();
    expect(state.request.mock.calls.filter((call) => call[1]?.method === "POST")).toEqual([]);
  });

  it("blocks accepting a suggestion when the draft has changed", async () => {
    state.page.mockResolvedValue(page("revision-newer"));
    mount(<DocsProposals page={page()} />);
    fireEvent.click(await screen.findByRole("button", { name: "Review suggestion" }));
    expect(await screen.findByText(/draft has changed/)).toBeVisible();
    expect(screen.getByRole("button", { name: "Accept into draft" })).toBeDisabled();
  });

  it("accepts with the reviewed draft revision and invalidates published/draft readers", async () => {
    const { client } = mount(<DocsProposals page={page()} />);
    const invalidate = vi.spyOn(client, "invalidateQueries");
    fireEvent.click(await screen.findByRole("button", { name: "Review suggestion" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Accept into draft" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Accept into draft" }));
    await waitFor(() => expect(state.request).toHaveBeenCalledWith("/proposals/proposal-id/accept", expect.objectContaining({ body: JSON.stringify({ expected_revision_id: "revision-current" }) })));
    await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ["docs"] }));
  });

  it("requires an explanation when rejecting a suggestion", async () => {
    mount(<DocsProposals page={page()} />);
    fireEvent.click(await screen.findByRole("button", { name: "Review suggestion" }));
    expect(screen.getByRole("button", { name: "Reject" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Reason for rejecting"), { target: { value: "This section already covers the setup." } });
    fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    await waitFor(() => expect(state.request).toHaveBeenCalledWith("/proposals/proposal-id/reject", expect.objectContaining({ body: JSON.stringify({ reason: "This section already covers the setup." }) })));
  });

  it("opens the returned private draft after accepting a new-page suggestion", async () => {
    const newPage = { ...proposal(), kind: "new_page", page_id: null, base_revision_id: null, target_block_id: null, title: "New guide", slug: "new-guide" };
    state.request.mockImplementation(async (path: string) => path.endsWith("/accept") ? { ...page(), slug: "accepted-guide" } : { items: [newPage], total: 1, limit: 30, offset: 0 });
    mount(<DocsProposals />);
    fireEvent.click(await screen.findByRole("button", { name: "Review suggestion" }));
    fireEvent.click(screen.getByRole("button", { name: "Accept into draft" }));
    await waitFor(() => expect(state.push).toHaveBeenCalledWith("/docs/page-id/edit"));
    expect(state.page).not.toHaveBeenCalled();
  });

  it("exposes unpublished imported drafts through explicit editor links", async () => {
    state.request.mockResolvedValue({ items: [], total: 0, offset: 0, limit: 30 });
    mount(<DocsFeedbackQueue pages={[{ ...summary(), slug: "imported-guide", title: "Imported guide", published_revision_id: null }]} />);
    expect(screen.getByRole("link", { name: "Edit Imported guide" })).toHaveAttribute("href", "/docs/page-id/edit");
    expect(screen.getByText("Never published")).toBeVisible();
    await screen.findByText("No unresolved comments.");
  });
});

it("drops cached private proposals when the same viewer loses operator access", async () => {
  state.request.mockImplementation(async () => ({ items: state.admin ? [{ ...proposal(), blocks: [{ id: "private", type: "paragraph", content: [{ type: "text", text: "Operator-only suggestion" }] }] }] : [], total: state.admin ? 1 : 0, limit: 30, offset: 0 }));
  const view = mount(<DocsProposals />);
  expect(await screen.findByText("Operator-only suggestion")).toBeInTheDocument();
  state.admin = false;
  view.rerender(<QueryClientProvider client={view.client}><DocsProposals /></QueryClientProvider>);
  expect(screen.queryByText("Operator-only suggestion")).not.toBeInTheDocument();
  expect(await screen.findByText("No pending suggestions.")).toBeInTheDocument();
});
