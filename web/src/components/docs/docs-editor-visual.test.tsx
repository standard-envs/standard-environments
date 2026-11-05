import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeAll, afterAll, beforeEach, afterEach, describe, expect, it, vi } from "vitest";
import { ApiRequestError } from "@/data/client";
import type { DocsPage } from "@/data/docs-client";
import { DocsEditorVisual } from "./docs-editor-visual";

const api = vi.hoisted(() => ({ fetchDocsPage: vi.fn(), fetchDocsPageById: vi.fn(), fetchDocsPages: vi.fn(), saveDocsPage: vi.fn(), publishDocsPage: vi.fn(), fetchDocsHistory: vi.fn(), restoreDocsRevision: vi.fn(), createDocsPage: vi.fn(), seedDocsPages: vi.fn(), uploadDocsImage: vi.fn() }));
const editor = vi.hoisted(() => ({ document: [] as unknown[], replaceBlocks: vi.fn() }));
vi.mock("@/data/docs-client", () => api);
vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ capabilities: { isAdmin: true } }) }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: vi.fn(), push: vi.fn() }) }));
vi.mock("@blocknote/react", () => ({ useCreateBlockNote: () => editor, FilePanelController: () => null }));
vi.mock("@blocknote/ariakit", () => ({ BlockNoteView: ({ onChange }: { onChange: () => void }) => <button onClick={onChange}>Change content</button> }));

const page: DocsPage = { id: "page-1", slug: "guide", title: "Guide", parent_id: null, position: 0, revision_id: "revision-1", published_revision_id: null, blocks: [{ id: "intro", type: "heading", props: { level: 1 }, content: [{ type: "text", text: "Introduction" }] }], targets: [], updated_at: "2026-11-05T12:00:00Z" };
const nativeShowModal = Object.getOwnPropertyDescriptor(HTMLDialogElement.prototype, "showModal");
beforeAll(() => {
  /** Supply jsdom's missing dialog opening behavior; the browser owns focus trapping. */
  function showModal(this: HTMLDialogElement) { this.open = true; }
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", { configurable: true, value: showModal });
});
afterAll(() => { if (nativeShowModal) Object.defineProperty(HTMLDialogElement.prototype, "showModal", nativeShowModal); else Reflect.deleteProperty(HTMLDialogElement.prototype, "showModal"); });

/** Load the actual editor state machine with only the rich-text engine stubbed. */
async function load() { render(<DocsEditorVisual slug="guide" />); await screen.findByDisplayValue("Guide"); }

beforeEach(() => {
  vi.clearAllMocks();
  editor.document = page.blocks;
  api.fetchDocsPage.mockResolvedValue(page);
  api.fetchDocsPageById.mockResolvedValue({ ...page, slug: "renamed", revision_id: "revision-latest" });
  api.fetchDocsPages.mockResolvedValue({ items: [page], total: 1, offset: 0, limit: 100 });
  api.saveDocsPage.mockImplementation(async (_id: string, _revision: string, draft: unknown) => ({ ...page, ...(draft as object), revision_id: "revision-2" }));
  api.publishDocsPage.mockResolvedValue({ ...page, revision_id: "revision-2", published_revision_id: "revision-2" });
});
afterEach(() => vi.useRealTimers());

describe("documentation editor", () => {
  it("autosaves a private draft without publishing it", async () => {
    await load(); vi.useFakeTimers();
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Edited guide" } });
    await act(() => vi.advanceTimersByTimeAsync(950));
    expect(api.saveDocsPage).toHaveBeenCalledWith(page.id, "revision-1", expect.objectContaining({ title: "Edited guide" }));
    expect(api.publishDocsPage).not.toHaveBeenCalled();
    expect(screen.getByRole("status")).toHaveTextContent("Private draft saved");
  });

  it("keeps edits made during a save unsaved until their own revision is saved", async () => {
    await load();
    let resolve: (value: DocsPage) => void = () => {};
    api.saveDocsPage.mockReturnValueOnce(new Promise<DocsPage>((done) => { resolve = done; }));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "First edit" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Second edit" } });
    await act(async () => resolve({ ...page, title: "First edit", revision_id: "revision-2" }));
    expect(screen.getByRole("status")).toHaveTextContent("Unsaved changes");
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    await waitFor(() => expect(api.saveDocsPage).toHaveBeenLastCalledWith(page.id, "revision-2", expect.objectContaining({ title: "Second edit" })));
  });

  it("preserves local edits and stops autosaving after a revision conflict", async () => {
    await load(); api.saveDocsPage.mockRejectedValueOnce(new ApiRequestError("Draft changed", 409));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "My local guide" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    await screen.findByText(/Your local edits are preserved/);
    expect(screen.getByLabelText("Title")).toHaveValue("My local guide");
    expect(screen.getByRole("button", { name: "Publish" })).toBeDisabled();
    vi.useFakeTimers(); await act(() => vi.advanceTimersByTimeAsync(4000));
    expect(api.saveDocsPage).toHaveBeenCalledTimes(1);
  });

  it("saves the current local snapshot before an explicit publish", async () => {
    await load();
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Ready to share" } });
    fireEvent.click(screen.getByRole("button", { name: "Publish" }));
    await waitFor(() => expect(api.publishDocsPage).toHaveBeenCalledWith(page.id, "revision-2"));
    expect(api.saveDocsPage.mock.invocationCallOrder[0]).toBeLessThan(api.publishDocsPage.mock.invocationCallOrder[0]!);
    expect(await screen.findByText(/Readers can now see/)).toBeVisible();
  });

  it("recovers a renamed server draft by stable ID while keeping the chosen local edits", async () => {
    await load(); api.saveDocsPage.mockRejectedValueOnce(new ApiRequestError("Draft changed", 409));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Local title" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    fireEvent.click(await screen.findByRole("button", { name: "Save my version over latest draft" }));
    await waitFor(() => expect(api.saveDocsPage).toHaveBeenLastCalledWith(page.id, "revision-latest", expect.objectContaining({ title: "Local title" })));
    expect(api.fetchDocsPageById).toHaveBeenCalledWith(page.id, "draft");
  });

  it("restores a historical revision as a private draft without publishing", async () => {
    await load();
    api.fetchDocsHistory.mockResolvedValue({ items: [{ ...page, id: "old-revision", page_id: page.id, title: "Earlier guide", created_at: "2026-11-04T10:00:00Z", created_by: "operator" }], total: 1 });
    api.restoreDocsRevision.mockResolvedValue({ ...page, title: "Earlier guide", revision_id: "restored-revision" });
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    fireEvent.click(await screen.findByRole("button", { name: /Earlier guide/ }));
    fireEvent.click(screen.getByRole("button", { name: "Restore as draft" }));
    await waitFor(() => expect(api.restoreDocsRevision).toHaveBeenCalledWith(page.id, page.revision_id, "old-revision"));
    expect(api.publishDocsPage).not.toHaveBeenCalled();
  });

  it("protects unsaved changes on browser exit and app navigation", async () => {
    await load();
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Unsaved" } });
    const unload = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(unload); expect(unload.defaultPrevented).toBe(true);
    vi.spyOn(window, "confirm").mockReturnValue(false);
    const navigate = new MouseEvent("click", { bubbles: true, cancelable: true });
    screen.getByRole("link", { name: /Close editor/ }).dispatchEvent(navigate);
    expect(navigate.defaultPrevented).toBe(true);
  });
});
