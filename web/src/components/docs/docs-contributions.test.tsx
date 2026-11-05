import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DocsPage, DocsPageSummary } from "@/data/docs-client";
import { DocsBlocks } from "./docs-blocks";
import { DocsDiscussion } from "./docs-discussion";
import { DocsFeedbackQueue, DocsProposals } from "./docs-feedback";
import { DocsReader, selectedDocsAnchor } from "./docs-reader";
import type { DocsComment, DocsProposal } from "./docs-discussions-client";

const state = vi.hoisted(/** Create the request test state. */ () => ({
  admin: true, request: vi.fn(), page: vi.fn(), pages: vi.fn(), push: vi.fn(), select: vi.fn(), showInApp: vi.fn(),
  selectedSlug: "guide", blockId: undefined as string | undefined,
  contextTarget: undefined as string | undefined,
  contextValue: undefined as Record<string, unknown> | undefined,
  follow: false,
}));
vi.mock("@/lib/identity", /** Provide the identity test mock. */ () => ({ useIdentity: /** Return the mocked identity. */ () => ({ identity: { userId: "reader" }, capabilities: { isAdmin: state.admin } }) }));
vi.mock("@/lib/live-events", /** Provide the live events test mock. */ () => ({ useLiveSubjects: vi.fn() }));
vi.mock("next/navigation", /** Provide the navigation test mock. */ () => ({ useRouter: /** Return the mocked router. */ () => ({ push: state.push }), usePathname: /** Return the mocked pathname. */ () => "/benchmarks" }));
vi.mock("@/lib/docs-context", /** Provide the docs context test mock. */ () => ({ useDocs: /** Return the mocked docs. */ () => state.contextValue ?? ({ slug: state.selectedSlug, blockId: state.blockId, contextTarget: state.contextTarget, select: state.select, showInApp: state.showInApp, follow: state.follow }) }));
vi.mock("@/data/docs-client", /** Provide the docs client test mock. */ async (original) => ({ ...await original<typeof import("@/data/docs-client")>(), docsRequest: state.request, fetchDocsPage: state.page, fetchDocsPageById: state.page, fetchDocsPages: state.pages }));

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
    position: 0, status: "pending", created_at: "2026-11-05T12:00:00Z", author_id: "someone", author_name: "Sam", accepted_revision_id: null, decision_note: null, decided_by: null, decided_by_name: null, decided_at: null };
}

/** Mount event-driven readers without retries hiding a failed request. */
function mount(children: React.ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  clients.push(client);
  return { client, ...render(<QueryClientProvider client={client}>{children}</QueryClientProvider>) };
}
const clients: QueryClient[] = [];
afterEach(/** Release contributions fixtures after each test. */ () => { clients.splice(0).forEach(/** Clear each query client. */ (client) => client.clear()); });

beforeEach(/** Reset contributions fixtures before each test. */ () => {
  vi.resetAllMocks(); state.admin = true; state.selectedSlug = "guide"; state.blockId = undefined; state.contextTarget = undefined; state.contextValue = undefined; state.follow = false;
  state.page.mockResolvedValue(page());
  state.pages.mockResolvedValue({ items: [summary()], total: 1, limit: 100, offset: 0 });
  state.request.mockImplementation(/** Return the accepted page or the contribution list. */ async (path: string) => path.endsWith("/accept") ? page() : ({ items: path.startsWith("/proposals") ? [proposal()] : [], total: path.startsWith("/proposals") ? 1 : 0, limit: 30, offset: 0 }));
  window.history.replaceState(null, "", "/docs/guide");
  Element.prototype.scrollIntoView = vi.fn();
});

describe("passage selection", /** Group passage selection checks. */ () => {
  it("anchors selected Unicode text without counting Discuss controls", /** Anchors selected Unicode text without counting Discuss controls. */ () => {
    const { container } = render(<DocsBlocks blocks={[{ id: "p", type: "paragraph", content: [{ type: "text", text: "🙂 Repeat repeat" }] }]} onBlockClick={vi.fn()} />);
    const text = container.querySelector("p")!.firstChild!;
    const range = document.createRange(); range.setStart(text, 10); range.setEnd(text, 16);
    const selection = window.getSelection()!; selection.removeAllRanges(); selection.addRange(range);
    expect(selectedDocsAnchor(container, selection)).toEqual({ block_id: "p", quote: "repeat", start: 9, end: 15 });
    selection.removeAllRanges();
  });

  it("rejects a selection spanning multiple blocks", /** Rejects a selection spanning multiple blocks. */ () => {
    const { container } = render(<DocsBlocks blocks={[{ id: "one", type: "paragraph", content: [{ type: "text", text: "One" }] }, { id: "two", type: "paragraph", content: [{ type: "text", text: "Two" }] }]} />);
    const paragraphs = container.querySelectorAll("p");
    const range = document.createRange(); range.setStart(paragraphs[0].firstChild!, 0); range.setEnd(paragraphs[1].firstChild!, 3);
    const selection = window.getSelection()!; selection.removeAllRanges(); selection.addRange(range);
    expect(selectedDocsAnchor(container, selection)).toBeUndefined(); selection.removeAllRanges();
  });

});

