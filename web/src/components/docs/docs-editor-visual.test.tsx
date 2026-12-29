import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeAll, afterAll, beforeEach, afterEach, describe, expect, it, vi } from "vitest";
import { ApiRequestError } from "@/data/client";
import type { DocsPage } from "@/data/docs-client";
import { DocsEditorVisual } from "./docs-editor-visual";
import { clearDocsRecovery, readDocsRecovery } from "./docs-editor-recovery";

const api = vi.hoisted(/** Create the fetch docs page test state. */ () => ({ fetchDocsPage: vi.fn(), fetchDocsPageById: vi.fn(), fetchDocsPages: vi.fn(), saveDocsPage: vi.fn(), publishDocsPage: vi.fn(), fetchDocsHistory: vi.fn(), restoreDocsRevision: vi.fn(), createDocsPage: vi.fn(), seedDocsPages: vi.fn(), uploadDocsImage: vi.fn(), uploadDocsMedia: vi.fn() }));
const editor = vi.hoisted(/** Create the replace blocks test state. */ () => ({ document: [] as unknown[], options: undefined as undefined | { resolveFileUrl?: (url: string) => Promise<string> }, replaceBlocks: vi.fn(), insertBlocks: vi.fn(), getTextCursorPosition: /** Return the selected block in the editor fixture. */ () => ({ block: { id: "intro" } }) }));
const auth = vi.hoisted(/** Hold the current operator identity. */ () => ({ userId: "operator-a" }));
const router = vi.hoisted(/** Create the replace test state. */ () => ({ replace: vi.fn(), push: vi.fn() }));
vi.mock("@/data/docs-client", /** Provide the docs client test mock. */ () => api);
vi.mock("@/lib/identity", /** Provide the identity test mock. */ () => ({ useIdentity: /** Return the mocked identity. */ () => ({ capabilities: { isAdmin: true }, identity: auth }) }));
vi.mock("next/navigation", /** Provide the navigation test mock. */ () => ({ useRouter: /** Return the mocked router. */ () => router, useSearchParams: /** Read the current editor query. */ () => new URLSearchParams(window.location.search) }));
vi.mock("@blocknote/react", /** Provide the react test mock. */ () => ({ useCreateBlockNote: /** Record the editor options and return the mocked editor. */ (options: typeof editor.options) => { editor.options = options; return editor; }, FilePanelController: /** Omit the file panel in this editor fixture. */ () => null }));
vi.mock("@blocknote/ariakit", /** Provide the ariakit test mock. */ () => ({ BlockNoteView: /** Expose a control that triggers the editor change callback. */ ({ onChange }: { onChange: () => void }) => <button onClick={onChange}>Change content</button> }));
vi.mock("./docs-diagram", /** Provide the docs diagram test mock. */ () => ({ DocsDiagram: /** Show the diagram source in the preview fixture. */ ({ code }: { code: string }) => <pre data-testid="diagram-preview">{code}</pre> }));

const page: DocsPage = { id: "10b8fe94-1e32-4e2c-85e3-d47e164462ad", slug: "guide", title: "Guide", parent_id: null, position: 0, revision_id: "revision-1", published_revision_id: null, blocks: [{ id: "intro", type: "heading", props: { level: 1 }, content: [{ type: "text", text: "Introduction" }] }], targets: [], updated_at: "2026-11-05T12:00:00Z" };
const nativeShowModal = Object.getOwnPropertyDescriptor(HTMLDialogElement.prototype, "showModal");
beforeAll(/** Install the editor test setup. */ () => {
  /** Supply jsdom's missing dialog opening behavior; the browser owns focus trapping. */
  function showModal(this: HTMLDialogElement) { this.open = true; }
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", { configurable: true, value: showModal });
});
afterAll(/** Restore the editor test setup. */ () => { if (nativeShowModal) Object.defineProperty(HTMLDialogElement.prototype, "showModal", nativeShowModal); else Reflect.deleteProperty(HTMLDialogElement.prototype, "showModal"); });

/** Load the actual editor state machine with only the rich-text engine stubbed. */
async function load() { const mounted = render(<DocsEditorVisual slug="guide" />); await screen.findByDisplayValue("Guide"); return mounted; }

beforeEach(/** Reset editor fixtures before each test. */ () => {
  vi.clearAllMocks();
  window.history.replaceState(null, "", "/docs/guide/edit");
  clearDocsRecovery(); auth.userId = "operator-a";
  editor.document = page.blocks;
  editor.insertBlocks.mockImplementation(/** Insert the fixture blocks into the editor. */ (blocks: object[]) => { editor.document = [...editor.document, ...blocks.map(/** Give each inserted fixture block a stable test ID. */ (block) => ({ ...block, id: "new-visual-block" }))]; });
  api.fetchDocsPage.mockResolvedValue(page);
  api.fetchDocsPageById.mockResolvedValue({ ...page, slug: "renamed", revision_id: "revision-latest" });
  api.fetchDocsPages.mockResolvedValue({ items: [page], total: 1, offset: 0, limit: 100 });
  api.saveDocsPage.mockImplementation(/** Return the saved draft fixture. */ async (_id: string, _revision: string, draft: unknown) => ({ ...page, ...(draft as object), revision_id: "revision-2" }));
  api.publishDocsPage.mockResolvedValue({ ...page, revision_id: "revision-2", published_revision_id: "revision-2" });
});
afterEach(/** Release editor fixtures after each test. */ () => vi.useRealTimers());

