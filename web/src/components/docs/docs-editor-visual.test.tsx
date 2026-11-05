import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeAll, afterAll, beforeEach, afterEach, describe, expect, it, vi } from "vitest";
import { ApiRequestError } from "@/data/client";
import type { DocsPage } from "@/data/docs-client";
import { DocsEditorVisual } from "./docs-editor-visual";
import { clearDocsRecovery, readDocsRecovery } from "./docs-editor-recovery";

const api = vi.hoisted(() => ({ fetchDocsPage: vi.fn(), fetchDocsPageById: vi.fn(), fetchDocsPages: vi.fn(), saveDocsPage: vi.fn(), publishDocsPage: vi.fn(), fetchDocsHistory: vi.fn(), restoreDocsRevision: vi.fn(), createDocsPage: vi.fn(), seedDocsPages: vi.fn(), uploadDocsImage: vi.fn() }));
const editor = vi.hoisted(() => ({ document: [] as unknown[], replaceBlocks: vi.fn(), insertBlocks: vi.fn(), getTextCursorPosition: () => ({ block: { id: "intro" } }) }));
const auth = vi.hoisted(() => ({ userId: "operator-a" }));
const router = vi.hoisted(() => ({ replace: vi.fn(), push: vi.fn() }));
vi.mock("@/data/docs-client", () => api);
vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ capabilities: { isAdmin: true }, identity: auth }) }));
vi.mock("next/navigation", () => ({ useRouter: () => router }));
vi.mock("@blocknote/react", () => ({ useCreateBlockNote: () => editor, FilePanelController: () => null }));
vi.mock("@blocknote/ariakit", () => ({ BlockNoteView: ({ onChange }: { onChange: () => void }) => <button onClick={onChange}>Change content</button> }));
vi.mock("./docs-diagram", () => ({ DocsDiagram: ({ code }: { code: string }) => <pre data-testid="diagram-preview">{code}</pre> }));

const page: DocsPage = { id: "10b8fe94-1e32-4e2c-85e3-d47e164462ad", slug: "guide", title: "Guide", parent_id: null, position: 0, revision_id: "revision-1", published_revision_id: null, blocks: [{ id: "intro", type: "heading", props: { level: 1 }, content: [{ type: "text", text: "Introduction" }] }], targets: [], updated_at: "2026-11-05T12:00:00Z" };
const nativeShowModal = Object.getOwnPropertyDescriptor(HTMLDialogElement.prototype, "showModal");
beforeAll(() => {
  /** Supply jsdom's missing dialog opening behavior; the browser owns focus trapping. */
  function showModal(this: HTMLDialogElement) { this.open = true; }
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", { configurable: true, value: showModal });
});
afterAll(() => { if (nativeShowModal) Object.defineProperty(HTMLDialogElement.prototype, "showModal", nativeShowModal); else Reflect.deleteProperty(HTMLDialogElement.prototype, "showModal"); });

/** Load the actual editor state machine with only the rich-text engine stubbed. */
async function load() { const mounted = render(<DocsEditorVisual slug="guide" />); await screen.findByDisplayValue("Guide"); return mounted; }