describe("documentation contributions", /** Group documentation contributions checks. */ () => {
  it("keeps earlier text explicit and replies against the original thread revision", /** Keeps earlier text explicit and replies against the original thread revision. */ async () => {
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
    await waitFor(/** Wait for the reply request. */ () => expect(state.request).toHaveBeenCalledWith("/pages/page-id/comments", expect.objectContaining({ method: "POST" })));
    const posted = state.request.mock.calls.find(/** Find the posted reply request. */ (call) => call[1]?.method === "POST");
    expect(JSON.parse(posted![1].body)).toEqual({ revision_id: "revision-earlier", body: "My reply", parent_id: "comment-id" });
  });

  it("opens the comment composer only after its section icon is activated", /** Opens the comment composer only after its section icon is activated. */ async () => {
    mount(<DocsReader slug="guide" compact />);
    expect(await screen.findByRole("button", { name: "Discussion (0)" })).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("textbox", { name: "Comment on this page" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Discuss this heading block" }));
    expect(screen.getByRole("button", { name: "Discussion (0)" })).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("textbox", { name: "Comment on selected section" })).toBeVisible();
    expect(state.request.mock.calls.filter(/** Select requests that post comments. */ (call) => call[1]?.method === "POST")).toEqual([]);
  });

  it("blocks accepting a suggestion when the draft has changed", /** Blocks accepting a suggestion when the draft has changed. */ async () => {
    state.page.mockResolvedValue(page("revision-newer"));
    mount(<DocsProposals page={page()} />);
    fireEvent.click(await screen.findByRole("button", { name: "Review suggestion" }));
    expect(await screen.findByText(/draft has changed/)).toBeVisible();
    expect(screen.getByRole("button", { name: "Accept into draft" })).toBeDisabled();
  });

  it("accepts with the reviewed draft revision and invalidates published/draft readers", /** Accepts with the reviewed draft revision and invalidates published/draft readers. */ async () => {
    const { client } = mount(<DocsProposals page={page()} />);
    const invalidate = vi.spyOn(client, "invalidateQueries");
    fireEvent.click(await screen.findByRole("button", { name: "Review suggestion" }));
    await waitFor(/** Wait until accepting the reviewed draft is enabled. */ () => expect(screen.getByRole("button", { name: "Accept into draft" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Accept into draft" }));
    await waitFor(/** Wait for the guarded acceptance request. */ () => expect(state.request).toHaveBeenCalledWith("/proposals/proposal-id/accept", expect.objectContaining({ body: JSON.stringify({ expected_revision_id: "revision-current" }) })));
    await waitFor(/** Wait until documentation queries are invalidated. */ () => expect(invalidate).toHaveBeenCalledWith({ queryKey: ["docs"] }));
  });

  it("requires an explanation when rejecting a suggestion", /** Requires an explanation when rejecting a suggestion. */ async () => {
    mount(<DocsProposals page={page()} />);
    fireEvent.click(await screen.findByRole("button", { name: "Review suggestion" }));
    expect(screen.getByRole("button", { name: "Reject" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Reason for rejecting"), { target: { value: "This section already covers the setup." } });
    fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    await waitFor(/** Wait for the rejection request. */ () => expect(state.request).toHaveBeenCalledWith("/proposals/proposal-id/reject", expect.objectContaining({ body: JSON.stringify({ reason: "This section already covers the setup." }) })));
  });

  it("opens the returned private draft after accepting a new-page suggestion", /** Opens the returned private draft after accepting a new-page suggestion. */ async () => {
    const newPage = { ...proposal(), kind: "new_page", page_id: null, base_revision_id: null, target_block_id: null, title: "New guide", slug: "new-guide" };
    state.request.mockImplementation(/** Return the accepted draft or new-page suggestion. */ async (path: string) => path.endsWith("/accept") ? { ...page(), slug: "accepted-guide" } : { items: [newPage], total: 1, limit: 30, offset: 0 });
    mount(<DocsProposals />);
    fireEvent.click(await screen.findByRole("button", { name: "Review suggestion" }));
    fireEvent.click(screen.getByRole("button", { name: "Accept into draft" }));
    await waitFor(/** Wait for navigation to the accepted draft. */ () => expect(state.push).toHaveBeenCalledWith("/docs/page-id/edit"));
    expect(state.page).not.toHaveBeenCalled();
  });

  it("exposes unpublished imported drafts through explicit editor links", /** Exposes unpublished imported drafts through explicit editor links. */ async () => {
    state.request.mockResolvedValue({ items: [], total: 0, offset: 0, limit: 30 });
    mount(<DocsFeedbackQueue pages={[{ ...summary(), slug: "imported-guide", title: "Imported guide", published_revision_id: null }]} />);
    expect(screen.getByRole("link", { name: "Edit Imported guide" })).toHaveAttribute("href", "/docs/page-id/edit");
    expect(screen.getByText("Never published")).toBeVisible();
    await screen.findByText("No unresolved comments.");
  });
});

it("drops cached private proposals when the same viewer loses operator access", /** Drops cached private proposals when the same viewer loses operator access. */ async () => {
  state.request.mockImplementation(/** Show private suggestions only to the operator fixture. */ async () => ({ items: state.admin ? [{ ...proposal(), blocks: [{ id: "private", type: "paragraph", content: [{ type: "text", text: "Operator-only suggestion" }] }] }] : [], total: state.admin ? 1 : 0, limit: 30, offset: 0 }));
  const view = mount(<DocsProposals />);
  expect(await screen.findByText("Operator-only suggestion")).toBeInTheDocument();
  state.admin = false;
  view.rerender(<QueryClientProvider client={view.client}><DocsProposals /></QueryClientProvider>);
  expect(screen.queryByText("Operator-only suggestion")).not.toBeInTheDocument();
  expect(await screen.findByText("No pending suggestions.")).toBeInTheDocument();
});
