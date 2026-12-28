import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DocsPage, DocsPageSummary } from "@/data/docs-client";
import { DocsBlocks } from "./docs-blocks";
import { DocsDiscussion } from "./docs-discussion";
import { DocsFeedbackQueue, DocsProposalForm, DocsProposals } from "./docs-feedback";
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
vi.mock("next/navigation", /** Provide the navigation test mock. */ () => ({ useRouter: /** Return the mocked router. */ () => ({ push: state.push }), usePathname: /** Return the mocked pathname. */ () => "/benchmarks", useSearchParams: /** Return the current query parameters. */ () => new URLSearchParams(window.location.search) }));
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

it("keeps discussion controls on toggle headings and their children", /** Preserve discussion alongside native toggle behavior. */ () => {
  const select = vi.fn();
  const { container } = render(<DocsBlocks blocks={[{ id: "heading", type: "heading", props: { level: 1, isToggleable: true }, content: [{ type: "text", text: "Heading" }], children: [{ id: "child", type: "paragraph", content: [{ type: "text", text: "Child" }] }] }]} onBlockClick={select} />);
  const details = container.querySelector("details")!;
  fireEvent.click(screen.getByRole("button", { name: "Discuss this heading block" }));
  expect(select).toHaveBeenCalledWith("heading");
  expect(details).toHaveAttribute("open");
  fireEvent.click(screen.getByRole("button", { name: "Discuss this paragraph block" }));
  expect(select).toHaveBeenCalledWith("child");
  fireEvent.click(details.querySelector("summary")!);
  expect(details).not.toHaveAttribute("open");
});