beforeEach(() => {
  vi.clearAllMocks();
  clearDocsRecovery(); auth.userId = "operator-a";
  editor.document = page.blocks;
  editor.insertBlocks.mockImplementation((blocks: object[]) => { editor.document = [...editor.document, ...blocks.map((block) => ({ ...block, id: "new-visual-block" }))]; });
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
    await waitFor(() => expect(readDocsRecovery(auth.userId, page.id)).toBeUndefined());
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

  it("recovers unsaved work after browser-history navigation unmounts the editor", async () => {
    const mounted = await load();
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Keep after Back" } });
    window.history.pushState(null, "", "/docs");
    window.dispatchEvent(new PopStateEvent("popstate"));
    mounted.unmount();
    api.fetchDocsPageById.mockResolvedValue(page);
    const recovered = render(<DocsEditorVisual slug={page.id} />);
    await screen.findByDisplayValue("Keep after Back");
    expect(screen.getByText("Recovered your unsaved local draft.")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    await waitFor(() => expect(readDocsRecovery(auth.userId, page.id)).toBeUndefined());
    recovered.unmount();
    render(<DocsEditorVisual slug={page.id} />);
    await screen.findByDisplayValue("Guide");
    expect(screen.queryByText("Recovered your unsaved local draft.")).not.toBeInTheDocument();
  });

  it("halts recovered work when the server revision changed during browser-history navigation", async () => {
    const mounted = await load();
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Local before Back" } });
    window.history.pushState(null, "", "/docs");
    window.dispatchEvent(new PopStateEvent("popstate"));
    mounted.unmount();
    api.fetchDocsPageById.mockResolvedValue({ ...page, title: "Another operator", revision_id: "server-new" });
    render(<DocsEditorVisual slug={page.id} />);
    await screen.findByDisplayValue("Local before Back");
    expect(screen.getByRole("button", { name: "Publish" })).toBeDisabled();
    vi.useFakeTimers(); await act(() => vi.advanceTimersByTimeAsync(3000));
    expect(api.saveDocsPage).not.toHaveBeenCalled();
    expect(screen.getByText(/Another operator changed this draft/)).toBeVisible();
  });

  it("keeps newer recovered edits when a save from the unmounted editor completes", async () => {
    const mounted = await load();
    let resolve: (value: DocsPage) => void = () => {};
    api.saveDocsPage.mockReturnValueOnce(new Promise<DocsPage>((done) => { resolve = done; }));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "First snapshot" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    mounted.unmount(); api.fetchDocsPageById.mockResolvedValue(page);
    const recovered = render(<DocsEditorVisual slug={page.id} />);
    await screen.findByDisplayValue("First snapshot");
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Newer local snapshot" } });
    await act(async () => resolve({ ...page, title: "First snapshot", revision_id: "saved-in-background" }));
    expect(readDocsRecovery(auth.userId, page.id)).toMatchObject({ draft: { title: "Newer local snapshot" }, baseRevisionId: "saved-in-background" });
    recovered.unmount();
    api.fetchDocsPageById.mockResolvedValue({ ...page, title: "First snapshot", revision_id: "saved-in-background" });
    render(<DocsEditorVisual slug={page.id} />);
    await screen.findByDisplayValue("Newer local snapshot");
    expect(screen.getByRole("button", { name: "Publish" })).toBeEnabled();
  });

  it("does not recover another identity's private edits or retain them after sign-out", async () => {
    const mounted = await load();
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Private to A" } });
    mounted.unmount(); auth.userId = "operator-b";
    const other = await load();
    expect(screen.queryByDisplayValue("Private to A")).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Private to B" } });
    other.unmount(); clearDocsRecovery();
    await load();
    expect(screen.queryByDisplayValue("Private to B")).not.toBeInTheDocument();
  });

  it("keeps a stable page ID route after an unpublished slug rename and reload", async () => {
    const mounted = await load();
    expect(window.location.pathname).toBe(`/docs/${page.id}/edit`);
    expect(screen.getByRole("link", { name: /Close editor/ })).toHaveAttribute("href", "/docs");
    fireEvent.change(screen.getByLabelText("URL slug"), { target: { value: "renamed-draft" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    await waitFor(() => expect(api.saveDocsPage).toHaveBeenCalledWith(page.id, page.revision_id, expect.objectContaining({ slug: "renamed-draft" })));
    mounted.unmount();
    api.fetchDocsPageById.mockResolvedValue({ ...page, slug: "renamed-draft", revision_id: "revision-2" });
    render(<DocsEditorVisual slug={page.id} />);
    await screen.findByDisplayValue("renamed-draft");
    expect(api.fetchDocsPageById).toHaveBeenLastCalledWith(page.id, "draft", expect.any(AbortSignal));
    expect(api.fetchDocsPage).toHaveBeenCalledTimes(1);
    expect(window.location.pathname).toBe(`/docs/${page.id}/edit`);
    expect(screen.getByRole("link", { name: /Close editor/ })).toHaveAttribute("href", "/docs");
  });

  it("opens a newly created page using its stable ID", async () => {
    api.createDocsPage.mockResolvedValue(page);
    render(<DocsEditorVisual slug="new" />);
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Guide" } });
    fireEvent.change(screen.getByLabelText("URL slug"), { target: { value: "guide" } });
    fireEvent.click(screen.getByRole("button", { name: "Create private draft" }));
    await waitFor(() => expect(router.replace).toHaveBeenCalledWith(`/docs/${page.id}/edit`));
  });

  it("opens the first newly imported draft using its stable ID", async () => {
    const imported = { ...page, id: "20b8fe94-1e32-4e2c-85e3-d47e164462ad" };
    api.seedDocsPages.mockResolvedValue({ created: [imported], skipped: 2 });
    render(<DocsEditorVisual slug="new" />);
    fireEvent.click(screen.getByRole("button", { name: "Import initial guides as drafts" }));
    await waitFor(() => expect(router.replace).toHaveBeenCalledWith(`/docs/${imported.id}/edit`));
    expect(api.fetchDocsPages).not.toHaveBeenCalled();
  });

  it("opens an existing private draft when every initial guide was already present", async () => {
    api.seedDocsPages.mockResolvedValue({ created: [], skipped: 3 });
    render(<DocsEditorVisual slug="new" />);
    fireEvent.click(screen.getByRole("button", { name: "Import initial guides as drafts" }));
    await waitFor(() => expect(router.replace).toHaveBeenCalledWith(`/docs/${page.id}/edit`));
    expect(api.fetchDocsPages).toHaveBeenCalledWith("draft");
  });

  it("saves changed BlockNote content from the editor change callback", async () => {
    await load();
    const changedBlocks = [{ id: "intro", type: "heading", props: { level: 1 }, content: [{ type: "text", text: "Changed in the editor" }] }];
    editor.document = changedBlocks;
    fireEvent.click(screen.getByRole("button", { name: "Change content" }));
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    await waitFor(() => expect(api.saveDocsPage).toHaveBeenCalledWith(page.id, "revision-1", expect.objectContaining({ blocks: changedBlocks })));
  });

  it("inserts a diagram after the selected block without replacing its stable identity", async () => {
    await load();
    fireEvent.click(screen.getByRole("button", { name: "Insert diagram" }));
    fireEvent.change(screen.getByLabelText("Diagram source"), { target: { value: "flowchart LR\nA[Task]-->B[Run]" } });
    fireEvent.click(screen.getByRole("button", { name: "Preview diagram" }));
    expect(screen.getByTestId("diagram-preview")).toHaveTextContent("A[Task]-->B[Run]");
    fireEvent.click(screen.getByRole("button", { name: "Insert into page" }));
    expect(editor.insertBlocks).toHaveBeenCalledWith([{ type: "codeBlock", props: { language: "mermaid" }, content: "flowchart LR\nA[Task]-->B[Run]" }], "intro", "after");
    expect(editor.document[0]).toEqual(page.blocks[0]);
    expect(screen.getByRole("button", { name: "Save draft" })).toBeEnabled();
  });

  it("uploads an image before inserting its authenticated asset URL", async () => {
    await load();
    const url = `/api/ge/docs/images/${"a".repeat(64)}`;
    const file = new File(["image"], "guide.png", { type: "image/png" });
    api.uploadDocsImage.mockResolvedValue(url);
    fireEvent.click(screen.getByRole("button", { name: "Insert image" }));
    fireEvent.change(screen.getByLabelText("Upload documentation image"), { target: { files: [file] } });
    await waitFor(() => expect(editor.insertBlocks).toHaveBeenCalledWith([{ type: "image", props: { url, name: "guide.png" } }], "intro", "after"));
    expect(api.uploadDocsImage).toHaveBeenCalledWith(file);
    expect(editor.document[0]).toEqual(page.blocks[0]);
  });
});