describe("documentation editor", /** Group documentation editor checks. */ () => {
  it("retries the complete draft hierarchy after a list request fails", /** Keep editing gated until the full hierarchy succeeds. */ async () => {
    api.fetchDocsPages.mockRejectedValueOnce(new Error("Hierarchy unavailable"));
    render(<DocsEditorVisual slug="guide" />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Hierarchy unavailable");
    const priorSignal = api.fetchDocsPages.mock.calls[0]![1] as AbortSignal;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(priorSignal.aborted).toBe(true);
    expect(await screen.findByDisplayValue("Guide")).toBeVisible();
    expect(api.fetchDocsPage).toHaveBeenCalledTimes(2);
    expect(api.fetchDocsPages).toHaveBeenCalledTimes(2);
  });

  it("returns to the original workspace after canonicalizing the editor URL", /** Retain the app query, fragment and selected passage. */ async () => {
    const target = "/benchmarks?q=final-docs-walk&docs=guide&docsBlock=intro#results";
    window.history.replaceState(null, "", `/docs/guide/edit?${new URLSearchParams({ returnTo: target })}`);
    await load();
    expect(screen.getByRole("link", { name: /Close editor/ })).toHaveAttribute("href", target);
    expect(new URLSearchParams(window.location.search).get("returnTo")).toBe(target);
  });

  it("ignores external editor return destinations", /** Prevent untrusted return links from leaving the app. */ async () => {
    window.history.replaceState(null, "", `/docs/guide/edit?${new URLSearchParams({ returnTo: "//evil.example/" })}`);
    await load();
    expect(screen.getByRole("link", { name: /Close editor/ })).toHaveAttribute("href", "/benchmarks?docs=");
  });

  it("autosaves a private draft without publishing it", /** Autosaves a private draft without publishing it. */ async () => {
    await load(); vi.useFakeTimers();
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Edited guide" } });
    await act(/** Advance the test clock inside React. */ () => vi.advanceTimersByTimeAsync(950));
    expect(api.saveDocsPage).toHaveBeenCalledWith(page.id, "revision-1", expect.objectContaining({ title: "Edited guide" }));
    expect(api.publishDocsPage).not.toHaveBeenCalled();
    expect(screen.getByRole("status")).toHaveTextContent("Private draft saved");
  });

  it("keeps edits made during a save unsaved until their own revision is saved", /** Keeps edits made during a save unsaved until their own revision is saved. */ async () => {
    await load();
    let resolve: (value: DocsPage) => void = /** Hold a resolver until the save request starts. */ () => {};
    api.saveDocsPage.mockReturnValueOnce(new Promise<DocsPage>(/** Retain the resolver for the pending request. */ (done) => { resolve = done; }));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "First edit" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Second edit" } });
    await act(/** Resolve the pending request inside React. */ async () => resolve({ ...page, title: "First edit", revision_id: "revision-2" }));
    expect(screen.getByRole("status")).toHaveTextContent("Unsaved changes");
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    await waitFor(/** Wait for the expected draft save request. */ () => expect(api.saveDocsPage).toHaveBeenLastCalledWith(page.id, "revision-2", expect.objectContaining({ title: "Second edit" })));
  });

  it("preserves local edits and stops autosaving after a revision conflict", /** Preserves local edits and stops autosaving after a revision conflict. */ async () => {
    await load(); api.saveDocsPage.mockRejectedValueOnce(new ApiRequestError("Draft changed", 409));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "My local guide" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    await screen.findByText(/Your local edits are preserved/);
    expect(screen.getByLabelText("Title")).toHaveValue("My local guide");
    expect(screen.getByRole("button", { name: "Publish" })).toBeDisabled();
    vi.useFakeTimers(); await act(/** Advance the test clock inside React. */ () => vi.advanceTimersByTimeAsync(4000));
    expect(api.saveDocsPage).toHaveBeenCalledTimes(1);
  });

  it("keeps a recovery download alive through browser handoff", /** Release exported recovery only after the click is handed off. */ async () => {
    await load();
    api.saveDocsPage.mockRejectedValueOnce(new ApiRequestError("Draft changed", 409));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Local version" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    await screen.findByText(/Your local edits are preserved/);
    const originalCreate = URL.createObjectURL; const originalRevoke = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn(/** Return a temporary recovery URL. */ () => "blob:recovery");
    URL.revokeObjectURL = vi.fn();
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(/** Avoid navigation in jsdom. */ () => {});
    try {
      vi.useFakeTimers();
      fireEvent.click(screen.getByRole("button", { name: "Download local draft" }));
      expect(URL.revokeObjectURL).not.toHaveBeenCalled();
      await act(/** Let the browser handoff deadline elapse. */ () => vi.advanceTimersByTimeAsync(1000));
      expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:recovery");
    } finally { click.mockRestore(); URL.createObjectURL = originalCreate; URL.revokeObjectURL = originalRevoke; }
  });

  it("saves the current local snapshot before an explicit publish", /** Saves the current local snapshot before an explicit publish. */ async () => {
    await load();
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Ready to share" } });
    fireEvent.click(screen.getByRole("button", { name: "Publish" }));
    await waitFor(/** Wait for publication of the saved revision. */ () => expect(api.publishDocsPage).toHaveBeenCalledWith(page.id, "revision-2"));
    expect(api.saveDocsPage.mock.invocationCallOrder[0]).toBeLessThan(api.publishDocsPage.mock.invocationCallOrder[0]!);
    expect(await screen.findByText(/Readers can now see/)).toBeVisible();
  });

  it("saves the displayed version after a clean draft conflicts on publish", /** Keep the displayed version before retrying publication. */ async () => {
    await load();
    api.publishDocsPage.mockRejectedValueOnce(new ApiRequestError("Draft changed", 409));
    fireEvent.click(screen.getByRole("button", { name: "Publish" }));
    fireEvent.click(await screen.findByRole("button", { name: "Save my version over latest draft" }));
    await waitFor(/** Wait for the displayed draft to be saved against the new base. */ () => expect(api.saveDocsPage).toHaveBeenCalledWith(page.id, "revision-latest", expect.objectContaining({ title: "Guide" })));
    fireEvent.click(screen.getByRole("button", { name: "Publish" }));
    await waitFor(/** Publish only the newly saved local revision. */ () => expect(api.publishDocsPage).toHaveBeenLastCalledWith(page.id, "revision-2"));
  });

  it("waits for an earlier editor save before saving newer recovered edits", /** Serialize saves across a remount of the same editor. */ async () => {
    const mounted = await load();
    let finish: (value: DocsPage) => void = /** Retain the first request resolver. */ () => {};
    api.saveDocsPage.mockReturnValueOnce(new Promise<DocsPage>(/** Hold the first save open. */ (resolve) => { finish = resolve; }));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "First" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    mounted.unmount(); api.fetchDocsPageById.mockResolvedValue(page);
    render(<DocsEditorVisual slug={page.id} />);
    await screen.findByDisplayValue("First");
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Newer" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    expect(api.saveDocsPage).toHaveBeenCalledTimes(1);
    await act(/** Finish the earlier save before submitting newer changes. */ async () => finish({ ...page, title: "First", revision_id: "saved-in-background" }));
    await waitFor(/** Save the newer draft against the completed revision. */ () => expect(api.saveDocsPage).toHaveBeenLastCalledWith(page.id, "saved-in-background", expect.objectContaining({ title: "Newer" })));
  });

  it("halts safely when the revision cannot be checked after a 409", /** Keep local work when conflict verification fails. */ async () => {
    await load();
    api.fetchDocsPageById.mockRejectedValueOnce(new Error("Network unavailable"));
    api.saveDocsPage.mockRejectedValueOnce(new ApiRequestError("Draft changed", 409));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "My unsaved guide" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    expect(await screen.findByText(/Your local edits are preserved/)).toBeVisible();
    expect(screen.getByLabelText("Title")).toHaveValue("My unsaved guide");
    expect(screen.getByRole("button", { name: "Publish" })).toBeDisabled();
  });

  it("reports a validation 409 without treating it as a concurrent edit", /** Keep validation errors separate from revision conflicts. */ async () => {
    await load();
    api.fetchDocsPageById.mockResolvedValue(page);
    api.saveDocsPage.mockRejectedValueOnce(new ApiRequestError("this documentation slug is already in use", 409));
    fireEvent.change(screen.getByLabelText("URL slug"), { target: { value: "existing" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    expect(await screen.findByText("this documentation slug is already in use")).toBeVisible();
    expect(screen.queryByText(/The draft may have changed or could not be checked/)).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("URL slug"), { target: { value: "unique" } });
    expect(screen.getByRole("button", { name: "Save draft" })).toBeEnabled();
  });

  it("does not publish an earlier revision after a failed save", /** Retain unsaved work when publishing cannot save it. */ async () => {
    await load();
    api.saveDocsPage.mockRejectedValueOnce(new Error("Network unavailable"));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Unsaved changes" } });
    fireEvent.click(screen.getByRole("button", { name: "Publish" }));
    expect(await screen.findByText("Network unavailable")).toBeVisible();
    expect(api.publishDocsPage).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Title")).toHaveValue("Unsaved changes");
    expect(screen.getByText(/Autosave paused/)).toBeVisible();
  });

  it("uses the completed revision for edits made after an in-flight save finishes", /** Sync a mounted recovery editor after its earlier request completes. */ async () => {
    const mounted = await load();
    let finish: (value: DocsPage) => void = /** Retain the earlier save response. */ () => {};
    api.saveDocsPage.mockReturnValueOnce(new Promise<DocsPage>(/** Hold the earlier save response. */ (resolve) => { finish = resolve; }));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "First" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    mounted.unmount(); api.fetchDocsPageById.mockResolvedValue(page);
    // The clock stands still, or on a slow machine the recovered editor autosaves "First" again before the next edit.
    vi.useFakeTimers();
    render(<DocsEditorVisual slug={page.id} />);
    await act(/** Load the recovered editor. */ () => vi.advanceTimersByTimeAsync(0));
    expect(screen.getByDisplayValue("First")).toBeVisible();
    await act(/** Finish the earlier save while the recovered editor is open. */ async () => finish({ ...page, title: "First", revision_id: "saved-in-background" }));
    // The next edit must come after the editor took that save, so the next save uses its revision.
    expect(screen.getByText("Private draft saved")).toBeVisible();
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "After completion" } });
    await act(/** Save against the revision that just completed. */ async () => { fireEvent.click(screen.getByRole("button", { name: "Save draft" })); });
    expect(api.saveDocsPage).toHaveBeenLastCalledWith(page.id, "saved-in-background", expect.objectContaining({ title: "After completion" }));
  });

  it("recognizes the revision from its own save when reopening during the response", /** Do not misclassify a completed local save as another operator edit. */ async () => {
    const mounted = await load();
    let finish: (value: DocsPage) => void = /** Retain the earlier save response. */ () => {};
    api.saveDocsPage.mockReturnValueOnce(new Promise<DocsPage>(/** Hold the earlier save response. */ (resolve) => { finish = resolve; }));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Own saved version" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    mounted.unmount();
    api.fetchDocsPageById.mockResolvedValue({ ...page, title: "Own saved version", revision_id: "saved-in-background" });
    render(<DocsEditorVisual slug={page.id} />);
    await screen.findByDisplayValue("Own saved version");
    await act(/** Complete the save already reflected by the fresh page read. */ async () => finish({ ...page, title: "Own saved version", revision_id: "saved-in-background" }));
    expect(screen.queryByText(/The draft may have changed or could not be checked/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Publish" })).toBeEnabled();
  });

  it("recovers a renamed server draft by stable ID while keeping the chosen local edits", /** Recovers a renamed server draft by stable ID while keeping the chosen local edits. */ async () => {
    await load(); api.saveDocsPage.mockRejectedValueOnce(new ApiRequestError("Draft changed", 409));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Local title" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    fireEvent.click(await screen.findByRole("button", { name: "Save my version over latest draft" }));
    await waitFor(/** Wait for the expected draft save request. */ () => expect(api.saveDocsPage).toHaveBeenLastCalledWith(page.id, "revision-latest", expect.objectContaining({ title: "Local title" })));
    expect(api.fetchDocsPageById).toHaveBeenCalledWith(page.id, "draft");
    await waitFor(/** Wait until the saved recovery snapshot is cleared. */ () => expect(readDocsRecovery(auth.userId, page.id)).toBeUndefined());
  });

  it("waits for an earlier editor save before restoring history", /** Restore against the revision saved by the previous editor. */ async () => {
    const mounted = await load();
    let finish!: (value: DocsPage) => void;
    api.saveDocsPage.mockReturnValueOnce(new Promise<DocsPage>(/** Hold the previous editor save. */ (resolve) => { finish = resolve; }));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Local first" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    mounted.unmount(); api.fetchDocsPageById.mockResolvedValue(page);
    api.fetchDocsHistory.mockResolvedValue({ items: [{ ...page, id: "old-revision", page_id: page.id, title: "Earlier guide", created_at: "2026-11-04T10:00:00Z", created_by: "operator" }], total: 1 });
    api.restoreDocsRevision.mockResolvedValue({ ...page, title: "Earlier guide", revision_id: "restored" });
    vi.spyOn(window, "confirm").mockReturnValue(true);
    render(<DocsEditorVisual slug={page.id} />); await screen.findByDisplayValue("Local first");
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    fireEvent.click(await screen.findByRole("button", { name: /Earlier guide/ }));
    fireEvent.click(screen.getByRole("button", { name: "Restore as draft" }));
    expect(api.restoreDocsRevision).not.toHaveBeenCalled();
    await act(/** Complete the first editor's save. */ async () => finish({ ...page, title: "Local first", revision_id: "saved-first" }));
    await waitFor(/** Verify the restore uses the saved base revision. */ () => expect(api.restoreDocsRevision).toHaveBeenCalledWith(page.id, "saved-first", "old-revision"));
  });

  it("keeps recovered work when the earlier save fails before restore", /** A failed prior write must not restore against a stale revision. */ async () => {
    const mounted = await load(); let fail!: (reason: Error) => void;
    api.saveDocsPage.mockReturnValueOnce(new Promise<DocsPage>(/** Hold the previous save until restore begins. */ (_, reject) => { fail = reject; }));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Unsaved recovery" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    mounted.unmount(); api.fetchDocsPageById.mockResolvedValue(page);
    api.fetchDocsHistory.mockResolvedValue({ items: [{ ...page, id: "old-revision", page_id: page.id, title: "Earlier guide", created_at: "2026-11-04T10:00:00Z", created_by: "operator" }], total: 1 });
    vi.spyOn(window, "confirm").mockReturnValue(true);
    render(<DocsEditorVisual slug={page.id} />); await screen.findByDisplayValue("Unsaved recovery");
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    fireEvent.click(await screen.findByRole("button", { name: /Earlier guide/ }));
    fireEvent.click(screen.getByRole("button", { name: "Restore as draft" }));
    await act(/** Reject the earlier editor's pending save. */ async () => fail(new Error("Offline")));
    expect(await screen.findByText("The previous save failed. Retry saving your draft.")).toBeVisible();
    expect(api.restoreDocsRevision).not.toHaveBeenCalled();
    expect(screen.getByDisplayValue("Unsaved recovery")).toBeVisible();
  });

  it("does not request the same history page twice", /** Rapid clicks must not hide older revisions. */ async () => {
    await load(); let finish!: (value: unknown) => void;
    const revision = { ...page, id: "old-revision", page_id: page.id, title: "Earlier guide", created_at: "2026-11-04T10:00:00Z", created_by: "operator" };
    api.fetchDocsHistory.mockResolvedValueOnce({ items: [revision], total: 3 }).mockReturnValueOnce(new Promise(/** Hold the next history page. */ (resolve) => { finish = resolve; }));
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    const more = await screen.findByRole("button", { name: "Load earlier revisions" });
    fireEvent.click(more); fireEvent.click(more);
    expect(api.fetchDocsHistory).toHaveBeenCalledTimes(2);
    await act(/** Release the next history page. */ async () => finish({ items: [{ ...revision, id: "older" }], total: 3 }));
  });

  it("does not navigate back after creation finishes on an abandoned form", /** A pending create cannot override later navigation. */ async () => {
    let finish!: (value: DocsPage) => void;
    api.createDocsPage.mockReturnValueOnce(new Promise<DocsPage>(/** Hold creation while leaving. */ (resolve) => { finish = resolve; }));
    const mounted = render(<DocsEditorVisual slug="new" />);
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "New guide" } });
    fireEvent.change(screen.getByLabelText("URL slug"), { target: { value: "new-guide" } });
    fireEvent.click(screen.getByRole("button", { name: "Create private draft" }));
    mounted.unmount();
    await act(/** Finish creation after leaving. */ async () => finish(page));
    expect(router.replace).not.toHaveBeenCalled();
  });

  it("does not override an accepted link while creation is pending", /** Respect a navigation before the new page is created. */ async () => {
    let finish!: (value: DocsPage) => void;
    api.createDocsPage.mockReturnValueOnce(new Promise<DocsPage>(/** Hold creation during navigation. */ (resolve) => { finish = resolve; }));
    vi.spyOn(window, "confirm").mockReturnValue(true);
    render(<DocsEditorVisual slug="new" />);
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "New guide" } });
    fireEvent.change(screen.getByLabelText("URL slug"), { target: { value: "new-guide" } });
    fireEvent.click(screen.getByRole("button", { name: "Create private draft" }));
    fireEvent.click(screen.getByRole("link", { name: /Documentation/ }));
    await act(/** Complete creation after the navigation was accepted. */ async () => finish(page));
    expect(router.replace).not.toHaveBeenCalled();
  });

  it("does not insert an image after an accepted editor link", /** A pending upload must not alter recovery after navigation. */ async () => {
    await load(); let finish!: (value: string) => void;
    api.uploadDocsImage.mockReturnValueOnce(new Promise<string>(/** Hold upload while leaving. */ (resolve) => { finish = resolve; }));
    fireEvent.change(screen.getByLabelText("Upload documentation image"), { target: { files: [new File(["image"], "guide.png", { type: "image/png" })] } });
    fireEvent.click(screen.getByRole("link", { name: /Close editor/ }));
    await act(/** Complete the upload after navigation was accepted. */ async () => finish(`/api/ge/docs/images/${"a".repeat(64)}`));
    expect(editor.insertBlocks).not.toHaveBeenCalled();
    expect(readDocsRecovery(auth.userId, page.id)).toBeUndefined();
  });

  it("does not insert an image after the editor unmounts", /** A completed upload cannot change a detached editor. */ async () => {
    const mounted = await load(); let finish!: (value: string) => void;
    api.uploadDocsImage.mockReturnValueOnce(new Promise<string>(/** Hold the image upload. */ (resolve) => { finish = resolve; }));
    fireEvent.change(screen.getByLabelText("Upload documentation image"), { target: { files: [new File(["image"], "guide.png", { type: "image/png" })] } });
    mounted.unmount();
    await act(/** Complete upload after leaving the editor. */ async () => finish(`/api/ge/docs/images/${"a".repeat(64)}`));
    expect(editor.insertBlocks).not.toHaveBeenCalled();
    expect(readDocsRecovery(auth.userId, page.id)).toBeUndefined();
  });

  it("restores a historical revision as a private draft without publishing", /** Restores a historical revision as a private draft without publishing. */ async () => {
    await load();
    api.fetchDocsHistory.mockResolvedValue({ items: [{ ...page, id: "old-revision", page_id: page.id, title: "Earlier guide", created_at: "2026-11-04T10:00:00Z", created_by: "operator" }], total: 1 });
    api.restoreDocsRevision.mockResolvedValue({ ...page, title: "Earlier guide", revision_id: "restored-revision" });
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    fireEvent.click(await screen.findByRole("button", { name: /Earlier guide/ }));
    fireEvent.click(screen.getByRole("button", { name: "Restore as draft" }));
    await waitFor(/** Wait for the requested revision restore. */ () => expect(api.restoreDocsRevision).toHaveBeenCalledWith(page.id, page.revision_id, "old-revision"));
    expect(api.publishDocsPage).not.toHaveBeenCalled();
  });

  it("protects unsaved changes on browser exit and app navigation", /** Protects unsaved changes on browser exit and app navigation. */ async () => {
    await load();
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Unsaved" } });
    const unload = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(unload); expect(unload.defaultPrevented).toBe(true);
    vi.spyOn(window, "confirm").mockReturnValue(false);
    const navigate = new MouseEvent("click", { bubbles: true, cancelable: true });
    screen.getByRole("link", { name: /Close editor/ }).dispatchEvent(navigate);
    expect(navigate.defaultPrevented).toBe(true);
  });

  it("recovers unsaved work after browser-history navigation unmounts the editor", /** Recovers unsaved work after browser-history navigation unmounts the editor. */ async () => {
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
    await waitFor(/** Wait until the saved recovery snapshot is cleared. */ () => expect(readDocsRecovery(auth.userId, page.id)).toBeUndefined());
    recovered.unmount();
    render(<DocsEditorVisual slug={page.id} />);
    await screen.findByDisplayValue("Guide");
    expect(screen.queryByText("Recovered your unsaved local draft.")).not.toBeInTheDocument();
  });

  it("halts recovered work when the server revision changed during browser-history navigation", /** Halts recovered work when the server revision changed during browser-history navigation. */ async () => {
    const mounted = await load();
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Local before Back" } });
    window.history.pushState(null, "", "/docs");
    window.dispatchEvent(new PopStateEvent("popstate"));
    mounted.unmount();
    api.fetchDocsPageById.mockResolvedValue({ ...page, title: "Another operator", revision_id: "server-new" });
    render(<DocsEditorVisual slug={page.id} />);
    await screen.findByDisplayValue("Local before Back");
    expect(screen.getByRole("button", { name: "Publish" })).toBeDisabled();
    vi.useFakeTimers(); await act(/** Advance the test clock inside React. */ () => vi.advanceTimersByTimeAsync(3000));
    expect(api.saveDocsPage).not.toHaveBeenCalled();
    expect(screen.getByText(/The draft may have changed or could not be checked/)).toBeVisible();
  });

  it("keeps newer recovered edits when a save from the unmounted editor completes", /** Keeps newer recovered edits when a save from the unmounted editor completes. */ async () => {
    const mounted = await load();
    let resolve: (value: DocsPage) => void = /** Hold a resolver until the save request starts. */ () => {};
    api.saveDocsPage.mockReturnValueOnce(new Promise<DocsPage>(/** Retain the resolver for the pending request. */ (done) => { resolve = done; }));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "First snapshot" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    mounted.unmount(); api.fetchDocsPageById.mockResolvedValue(page);
    const recovered = render(<DocsEditorVisual slug={page.id} />);
    await screen.findByDisplayValue("First snapshot");
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Newer local snapshot" } });
    await act(/** Resolve the pending request inside React. */ async () => resolve({ ...page, title: "First snapshot", revision_id: "saved-in-background" }));
    expect(readDocsRecovery(auth.userId, page.id)).toMatchObject({ draft: { title: "Newer local snapshot" }, baseRevisionId: "saved-in-background" });
    recovered.unmount();
    api.fetchDocsPageById.mockResolvedValue({ ...page, title: "First snapshot", revision_id: "saved-in-background" });
    render(<DocsEditorVisual slug={page.id} />);
    await screen.findByDisplayValue("Newer local snapshot");
    expect(screen.getByRole("button", { name: "Publish" })).toBeEnabled();
  });

  it("does not recover another identity's private edits or retain them after sign-out", /** Does not recover another identity's private edits or retain them after sign-out. */ async () => {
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

  it("keeps a stable page ID route after an unpublished slug rename and reload", /** Keeps a stable page ID route after an unpublished slug rename and reload. */ async () => {
    const mounted = await load();
    expect(window.location.pathname).toBe(`/docs/${page.id}/edit`);
    expect(screen.getByRole("link", { name: /Close editor/ })).toHaveAttribute("href", "/benchmarks?docs=");
    fireEvent.change(screen.getByLabelText("URL slug"), { target: { value: "renamed-draft" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    await waitFor(/** Wait for the expected draft save request. */ () => expect(api.saveDocsPage).toHaveBeenCalledWith(page.id, page.revision_id, expect.objectContaining({ slug: "renamed-draft" })));
    mounted.unmount();
    api.fetchDocsPageById.mockResolvedValue({ ...page, slug: "renamed-draft", revision_id: "revision-2" });
    render(<DocsEditorVisual slug={page.id} />);
    await screen.findByDisplayValue("renamed-draft");
    expect(api.fetchDocsPageById).toHaveBeenLastCalledWith(page.id, "draft", expect.any(AbortSignal));
    expect(api.fetchDocsPage).toHaveBeenCalledTimes(1);
    expect(window.location.pathname).toBe(`/docs/${page.id}/edit`);
    expect(screen.getByRole("link", { name: /Close editor/ })).toHaveAttribute("href", "/benchmarks?docs=");
  });

  it("keeps the workspace when creating a new page", /** Carry the app destination into the new editor. */ async () => {
    const target = "/settings?tab=profile&docs=guide&docsBlock=intro#security";
    window.history.replaceState(null, "", `/docs/new/edit?${new URLSearchParams({ returnTo: target })}`);
    api.createDocsPage.mockResolvedValue(page);
    render(<DocsEditorVisual slug="new" />);
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Guide" } });
    fireEvent.change(screen.getByLabelText("URL slug"), { target: { value: "guide" } });
    fireEvent.click(screen.getByRole("button", { name: "Create private draft" }));
    await waitFor(/** Wait for the created draft editor. */ () => expect(router.replace).toHaveBeenCalled());
    expect(new URL(router.replace.mock.calls.at(-1)![0], window.location.origin).searchParams.get("returnTo")).toBe(target);
  });

  it("opens a newly created page using its stable ID", /** Opens a newly created page using its stable ID. */ async () => {
    api.createDocsPage.mockResolvedValue(page);
    render(<DocsEditorVisual slug="new" />);
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Guide" } });
    fireEvent.change(screen.getByLabelText("URL slug"), { target: { value: "guide" } });
    fireEvent.click(screen.getByRole("button", { name: "Create private draft" }));
    await waitFor(/** Wait for navigation to the draft editor. */ () => expect(router.replace).toHaveBeenCalledWith(`/docs/${page.id}/edit`));
  });

  it("asks before importing over entered page details", /** Preserve form fields if the operator declines import. */ async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    render(<DocsEditorVisual slug="new" />);
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "My guide" } });
    fireEvent.change(screen.getByLabelText("URL slug"), { target: { value: "my-guide" } });
    fireEvent.click(screen.getByRole("button", { name: "Import initial guides as drafts" }));
    expect(confirm).toHaveBeenCalledOnce();
    expect(api.seedDocsPages).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Title")).toHaveValue("My guide");
    expect(screen.getByLabelText("URL slug")).toHaveValue("my-guide");
  });

  it("does not redirect after the new-page form unmounts during an import", /** An abandoned import cannot override later navigation. */ async () => {
    let resolve!: (value: unknown) => void;
    api.seedDocsPages.mockReturnValue(new Promise(/** Hold import until after navigation. */ (done) => { resolve = done; }));
    const mounted = render(<DocsEditorVisual slug="new" />);
    fireEvent.click(screen.getByRole("button", { name: "Import initial guides as drafts" }));
    mounted.unmount();
    await act(/** Complete the import after unmount. */ async () => resolve({ created: [page], skipped: 0, existing: [] }));
    expect(router.replace).not.toHaveBeenCalled();
  });

  it("does not redirect after the operator follows a link during an import", /** A pending import cannot override an accepted navigation. */ async () => {
    let resolve!: (value: unknown) => void;
    api.seedDocsPages.mockReturnValue(new Promise(/** Hold import while leaving the form. */ (done) => { resolve = done; }));
    window.history.replaceState(null, "", "/docs/new/edit");
    render(<DocsEditorVisual slug="new" />);
    fireEvent.click(screen.getByRole("button", { name: "Import initial guides as drafts" }));
    const link = screen.getByRole("link", { name: /Documentation/ });
    link.addEventListener("click", /** Avoid jsdom's unimplemented document navigation. */ (event) => event.preventDefault(), { once: true });
    fireEvent.click(link);
    await act(/** Complete the import after the click. */ async () => resolve({ created: [page], skipped: 0, existing: [] }));
    expect(router.replace).not.toHaveBeenCalled();
  });

  it("keeps an import active when opening a mail link", /** A mail link does not leave the current document. */ async () => {
    let resolve!: (value: unknown) => void;
    api.seedDocsPages.mockReturnValue(new Promise(/** Hold import while opening the link. */ (done) => { resolve = done; }));
    render(<DocsEditorVisual slug="new" />);
    fireEvent.click(screen.getByRole("button", { name: "Import initial guides as drafts" }));
    const link = document.createElement("a");
    link.href = "mailto:docs@example.org";
    link.addEventListener("click", /** Avoid launching an external mail client in jsdom. */ (event) => event.preventDefault());
    document.body.appendChild(link);
    try {
      fireEvent.click(link);
      await act(/** Complete the still-active import. */ async () => resolve({ created: [page], skipped: 0, existing: [] }));
      expect(router.replace).toHaveBeenCalledWith(`/docs/${page.id}/edit`);
    } finally { link.remove(); }
  });

  it("retains the navigation guard during a confirmed import", /** A cancelled leave keeps the pending form in control. */ async () => {
    let resolve!: (value: unknown) => void;
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(true).mockReturnValueOnce(false);
    api.seedDocsPages.mockReturnValue(new Promise(/** Hold the confirmed import. */ (done) => { resolve = done; }));
    window.history.replaceState(null, "", "/docs/new/edit");
    render(<DocsEditorVisual slug="new" />);
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "My guide" } });
    fireEvent.click(screen.getByRole("button", { name: "Import initial guides as drafts" }));
    expect(screen.getByLabelText("Title")).toBeDisabled();
    const event = new MouseEvent("click", { bubbles: true, cancelable: true });
    screen.getByRole("link", { name: /Documentation/ }).dispatchEvent(event);
    expect(confirm).toHaveBeenCalledTimes(2);
    expect(event.defaultPrevented).toBe(true);
    await act(/** Complete the still-owned import. */ async () => resolve({ created: [page], skipped: 0, existing: [] }));
    expect(router.replace).toHaveBeenCalledWith(`/docs/${page.id}/edit`);
  });

  it("keeps entered fields when a confirmed import fails", /** A failed request restores the unfinished form. */ async () => {
    vi.spyOn(window, "confirm").mockReturnValue(true);
    api.seedDocsPages.mockRejectedValueOnce(new Error("Import failed"));
    render(<DocsEditorVisual slug="new" />);
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "My guide" } });
    fireEvent.change(screen.getByLabelText("URL slug"), { target: { value: "my-guide" } });
    fireEvent.click(screen.getByRole("button", { name: "Import initial guides as drafts" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Import failed");
    expect(screen.getByLabelText("Title")).toBeEnabled();
    expect(screen.getByLabelText("Title")).toHaveValue("My guide");
    expect(screen.getByLabelText("URL slug")).toHaveValue("my-guide");
    expect(router.replace).not.toHaveBeenCalled();
  });

  it("does not redirect after browser history changes during creation", /** Pending creation cannot override browser navigation. */ async () => {
    let resolve!: (value: unknown) => void;
    api.createDocsPage.mockReturnValue(new Promise(/** Hold creation while navigating. */ (done) => { resolve = done; }));
    render(<DocsEditorVisual slug="new" />);
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Guide" } });
    fireEvent.change(screen.getByLabelText("URL slug"), { target: { value: "guide" } });
    fireEvent.click(screen.getByRole("button", { name: "Create private draft" }));
    window.dispatchEvent(new PopStateEvent("popstate"));
    await act(/** Complete the old creation after history changes. */ async () => resolve(page));
    expect(router.replace).not.toHaveBeenCalled();
  });

  it.each(["created", "existing"])("keeps the workspace after an import opens a %s guide", /** Carry the workspace through both import handoffs. */ async (result) => {
    const target = "/benchmarks?q=final-docs-walk&docs=guide&docsBlock=intro#results";
    window.history.replaceState(null, "", `/docs/new/edit?${new URLSearchParams({ returnTo: target })}`);
    api.seedDocsPages.mockResolvedValue(result === "created" ? { created: [page], skipped: 0, existing: [] } : { created: [], skipped: 7, existing: [page.id] });
    render(<DocsEditorVisual slug="new" />);
    expect(screen.getByRole("link", { name: /Documentation/ })).toHaveAttribute("href", target);
    fireEvent.click(screen.getByRole("button", { name: "Import initial guides as drafts" }));
    await waitFor(/** Wait for the imported draft editor. */ () => expect(router.replace).toHaveBeenCalled());
    expect(new URL(router.replace.mock.calls.at(-1)![0], window.location.origin).searchParams.get("returnTo")).toBe(target);
  });

  it("opens the first newly imported draft by stable ID", /** Opens the first newly imported draft by stable ID. */ async () => {
    api.seedDocsPages.mockResolvedValue({ created: [page], skipped: 2, existing: ["other"] });
    render(<DocsEditorVisual slug="new" />);
    fireEvent.click(screen.getByRole("button", { name: "Import initial guides as drafts" }));
    await waitFor(/** Wait for navigation to the draft editor. */ () => expect(router.replace).toHaveBeenCalledWith(`/docs/${page.id}/edit`));
  });

  it("opens a matched existing guide when every import is skipped", /** Opens a matched existing guide when every import is skipped. */ async () => {
    api.seedDocsPages.mockResolvedValue({ created: [], skipped: 7, existing: ["matched-guide"] });
    render(<DocsEditorVisual slug="new" />);
    fireEvent.click(screen.getByRole("button", { name: "Import initial guides as drafts" }));
    await waitFor(/** Wait for navigation to the draft editor. */ () => expect(router.replace).toHaveBeenCalledWith("/docs/matched-guide/edit"));
    expect(api.fetchDocsPages).not.toHaveBeenCalled();
  });

  it("saves changed BlockNote content from the editor change callback", /** Saves changed BlockNote content from the editor change callback. */ async () => {
    await load();
    const changedBlocks = [{ id: "intro", type: "heading", props: { level: 1 }, content: [{ type: "text", text: "Changed in the editor" }] }];
    editor.document = changedBlocks;
    fireEvent.click(screen.getByRole("button", { name: "Change content" }));
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    await waitFor(/** Wait for the expected draft save request. */ () => expect(api.saveDocsPage).toHaveBeenCalledWith(page.id, "revision-1", expect.objectContaining({ blocks: changedBlocks })));
  });

  it("inserts a diagram after the selected block without replacing its stable identity", /** Inserts a diagram after the selected block without replacing its stable identity. */ async () => {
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

  it("resolves uploaded video and image URLs for the editor's own file blocks", /** Resolve both media routes. */ async () => {
    await load();
    const sha = "d".repeat(64);
    await expect(editor.options?.resolveFileUrl?.(`/api/ge/docs/videos/${sha}`)).resolves.toContain(`/docs/videos/${sha}`);
    await expect(editor.options?.resolveFileUrl?.(`/api/ge/docs/images/${sha}`)).resolves.toContain(`/docs/images/${sha}`);
    await expect(editor.options?.resolveFileUrl?.("https://example.com/clip.mp4")).resolves.toBe("");
  });

  it("uploads an image before inserting its authenticated asset URL", /** Uploads an image before inserting its authenticated asset URL. */ async () => {
    await load();
    const url = `/api/ge/docs/images/${"a".repeat(64)}`;
    const file = new File(["image"], "guide.png", { type: "image/png" });
    api.uploadDocsImage.mockResolvedValue(url);
    fireEvent.click(screen.getByRole("button", { name: "Insert image" }));
    fireEvent.change(screen.getByLabelText("Upload documentation image"), { target: { files: [file] } });
    await waitFor(/** Wait for the uploaded image block to be inserted. */ () => expect(editor.insertBlocks).toHaveBeenCalledWith([{ type: "image", props: { url, name: "guide.png" } }], "intro", "after"));
    expect(api.uploadDocsImage).toHaveBeenCalledWith(file);
    expect(editor.document[0]).toEqual(page.blocks[0]);
  });
});