it("keeps discussion controls on semantic list items", /** Preserve block discussion while rendering real list markup. */ () => {
  const select = vi.fn();
  render(<DocsBlocks blocks={[{ id: "bullet", type: "bulletListItem", content: [{ type: "text", text: "Item" }] }]} onBlockClick={select} />);
  expect(screen.getByRole("list")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Discuss this bulletListItem block" }));
  expect(select).toHaveBeenCalledWith("bullet");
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

  it("reads Unnamed for a comment author who saved no name", /** A comment author with no saved name reads Unnamed. */ async () => {
    state.request.mockResolvedValue({ items: [{ ...comment(), author_name: null }], total: 1, offset: 0, limit: 30 });
    mount(<DocsDiscussion page={page()} onLocate={vi.fn()} />);
    fireEvent.click(await screen.findByRole("button", { name: "Discussion (1)" }));
    expect(await screen.findByText("Unnamed")).toBeVisible();
    expect(screen.queryByText("Contributor")).toBeNull();
  });

  it("does not allow replies to resolved threads", /** Keep resolved replies out of the review queue. */ async () => {
    state.request.mockResolvedValue({ items: [{ ...comment(), resolved: true }], total: 1, offset: 0, limit: 30 });
    mount(<DocsDiscussion page={page()} onLocate={vi.fn()} open />);
    expect(await screen.findByText("Resolved")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Reply" })).toBeNull();
  });

  it("shows new-page route and placement before review", /** Expose the placement an operator will approve. */ async () => {
    state.request.mockResolvedValue({ items: [{ ...proposal(), kind: "new_page", page_id: null, base_revision_id: null, target_block_id: null, title: "New guide", slug: "new-guide", parent_id: "page-id", position: 3 }], total: 1, offset: 0, limit: 30 });
    mount(<DocsProposals pages={[summary()]} />);
    expect(await screen.findByText("Slug: new-guide")).toBeVisible();
    expect(screen.getByText("Parent: Guide")).toBeVisible();
    expect(screen.getByText("Position: 3")).toBeVisible();
  });

  it("submits the selected root comment with the current revision and offsets", /** Preserve the exact anchored root payload. */ async () => {
    mount(<DocsDiscussion page={page()} anchor={{ block_id: "section", quote: "First", start: 0, end: 5 }} onLocate={vi.fn()} open />);
    fireEvent.change(screen.getByLabelText("Comment on selected section"), { target: { value: "Clarify this" } });
    fireEvent.click(screen.getByRole("button", { name: "Post comment" }));
    await waitFor(/** Wait for the root comment request. */ () => expect(state.request).toHaveBeenCalledWith("/pages/page-id/comments", expect.objectContaining({ method: "POST" })));
    const call = state.request.mock.calls.find(/** Find the root comment write. */ (entry) => entry[1]?.method === "POST");
    expect(JSON.parse(call![1].body)).toEqual({ revision_id: "revision-current", block_id: "section", quote: "First", start: 0, end: 5, body: "Clarify this" });
  });

  it("submits anchored replacement and new-page suggestion payloads", /** Keep both suggestion shapes tied to the selected page. */ async () => {
    mount(<DocsProposalForm page={page()} blockId="section" />);
    fireEvent.click(screen.getByText("Suggest a change or new page"));
    fireEvent.change(screen.getByLabelText("Suggestion type"), { target: { value: "replace" } });
    fireEvent.change(screen.getByLabelText("Suggested text"), { target: { value: "Updated section" } });
    fireEvent.click(screen.getByRole("button", { name: "Submit suggestion" }));
    await waitFor(/** Wait for the replacement request. */ () => expect(state.request).toHaveBeenCalledWith("/proposals", expect.objectContaining({ method: "POST" })));
    const first = state.request.mock.calls.find(/** Find the replacement write. */ (entry) => entry[1]?.method === "POST");
    expect(JSON.parse(first![1].body)).toMatchObject({ kind: "replace", page_id: "page-id", base_revision_id: "revision-current", target_block_id: "section", blocks: [{ id: "section", type: "paragraph", content: [{ text: "Updated section" }] }] });
    await waitFor(/** Wait until the first suggestion clears. */ () => expect(screen.getByLabelText("Suggested text")).toHaveValue(""));
    fireEvent.change(screen.getByLabelText("Suggestion type"), { target: { value: "new_page" } });
    fireEvent.change(screen.getByLabelText("Page title"), { target: { value: "Next guide" } });
    fireEvent.change(screen.getByLabelText("Page slug"), { target: { value: "next-guide" } });
    fireEvent.change(screen.getByLabelText("Suggested text"), { target: { value: "New guide content" } });
    fireEvent.click(screen.getByRole("button", { name: "Submit suggestion" }));
    await waitFor(/** Wait for both suggestion writes. */ () => expect(state.request.mock.calls.filter(/** Select suggestion writes. */ (entry) => entry[1]?.method === "POST")).toHaveLength(2));
    const writes = state.request.mock.calls.filter(/** Select suggestion writes. */ (entry) => entry[1]?.method === "POST");
    expect(JSON.parse(writes[1][1].body)).toMatchObject({ kind: "new_page", title: "Next guide", slug: "next-guide", parent_id: "page-id", blocks: [{ type: "paragraph", content: [{ text: "New guide content" }] }] });
  });

  it("shows a draft hierarchy failure instead of an empty queue", /** Distinguish an unavailable draft list from no drafts. */ async () => {
    state.pages.mockImplementation(/** Fail only the operator draft request. */ async (view: string) => {
      if (view === "draft") throw new Error("Draft list unavailable");
      return { items: [summary()], total: 1, offset: 0, limit: 100 };
    });
    mount(<DocsReader slug="guide" />);
    fireEvent.click(await screen.findByRole("button", { name: "Feedback queue" }));
    expect(await screen.findByText("Draft list unavailable")).toBeVisible();
    expect(screen.queryByText("No draft pages yet.")).not.toBeInTheDocument();
  });

  it("does not fetch or render suggestions while discussion is collapsed", /** Defer untrusted proposal rendering until the reader opens discussion. */ async () => {
    mount(<DocsReader slug="guide" />);
    await screen.findByRole("heading", { name: "Guide" });
    expect(state.request.mock.calls.filter(/** Find suggestion-list requests. */ (call) => call[0].startsWith("/proposals"))).toHaveLength(0);
    expect(screen.queryByText("Suggested section")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Discussion (0)" }));
    expect(await screen.findByRole("button", { name: "Show suggested content" })).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Show suggested content" }));
    expect(await screen.findByText("Suggested section")).toBeVisible();
  });

  it("captures selection changes when keyboard events do not target the article", /** Track caret-browsing selections emitted at the document level. */ async () => {
    mount(<DocsReader slug="guide" />);
    const text = await screen.findByRole("heading", { name: "First section" });
    const node = document.createTreeWalker(text, NodeFilter.SHOW_TEXT).nextNode()!;
    const range = document.createRange(); range.setStart(node, 0); range.setEnd(node, 5);
    const selection = window.getSelection()!; selection.removeAllRanges(); selection.addRange(range);
    fireEvent(document, new Event("selectionchange"));
    expect(screen.getByText("Highlighted text selected")).toBeVisible();
    selection.removeAllRanges();
  });

  it("captures keyboard highlights and clears a stale anchor for cross-block selections", /** Prevent an invalid selection from retaining an older anchor. */ async () => {
    state.page.mockResolvedValue({ ...page(), blocks: [
      { id: "one", type: "paragraph", content: [{ type: "text", text: "First" }] },
      { id: "two", type: "paragraph", content: [{ type: "text", text: "Second" }] },
    ] });
    const { container } = mount(<DocsReader slug="guide" />);
    await screen.findByText("First");
    const content = container.querySelectorAll("[data-doc-block-content]");
    const selection = window.getSelection()!;
    const firstText = document.createTreeWalker(content[0], NodeFilter.SHOW_TEXT).nextNode()!;
    const secondText = document.createTreeWalker(content[1], NodeFilter.SHOW_TEXT).nextNode()!;
    const first = document.createRange(); first.setStart(firstText, 0); first.setEnd(firstText, 5);
    selection.removeAllRanges(); selection.addRange(first); fireEvent.mouseUp(content[0]);
    expect(screen.getByText("Highlighted text selected")).toBeVisible();
    const crossing = document.createRange(); crossing.setStart(firstText, 0); crossing.setEnd(secondText, 6);
    selection.removeAllRanges(); selection.addRange(crossing); fireEvent.mouseUp(content[1]);
    expect(screen.queryByText("Highlighted text selected")).not.toBeInTheDocument();
    const keyboard = document.createRange(); keyboard.setStart(secondText, 0); keyboard.setEnd(secondText, 6);
    selection.removeAllRanges(); selection.addRange(keyboard); fireEvent.keyUp(content[1], { key: "Shift" });
    expect(screen.getByText("Highlighted text selected")).toBeVisible();
    selection.removeAllRanges();
  });

  it("keeps unsent comment text when the selected passage changes", /** Preserve a comment draft while its anchor changes. */ async () => {
    const { client, rerender } = mount(<DocsDiscussion page={page()} anchor={{ block_id: "one" }} onLocate={vi.fn()} open />);
    fireEvent.change(screen.getByLabelText("Comment on selected section"), { target: { value: "Keep my draft" } });
    rerender(<QueryClientProvider client={client}><DocsDiscussion page={page()} anchor={{ block_id: "two" }} onLocate={vi.fn()} open /></QueryClientProvider>);
    expect(screen.getByLabelText("Comment on selected section")).toHaveValue("Keep my draft");
  });

  it("requires a new passage selection after the published revision changes", /** Do not silently submit a passage draft as a page comment. */ async () => {
    const { client } = mount(<DocsReader slug="guide" />);
    await screen.findByRole("heading", { name: "Guide" });
    fireEvent.click(screen.getByRole("button", { name: "Discuss this heading block" }));
    fireEvent.change(screen.getByLabelText("Comment on selected section"), { target: { value: "Keep this passage draft" } });
    act(/** Update the published revision while the draft is open. */ () => { client.setQueryData(["docs", "page", "guide", "published", "reader"], page("revision-newer")); });
    expect(await screen.findByText(/select the section again/i)).toBeVisible();
    expect(screen.getByLabelText("Comment on selected section")).toHaveValue("Keep this passage draft");
    expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
  });

  it("keeps outline-selected comments tied to their published revision", /** Treat outline and highlighted passages consistently. */ async () => {
    const { client } = mount(<DocsReader slug="guide" />);
    await screen.findByRole("heading", { name: "Guide" });
    fireEvent.click(screen.getByRole("link", { name: "First section" }));
    fireEvent.click(screen.getByRole("button", { name: "Discussion (0)" }));
    fireEvent.change(screen.getByLabelText("Comment on selected section"), { target: { value: "Outline draft" } });
    act(/** Publish a new guide revision. */ () => { client.setQueryData(["docs", "page", "guide", "published", "reader"], page("revision-newer")); });
    expect(await screen.findByText(/select the section again/i)).toBeVisible();
    expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
  });

  it("renders only one suggestion on demand and shows diagrams as source", /** Bound rendering work from untrusted suggestions. */ async () => {
    const diagram = /** Build one untrusted diagram suggestion. */ (id: string, text: string) => ({ ...proposal(), id, blocks: [{ id: `${id}-block`, type: "codeBlock", props: { language: "mermaid" }, content: [{ type: "text", text }] }] });
    state.request.mockResolvedValue({ items: [diagram("one", "flowchart LR; A-->B"), diagram("two", "flowchart LR; C-->D")], total: 2, offset: 0, limit: 30 });
    mount(<DocsProposals />);
    const buttons = await screen.findAllByRole("button", { name: "Show suggested content" });
    expect(screen.queryByText("flowchart LR; A-->B")).toBeNull();
    fireEvent.click(buttons[0]);
    expect(screen.getByText("flowchart LR; A-->B").closest("pre")).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show suggested content" }));
    expect(screen.queryByText("flowchart LR; A-->B")).toBeNull();
    expect(screen.getByText("flowchart LR; C-->D").closest("pre")).not.toBeNull();
  });

  it("keeps a comment draft when its passage changes during submission", /** A pending post cannot clear a newly retargeted draft. */ async () => {
    let finish!: (value: unknown) => void;
    state.request.mockImplementation(/** Hold the comment write open. */ (path: string, init?: RequestInit) => init?.method === "POST" ? new Promise(/** Capture the pending resolver. */ (resolve) => { finish = resolve; }) : Promise.resolve({ items: [], total: 0, offset: 0, limit: 30 }));
    const { client, rerender } = mount(<DocsDiscussion page={page()} anchor={{ block_id: "one" }} onLocate={vi.fn()} open />);
    fireEvent.change(screen.getByLabelText("Comment on selected section"), { target: { value: "Retargeted comment" } });
    fireEvent.click(screen.getByRole("button", { name: "Post comment" }));
    await waitFor(/** Wait for the first post. */ () => expect(state.request).toHaveBeenCalledWith("/pages/page-id/comments", expect.objectContaining({ method: "POST" })));
    rerender(<QueryClientProvider client={client}><DocsDiscussion page={page()} anchor={{ block_id: "two" }} onLocate={vi.fn()} open /></QueryClientProvider>);
    await act(/** Complete the earlier post. */ async () => finish({}));
    expect(screen.getByLabelText("Comment on selected section")).toHaveValue("Retargeted comment");
  });

  it("keeps a suggestion draft when its section changes during submission", /** An earlier suggestion cannot erase the new section draft. */ async () => {
    let finish!: (value: unknown) => void;
    state.request.mockImplementation(/** Hold the suggestion write open. */ (path: string, init?: RequestInit) => init?.method === "POST" ? new Promise(/** Capture the pending resolver. */ (resolve) => { finish = resolve; }) : Promise.resolve({ items: [], total: 0, offset: 0, limit: 30 }));
    const { client, rerender } = mount(<DocsProposalForm page={page()} blockId="one" />);
    fireEvent.click(screen.getByText("Suggest a change or new page"));
    fireEvent.change(screen.getByLabelText("Suggested text"), { target: { value: "Retargeted suggestion" } });
    fireEvent.click(screen.getByRole("button", { name: "Submit suggestion" }));
    await waitFor(/** Wait for the first suggestion. */ () => expect(state.request).toHaveBeenCalledWith("/proposals", expect.objectContaining({ method: "POST" })));
    rerender(<QueryClientProvider client={client}><DocsProposalForm page={page()} blockId="two" /></QueryClientProvider>);
    await act(/** Complete the earlier suggestion. */ async () => finish({}));
    expect(screen.getByLabelText("Suggested text")).toHaveValue("Retargeted suggestion");
    expect(screen.queryByText("Suggestion submitted for review.")).not.toBeInTheDocument();
  });

  it("keeps newer comment text when an earlier submission finishes", /** Preserve text typed while the earlier comment is posting. */ async () => {
    let finish: (value: unknown) => void = /** Hold the pending comment response. */ () => {};
    state.request.mockImplementation(/** Hold only comment writes open. */ (path: string, init?: RequestInit) => init?.method === "POST" ? new Promise(/** Capture the pending resolver. */ (resolve) => { finish = resolve; }) : Promise.resolve({ items: [], total: 0, offset: 0, limit: 30 }));
    mount(<DocsDiscussion page={page()} onLocate={vi.fn()} open />);
    fireEvent.change(screen.getByLabelText("Comment on this page"), { target: { value: "First comment" } });
    fireEvent.click(screen.getByRole("button", { name: "Post comment" }));
    await waitFor(/** Wait until the comment is submitted. */ () => expect(state.request).toHaveBeenCalledWith("/pages/page-id/comments", expect.objectContaining({ method: "POST" })));
    fireEvent.change(screen.getByLabelText("Comment on this page"), { target: { value: "Newer comment" } });
    await act(/** Complete the earlier submission. */ async () => finish({}));
    expect(screen.getByLabelText("Comment on this page")).toHaveValue("Newer comment");
  });

  it("requires review before rebasing an unfinished suggestion", /** Keep the revision the contributor actually edited. */ async () => {
    const { client, rerender } = mount(<DocsProposalForm page={page()} blockId="section" />);
    fireEvent.click(screen.getByText("Suggest a change or new page"));
    fireEvent.change(screen.getByLabelText("Suggestion type"), { target: { value: "replace" } });
    fireEvent.change(screen.getByLabelText("Suggested text"), { target: { value: "My proposed replacement" } });
    rerender(<QueryClientProvider client={client}><DocsProposalForm page={page("revision-newer")} blockId="section" /></QueryClientProvider>);
    expect(await screen.findByText(/guide changed since you started/i)).toBeVisible();
    expect(screen.getByLabelText("Suggested text")).toHaveValue("My proposed replacement");
    expect(screen.getByRole("button", { name: "Submit suggestion" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Use current revision" }));
    fireEvent.click(screen.getByRole("button", { name: "Submit suggestion" }));
    await waitFor(/** Wait for the reviewed suggestion to be sent. */ () => expect(state.request).toHaveBeenCalledWith("/proposals", expect.objectContaining({ method: "POST" })));
    const posted = state.request.mock.calls.find(/** Find the suggestion write. */ (call) => call[1]?.method === "POST");
    expect(JSON.parse(posted![1].body).base_revision_id).toBe("revision-newer");
  });

  it("keeps newer suggestion text when an earlier submission finishes", /** Preserve a draft entered while a suggestion is posting. */ async () => {
    let finish: (value: unknown) => void = /** Hold the pending suggestion response. */ () => {};
    state.request.mockImplementation(/** Hold only suggestion writes open. */ (path: string, init?: RequestInit) => init?.method === "POST" ? new Promise(/** Capture the pending resolver. */ (resolve) => { finish = resolve; }) : Promise.resolve({ items: [], total: 0, offset: 0, limit: 30 }));
    mount(<DocsProposalForm page={page()} blockId="section" />);
    fireEvent.click(screen.getByText("Suggest a change or new page"));
    fireEvent.change(screen.getByLabelText("Suggested text"), { target: { value: "First suggestion" } });
    fireEvent.click(screen.getByRole("button", { name: "Submit suggestion" }));
    await waitFor(/** Wait until the suggestion is submitted. */ () => expect(state.request).toHaveBeenCalledWith("/proposals", expect.objectContaining({ method: "POST" })));
    fireEvent.change(screen.getByLabelText("Suggested text"), { target: { value: "Newer suggestion" } });
    await act(/** Complete the earlier submission. */ async () => finish({}));
    expect(screen.getByLabelText("Suggested text")).toHaveValue("Newer suggestion");
    await waitFor(/** Wait for the submitted mutation to settle. */ () => expect(screen.getByRole("button", { name: "Submit suggestion" })).toBeEnabled());
    expect(screen.queryByText("Suggestion submitted for review.")).not.toBeInTheDocument();
  });

  it("keeps a section anchor when a historical slug resolves to its canonical guide", /** Bind discussion to the resolved page rather than the old route alias. */ async () => {
    state.page.mockResolvedValue({ ...page(), slug: "canonical-guide" });
    mount(<DocsReader slug="old-guide" />);
    fireEvent.click(await screen.findByRole("button", { name: "Discuss this heading block" }));
    expect(screen.getByLabelText("Comment on selected section")).toBeVisible();
  });

  it("opens the comment composer only after its section icon is activated", /** Opens the comment composer only after its section icon is activated. */ async () => {
    mount(<DocsReader slug="guide" />);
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

  it("keeps the app return context through feedback editor links and acceptance", /** Preserve the originating workspace for feedback actions. */ async () => {
    const target = "/settings?tab=profile&docs=guide&docsBlock=section#security";
    const { unmount } = mount(<DocsFeedbackQueue pages={[summary()]} returnTo={target} />);
    const edit = await screen.findByRole("link", { name: "Edit Guide" });
    expect(new URL(edit.getAttribute("href")!, window.location.origin).searchParams.get("returnTo")).toBe(target);
    unmount();
    mount(<DocsProposals page={page()} returnTo={target} />);
    fireEvent.click(await screen.findByRole("button", { name: "Review suggestion" }));
    await waitFor(/** Wait for the guarded draft revision. */ () => expect(screen.getByRole("button", { name: "Accept into draft" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Accept into draft" }));
    await waitFor(/** Wait for the accepted editor navigation. */ () => expect(state.push).toHaveBeenCalled());
    expect(new URL(state.push.mock.calls.at(-1)![0], window.location.origin).searchParams.get("returnTo")).toBe(target);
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

  it("links Read published in the feedback queue to the in-app reader instead of the public /docs route", /** Keep operator comment inspection inside the authenticated reader. */ async () => {
    state.request.mockImplementation(/** Return one unresolved comment on the published guide. */ async (path: string) => (
      path.startsWith("/comments") ? { items: [comment()], total: 1, offset: 0, limit: 30 } : { items: [], total: 0, offset: 0, limit: 30 }
    ));
    mount(<DocsFeedbackQueue pages={[summary()]} publishedPages={[summary()]} />);
    expect(await screen.findByRole("link", { name: "Read published" })).toHaveAttribute("href", "/benchmarks?docs=guide&docsBlock=removed");
  });
});

it("drops cached private proposals when the same viewer loses operator access", /** Drops cached private proposals when the same viewer loses operator access. */ async () => {
  state.request.mockImplementation(/** Show private suggestions only to the operator fixture. */ async () => ({ items: state.admin ? [{ ...proposal(), blocks: [{ id: "private", type: "paragraph", content: [{ type: "text", text: "Operator-only suggestion" }] }] }] : [], total: state.admin ? 1 : 0, limit: 30, offset: 0 }));
  const view = mount(<DocsProposals />);
  fireEvent.click(await screen.findByRole("button", { name: "Show suggested content" }));
  expect(await screen.findByText("Operator-only suggestion")).toBeInTheDocument();
  state.admin = false;
  view.rerender(<QueryClientProvider client={view.client}><DocsProposals /></QueryClientProvider>);
  expect(screen.queryByText("Operator-only suggestion")).not.toBeInTheDocument();
  expect(await screen.findByText("No pending suggestions.")).toBeInTheDocument();
});
