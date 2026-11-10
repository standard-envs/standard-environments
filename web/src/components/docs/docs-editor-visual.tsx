"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import Link from "next/link";
import { FilePanelController, UploadTab, useComponentsContext, useCreateBlockNote, type FilePanelProps } from "@blocknote/react";
import { BlockNoteView } from "@blocknote/ariakit";
import type { PartialBlock } from "@blocknote/core";
import "@blocknote/ariakit/style.css";
import "./docs-editor.css";

import { ApiRequestError } from "@/data/client";
import { createDocsPage, fetchDocsHistory, fetchDocsPage, fetchDocsPageById, fetchDocsPages, publishDocsPage, restoreDocsRevision, saveDocsPage, seedDocsPages, uploadDocsImage, uploadDocsMedia, type DocsBlock, type DocsDraft, type DocsPage, type DocsPageSummary, type DocsRevision } from "@/data/docs-client";
import { DOCS_TARGETS } from "@/lib/docs-targets";
import { docsEditorHref, safeDocsEditorReturn } from "@/lib/docs-editor-return";
import { useIdentity } from "@/lib/identity";
import { DocsBlocks, docsImageUrl, docsVideoUrl } from "./docs-blocks";
import { docsDraft, docsLiveTargets, docsParentChoices, docsSections } from "./docs-editor-state";
import { docsEditorSchema } from "./docs-editor-schema";
import { forgetDocsRecovery, readDocsRecovery, readPendingDocsSave, rememberDocsRecovery, savedDocsRecovery, setDocsRecoveryIdentity, trackPendingDocsSave } from "./docs-editor-recovery";
import { DocsDiagram } from "./docs-diagram";

const button = "rounded-md border border-border px-3 py-2 text-sm hover:bg-panel disabled:cursor-not-allowed disabled:opacity-50";
const input = "mt-1 w-full rounded-md border border-border bg-bg px-3 py-2 text-sm";
type EditorBlock = PartialBlock<typeof docsEditorSchema.blockSchema, typeof docsEditorSchema.inlineContentSchema, typeof docsEditorSchema.styleSchema>;
const diagramTemplates = {
  Flowchart: "flowchart LR\n  accTitle: Evaluation and refinement\n  accDescr: Choose a task, run the agent, inspect the results, then refine and repeat.\n  A[Choose a task] --> B[Run the agent]\n  B --> C[Inspect results]\n  C --> D[Refine]\n  D --> B",
  Sequence: "sequenceDiagram\n  accTitle: Starting a run\n  accDescr: An operator starts a run, the agent completes the task, and the evaluator returns results.\n  participant Operator\n  participant Agent\n  participant Evaluator\n  Operator->>Agent: Start run\n  Agent->>Evaluator: Submit result\n  Evaluator-->>Operator: Return evaluation",
  States: "stateDiagram-v2\n  accTitle: Documentation publishing\n  accDescr: A private draft is reviewed, published, and can return to a draft for further edits.\n  [*] --> Draft\n  Draft --> Review\n  Review --> Published\n  Published --> Draft",
};

/** Explain mutation errors without discarding the operator's local document. */
function errorMessage(error: unknown) { return error instanceof Error ? error.message : "Documentation request failed."; }

/** Identify a revision conflict without mistaking validation errors for concurrent edits. */
async function isRevisionConflict(error: unknown, pageId: string, baseRevisionId: string): Promise<boolean> {
  if (!(error instanceof ApiRequestError) || error.status !== 409) return false;
  try { return (await fetchDocsPageById(pageId, "draft")).revision_id !== baseRevisionId; }
  catch { return true; }
}

/** Offer uploaded documentation assets instead of unsupported external embeds. */
function DocsImagePanel({ blockId }: FilePanelProps) {
  const components = useComponentsContext()!;
  const [loading, setLoading] = useState(false);
  const [tab, setTab] = useState("Upload image");
  return <components.FilePanel.Root className="bn-panel" loading={loading} openTab={tab} setOpenTab={setTab} defaultOpenTab="Upload image" tabs={[{ name: "Upload image", tabPanel: <UploadTab blockId={blockId} setLoading={setLoading} /> }]} />;
}

/** Guard both browser exits and internal anchor navigation while edits are unsaved. */
function useUnsavedDocs(dirty: boolean, onLeave?: () => void) {
  useEffect(/** Guard unsaved documentation during navigation. */ () => {
    if (!dirty && !onLeave) return;
    /** Ask the browser to protect an unsaved document on refresh or close. */
    function unload(event: BeforeUnloadEvent) { event.preventDefault(); event.returnValue = ""; }
    /** Keep app links from silently discarding unsaved edits. */
    function navigate(event: MouseEvent) {
      const anchor = (event.target as Element).closest?.("a[href]") as HTMLAnchorElement | null;
      if (!anchor || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || anchor.hasAttribute("download") || (anchor.target && anchor.target !== "_self") || anchor.getAttribute("href")?.startsWith("#")) return;
      const destination = new URL(anchor.href, window.location.href);
      if (destination.protocol !== "http:" && destination.protocol !== "https:") return;
      if (destination.origin === window.location.origin && destination.pathname === window.location.pathname && destination.search === window.location.search) return;
      if (dirty && !window.confirm("This draft has unsaved changes. Leave the editor?")) { event.preventDefault(); event.stopPropagation(); return; }
      onLeave?.();
    }
    if (dirty) window.addEventListener("beforeunload", unload);
    document.addEventListener("click", navigate, true);
    return /** Remove the registered event listener. */ () => { window.removeEventListener("beforeunload", unload); document.removeEventListener("click", navigate, true); };
  }, [dirty, onLeave]);
}

/** Create or import private pages before entering the visual document surface. */
function NewPage({ returnTo }: { returnTo: string }) {
  const router = useRouter();
  const [title, setTitle] = useState("");
  const [slug, setSlug] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const active = useRef(true);
  const leave = useCallback(/** Keep pending requests from overriding an accepted navigation. */ () => { active.current = false; }, []);
  useUnsavedDocs(Boolean(title || slug), leave);
  useEffect(/** Stop pending requests from navigating after unmount or browser history. */ () => {
    active.current = true;
    window.addEventListener("popstate", leave);
    return /** Stop tracking this form after it unmounts. */ () => { active.current = false; window.removeEventListener("popstate", leave); };
  }, [leave]);
  /** Create a private draft and open its editor. */
  async function create() {
    setBusy(true); setError("");
    try { const page = await createDocsPage({ title, slug }); if (active.current) router.replace(docsEditorHref(`/docs/${page.id}/edit`, returnTo)); }
    catch (error) { if (active.current) { setError(errorMessage(error)); setBusy(false); } }
  }
  /** Open a newly imported or already existing guide by stable ID. */
  async function seed() {
    if ((title || slug) && !window.confirm("Importing will discard the entered title and URL slug. Continue?")) return;
    setBusy(true); setError("");
    try {
      const result = await seedDocsPages();
      if (!active.current) return;
      const id = result.created[0]?.id ?? result.existing[0];
      if (id) router.replace(docsEditorHref(`/docs/${id}/edit`, returnTo));
      else { setError("No documentation drafts are available to open."); setBusy(false); }
    } catch (error) { if (active.current) { setError(errorMessage(error)); setBusy(false); } }
  }
  return <div className="mx-auto max-w-lg space-y-5 p-8"><Link href={returnTo} className="text-sm text-muted">← Documentation</Link><h1 className="text-2xl font-semibold">Create a documentation page</h1><label className="block text-sm">Title<input className={input} value={title} disabled={busy} onChange={/** Update the title setting. */ (event) => setTitle(event.target.value)} /></label><label className="block text-sm">URL slug<input className={input} placeholder="getting-started" pattern="[a-z0-9-]+" value={slug} disabled={busy} onChange={/** Update the slug setting. */ (event) => setSlug(event.target.value)} /></label>{error && <p role="alert" className="text-danger">{error}</p>}<button className={button} disabled={busy || !title.trim() || !/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(slug)} onClick={/** Create the private draft. */ () => void create()}>Create private draft</button><hr className="border-border" /><p className="text-sm text-muted">Start from the initial product guides. Existing pages are kept.</p><button className={button} disabled={busy} onClick={/** Import the initial guides as private drafts. */ () => void seed()}>Import initial guides as drafts</button></div>;
}

/** Fetch private documentation only after verifying operator capabilities. */
export function DocsEditorVisual({ slug }: { slug: string }) {
  const { capabilities, identity } = useIdentity();
  const returnTo = safeDocsEditorReturn(useSearchParams().get("returnTo"));
  const [page, setPage] = useState<DocsPage | null>(null);
  const [pages, setPages] = useState<DocsPageSummary[]>([]);
  const [error, setError] = useState("");
  const [loadedIdentity, setLoadedIdentity] = useState<string | null>(null);
  const [loadAttempt, setLoadAttempt] = useState(0);
  useEffect(/** Scope recovery to the current operator. */ () => {
    setDocsRecoveryIdentity(capabilities.isAdmin ? identity.userId : null);
    if (!capabilities.isAdmin || slug === "new") return;
    const controller = new AbortController();
    /** Load the complete page tree for reparenting without truncating large collections. */
    async function load() {
      try {
        const isId = /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i.test(slug);
        const page = isId ? await fetchDocsPageById(slug, "draft", controller.signal) : await fetchDocsPage(slug, "draft", controller.signal);
        const all: DocsPageSummary[] = [];
        let offset = 0;
        while (!controller.signal.aborted) {
          const batch = await fetchDocsPages("draft", controller.signal, offset);
          all.push(...batch.items);
          offset += batch.items.length;
          if (offset >= batch.total || batch.items.length === 0) break;
        }
        if (!controller.signal.aborted) {
          window.history.replaceState(window.history.state, "", docsEditorHref(`/docs/${page.id}/edit`, returnTo));
          setPage(page); setPages(all); setError(""); setLoadedIdentity(identity.userId);
        }
      } catch (error) { if (!controller.signal.aborted) { setError(errorMessage(error)); setLoadedIdentity(identity.userId); } }
    }
    void load();
    return /** Cancel the pending documentation request. */ () => controller.abort();
  }, [slug, capabilities.isAdmin, identity.userId, returnTo, loadAttempt]);
  if (!capabilities.isAdmin) return <p className="p-8">Documentation editing is available to operators.</p>;
  if (slug === "new") return <NewPage returnTo={returnTo} />;
  if (error && loadedIdentity === identity.userId) return <div className="p-8"><p role="alert">{error}</p><button className={button} type="button" onClick={/** Restart loading and cancel the previous attempt. */ () => { setError(""); setLoadedIdentity(null); setLoadAttempt(/** Start a fresh load. */ (attempt) => attempt + 1); }}>Retry</button> <Link href={returnTo}>Back to documentation</Link></div>;
  return page && loadedIdentity === identity.userId ? <EditorDocument key={`${identity.userId}:${page.id}`} initial={page} pages={pages} userId={identity.userId} returnTo={returnTo} /> : <p className="p-8 text-muted">Loading private draft…</p>;
}

/** Edit one private draft with serialized saves and explicit revision-aware publication. */
function EditorDocument({ initial, pages, userId, returnTo }: { initial: DocsPage; pages: DocsPageSummary[]; userId: string; returnTo: string }) {
  const [recovery] = useState(/** Load this operator’s recoverable draft. */ () => readDocsRecovery(userId, initial.id));
  const recoveredConflict = Boolean(recovery && recovery.baseRevisionId !== initial.revision_id);
  const [page, setPage] = useState(initial);
  const [draft, setDraft] = useState(/** Initialize from recovery or the server draft. */ () => recovery?.draft ?? docsDraft(initial));
  const [dirty, setDirty] = useState(Boolean(recovery));
  const [saving, setSaving] = useState(false);
  const [busy, setBusy] = useState(false);
  const [conflict, setConflict] = useState(recoveredConflict);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState(recovery ? "Recovered your unsaved local draft." : "");
  const [preview, setPreview] = useState(false);
  const [diagramOpen, setDiagramOpen] = useState(false);
  const [diagramSource, setDiagramSource] = useState(diagramTemplates.Flowchart);
  const [diagramPreview, setDiagramPreview] = useState(diagramTemplates.Flowchart);
  const [history, setHistory] = useState<DocsRevision[] | null>(null);
  const [historyTotal, setHistoryTotal] = useState(0);
  const [selectedRevision, setSelectedRevision] = useState<DocsRevision | null>(null);
  const revision = useRef(recovery?.baseRevisionId ?? initial.revision_id);
  const local = useRef(draft);
  const generation = useRef(recovery ? 1 : 0);
  const savedGeneration = useRef(0);
  const savingPromise = useRef<Promise<DocsPage | null> | null>(null);
  const halted = useRef(recoveredConflict);
  const historyDialog = useRef<HTMLDialogElement>(null);
  const historyRequest = useRef(false);
  const [historyLoading, setHistoryLoading] = useState(false);
  const active = useRef(true);
  const leave = useCallback(/** Stop detached editor operations from updating recovery. */ () => { active.current = false; }, []);
  const diagramDialog = useRef<HTMLDialogElement>(null);
  const imageInput = useRef<HTMLInputElement>(null);
  const insertionAnchor = useRef<string | null>(null);
  const editor = useCreateBlockNote({
    schema: docsEditorSchema,
    initialContent: draft.blocks.length ? draft.blocks as EditorBlock[] : undefined,
    uploadFile: uploadDocsMedia,
    resolveFileUrl: /** Resolve authenticated video and image URLs for the editor. */ async (url) => docsVideoUrl(url) ?? docsImageUrl(url) ?? "",
    domAttributes: { editor: { "aria-label": "Documentation content" } },
  });
  useUnsavedDocs(dirty, leave);
  useEffect(/** Stop pending uploads after unmount or browser history. */ () => {
    active.current = true; window.addEventListener("popstate", leave);
    return /** Stop tracking this editor after leaving. */ () => { active.current = false; window.removeEventListener("popstate", leave); };
  }, [leave]);
  useEffect(/** Reconcile a recovered editor when its earlier save finishes. */ () => {
    const previous = readPendingDocsSave(userId, initial.id);
    if (!previous || !recovery) return;
    let active = true;
    void previous.then(/** Apply only the matching in-flight save's new base. */ (saved) => {
      if (!active || !saved || revision.current !== recovery.baseRevisionId) return;
      if (initial.revision_id !== recovery.baseRevisionId && initial.revision_id !== saved.revision_id) return;
      revision.current = saved.revision_id; halted.current = false; setConflict(false); setPage(saved);
      if (JSON.stringify(local.current) === JSON.stringify(docsDraft(saved))) {
        savedGeneration.current = generation.current; setDirty(false);
      }
    });
    return /** Stop updating an editor that has unmounted. */ () => { active = false; };
  }, [initial.id, initial.revision_id, recovery, userId]);
  useEffect(/** Open the revision history dialog. */ () => { if (history !== null && !historyDialog.current?.open) historyDialog.current?.showModal?.(); }, [history]);
  useEffect(/** Open the diagram dialog. */ () => { if (diagramOpen && !diagramDialog.current?.open) diagramDialog.current?.showModal?.(); }, [diagramOpen]);

  /** Track user changes independently from whichever revision is currently saving. */
  const change = useCallback(/** Track the latest local draft changes. */ (patch: Partial<DocsDraft>) => {
    local.current = { ...local.current, ...patch };
    local.current.targets = docsLiveTargets(local.current);
    generation.current += 1;
    rememberDocsRecovery(userId, initial.id, local.current, revision.current);
    setDraft(local.current); setDirty(true); setNotice(""); setError("");
  }, [userId, initial.id]);

  /** Insert visual content after the block selected before opening its picker. */
  function insertVisual(block: EditorBlock) {
    const anchor = insertionAnchor.current ?? editor.document[editor.document.length - 1]!.id;
    editor.insertBlocks([block], anchor, "after");
    change({ blocks: editor.document as DocsBlock[] });
  }

  /** Open the existing image upload flow with the cursor position retained. */
  function pickImage() {
    insertionAnchor.current = editor.getTextCursorPosition().block.id;
    imageInput.current?.click();
  }

  /** Upload an image privately before inserting its authenticated URL into the draft. */
  async function insertImage(file: File) {
    setBusy(true); setError("");
    try { const url = await uploadDocsImage(file); if (active.current) insertVisual({ type: "image", props: { url, name: file.name } }); }
    catch (error) { if (active.current) setError(errorMessage(error)); }
    finally { if (active.current) { setBusy(false); if (imageInput.current) imageInput.current.value = ""; } }
  }

  /** Add an editable Mermaid code block with a fresh editor-assigned identity. */
  function insertDiagram() {
    insertVisual({ type: "codeBlock", props: { language: "mermaid" }, content: diagramSource });
    setDiagramOpen(false);
  }

  /** Save one snapshot; edits made during the request remain marked unsaved. */
  const save = useCallback(/** Save the current draft against its base revision. */ async (): Promise<DocsPage | null> => {
    if (halted.current) return null;
    if (savingPromise.current) return savingPromise.current;
    const previous = readPendingDocsSave(userId, initial.id);
    if (!previous && generation.current === savedGeneration.current) return null;
    setSaving(true); setError("");
    const request = (async /** Wait for an older editor and save the latest local snapshot. */ () => {
      if (previous) {
        const completed = await previous;
        if (!completed) throw new Error("The previous save failed. Retry saving your draft.");
        revision.current = completed.revision_id;
      }
      const snapshot = local.current;
      const version = generation.current;
      const baseRevisionId = revision.current;
      const saved = await saveDocsPage(initial.id, baseRevisionId, snapshot);
      revision.current = saved.revision_id;
      savedGeneration.current = version;
      savedDocsRecovery(userId, initial.id, snapshot, baseRevisionId, saved.revision_id);
      setPage(saved); setDirty(generation.current !== version);
      return saved;
    })().catch(/** Halt saving if the stored revision changed or cannot be checked. */ async (error: unknown) => {
      if (await isRevisionConflict(error, initial.id, revision.current)) { halted.current = true; setConflict(true); }
      setError(errorMessage(error));
      return null;
    }).finally(/** Release the completed save request. */ () => { savingPromise.current = null; setSaving(false); });
    savingPromise.current = request;
    trackPendingDocsSave(userId, initial.id, request);
    return request;
  }, [initial.id, userId]);

  useEffect(/** Schedule autosave after edits settle. */ () => {
    if (!dirty || saving || conflict || busy || error) return;
    const timer = setTimeout(/** Save the draft after the edit delay. */ () => { void save(); }, 900);
    return /** Cancel the pending save deadline. */ () => clearTimeout(timer);
  }, [draft, dirty, saving, conflict, busy, error, save]);

  /** Publish only after every current local change has a saved revision. */
  async function publish() {
    setBusy(true); setError("");
    try {
      if (savingPromise.current) await savingPromise.current;
      if (generation.current !== savedGeneration.current) await save();
      if (halted.current || generation.current !== savedGeneration.current) return;
      const published = await publishDocsPage(initial.id, revision.current);
      setPage(published); setNotice("Published. Readers can now see this revision.");
    } catch (error) {
      if (await isRevisionConflict(error, initial.id, revision.current)) { halted.current = true; setConflict(true); }
      setError(errorMessage(error));
    } finally { setBusy(false); }
  }

  /** Load revision history on demand instead of issuing background reads. */
  async function openHistory(offset = 0) {
    if (historyRequest.current) return;
    historyRequest.current = true; setHistoryLoading(true); setError("");
    try { const result = await fetchDocsHistory(initial.id, offset); setHistory(/** Append earlier revisions to the displayed history. */ (current) => offset ? [...(current ?? []), ...result.items] : result.items); setHistoryTotal(result.total); }
    catch (error) { setError(errorMessage(error)); }
    finally { historyRequest.current = false; setHistoryLoading(false); }
  }

  /** Replace the visible draft only after the operator chooses a specific revision. */
  function applyPage(next: DocsPage) {
    editor.replaceBlocks(editor.document, next.blocks.length ? next.blocks as EditorBlock[] : [{ type: "paragraph" }]);
    revision.current = next.revision_id; local.current = docsDraft(next);
    generation.current = 0; savedGeneration.current = 0; halted.current = false;
    forgetDocsRecovery(userId, initial.id);
    setPage(next); setDraft(local.current); setDirty(false); setConflict(false); setError("");
  }

  /** Restore an old revision into a draft, leaving publication explicit. */
  async function restore() {
    if (!selectedRevision || (dirty && !window.confirm("Replace unsaved local edits with this revision?"))) return;
    setBusy(true);
    try {
      const pending = savingPromise.current ?? readPendingDocsSave(userId, initial.id);
      if (pending) {
        const completed = await pending;
        if (!completed) throw new Error("The previous save failed. Retry saving your draft.");
        revision.current = completed.revision_id;
      }
      applyPage(await restoreDocsRevision(initial.id, revision.current, selectedRevision.id));
      setHistory(null); setSelectedRevision(null); setNotice("Revision restored as a private draft. Publish when ready.");
    } catch (error) {
      if (await isRevisionConflict(error, initial.id, revision.current)) { halted.current = true; setConflict(true); }
      setError(errorMessage(error));
    } finally { setBusy(false); }
  }

  /** Resolve a conflict only after an explicit choice to load or keep local content. */
  async function resolveConflict(keepLocal: boolean) {
    if (!keepLocal && !window.confirm("Discard local edits and load the latest server draft?")) return;
    setBusy(true);
    try {
      const latest = await fetchDocsPageById(page.id, "draft");
      if (keepLocal) {
        revision.current = latest.revision_id; halted.current = false; setConflict(false);
        generation.current += 1; setDirty(true);
        rememberDocsRecovery(userId, initial.id, local.current, latest.revision_id);
        const saved = await save();
        if (saved) setNotice("Your local version was saved over the latest draft. Review it before publishing.");
      } else applyPage(latest);
    } catch (error) { setError(errorMessage(error)); }
    finally { setBusy(false); }
  }

  /** Download local work before resolving a concurrent edit or leaving the editor. */
  function download() {
    const url = URL.createObjectURL(new Blob([JSON.stringify(local.current, null, 2)], { type: "application/json" }));
    const anchor = document.createElement("a"); anchor.href = url; anchor.download = `${draft.slug}-draft.json`; anchor.click(); setTimeout(/** Release the URL after the browser starts the download. */ () => URL.revokeObjectURL(url), 1000);
  }

  const sections = docsSections(draft.blocks);
  return <section className="docs-editor fixed inset-0 z-50 flex flex-col bg-bg text-text">
    <header className="flex flex-wrap items-center gap-3 border-b border-border px-5 py-3">
      <Link className={button} href={returnTo}>← Close editor</Link><span className="mr-auto text-sm text-muted" role="status">{saving ? "Saving private draft…" : dirty ? "Unsaved changes" : "Private draft saved"}</span>
      <input ref={imageInput} type="file" accept="image/png,image/jpeg,image/webp,image/gif" aria-label="Upload documentation image" className="hidden" onChange={/** Upload the selected image. */ (event) => { const file = event.target.files?.[0]; if (file) void insertImage(file); }} />
      <button className={button} disabled={busy || preview} onClick={pickImage}>Insert image</button><button className={button} disabled={busy || preview} onClick={/** Keep the insertion point and open the diagram picker. */ () => { insertionAnchor.current = editor.getTextCursorPosition().block.id; setDiagramOpen(true); }}>Insert diagram</button>
      <button className={button} onClick={/** Load revision history. */ () => void openHistory()} disabled={busy}>History</button><button className={button} onClick={/** Toggle the document preview. */ () => setPreview(!preview)}>{preview ? "Edit content" : "Preview"}</button><button className={button} onClick={/** Save the current draft. */ () => void save()} disabled={busy || saving || !dirty || conflict}>Save draft</button><button className={`${button} bg-accent text-accent-foreground`} disabled={busy || conflict || !draft.title.trim()} onClick={/** Publish the saved revision. */ () => void publish()}>{busy ? "Working…" : "Publish"}</button>
    </header>
    {(error || notice) && <p className={`border-b border-border px-5 py-3 text-sm ${error ? "text-danger" : "text-muted"}`} role={error ? "alert" : "status"}>{error || notice}</p>}
    {error && dirty && !conflict && <p className="border-b border-border px-5 py-2 text-xs text-muted">Autosave paused. Use Save draft to retry.</p>}
    {conflict && <div className="flex flex-wrap items-center gap-3 border-b border-warning bg-warning/10 px-5 py-3 text-sm"><p className="mr-auto">The draft may have changed or could not be checked. Your local edits are preserved. Choose which version to keep.</p><button className={button} onClick={download}>Download local draft</button><button className={button} disabled={busy} onClick={/** Replace local edits with the server draft. */ () => void resolveConflict(false)}>Load server draft</button><button className={button} disabled={busy} onClick={/** Save the local draft over the latest revision. */ () => void resolveConflict(true)}>Save my version over latest draft</button></div>}
    <div className="flex min-h-0 flex-1 min-w-0 overflow-clip">
      <aside className="w-72 shrink-0 space-y-5 overflow-y-auto border-r border-border p-5 max-md:w-56">
        <h2 className="text-sm font-semibold">Page settings</h2><fieldset disabled={busy} className="space-y-4"><label className="block text-sm">Title<input className={input} value={draft.title} onChange={/** Update the title setting. */ (event) => change({ title: event.target.value })} /></label><label className="block text-sm">URL slug<input className={input} value={draft.slug} onChange={/** Update the slug setting. */ (event) => change({ slug: event.target.value })} /></label><label className="block text-sm">Parent page<select className={input} value={draft.parent_id ?? ""} onChange={/** Update the draft’s parent page. */ (event) => change({ parent_id: event.target.value || null })}><option value="">Top level</option>{docsParentChoices(pages, page.id).map(/** Offer this page as a parent. */ (parent) => <option key={parent.id} value={parent.id}>{parent.title}</option>)}</select></label><label className="block text-sm">Order among siblings<input className={input} type="number" min="0" step="1" value={draft.position} onChange={/** Update the draft’s sibling position. */ (event) => change({ position: Number(event.target.value) })} /></label></fieldset>
        <div className="border-t border-border pt-4"><h2 className="text-sm font-semibold">Product links</h2><p className="my-2 text-xs text-muted">Connect each product destination to this page or one of its sections.</p><fieldset disabled={busy} className="space-y-3">{DOCS_TARGETS.map(/** Offer a section binding for this product target. */ (target) => <label key={target.key} className="block text-xs">{target.label}<select className={input} value={draft.targets.find(/** Find the registered documentation target. */ (binding) => binding.key === target.key)?.block_id ?? (draft.targets.some(/** Check whether this target is registered. */ (binding) => binding.key === target.key) ? "page" : "none")} onChange={/** Replace this product target’s section binding. */ (event) => change({ targets: [...draft.targets.filter(/** Keep bindings for other targets. */ (binding) => binding.key !== target.key), ...(event.target.value === "none" ? [] : [{ key: target.key, block_id: event.target.value === "page" ? null : event.target.value }])] })}><option value="none">Unlinked</option><option value="page">This page</option>{sections.map(/** Offer this section as a target destination. */ (section) => <option key={section.id} value={section.id}>{section.label}</option>)}</select></label>)}</fieldset></div>
        <p className="text-xs text-muted">Drafts are private to operators. Publishing makes this revision visible to readers.</p>
        {!!draft.source_refs?.length && <div className="border-t border-border pt-4"><h2 className="text-sm font-semibold">Source references</h2><ul className="mt-2 space-y-1 break-words text-xs text-muted">{draft.source_refs.map(/** Show a source reference. */ (source) => <li key={source}>{source}</li>)}</ul></div>}
      </aside>
      <main className="min-w-0 flex-1 overflow-y-auto p-6 md:p-10"><div className="mx-auto max-w-4xl"><h1 className="mb-7 text-3xl font-semibold">{draft.title || "Untitled page"}</h1>{preview ? <DocsBlocks blocks={draft.blocks} /> : <BlockNoteView editor={editor} editable={!busy} onChange={/** Track the current editor blocks. */ () => change({ blocks: editor.document as DocsBlock[] })} theme="light" filePanel={false}><FilePanelController filePanel={DocsImagePanel} /></BlockNoteView>}</div></main>
    </div>
    {diagramOpen && <dialog ref={diagramDialog} aria-label="Insert diagram" onClose={/** Close the diagram picker. */ () => setDiagramOpen(false)} className="fixed inset-0 m-auto max-h-[90dvh] w-[min(68rem,94vw)] max-w-none overflow-auto rounded-xl border border-border bg-bg p-0 text-text shadow-xl"><header className="flex flex-wrap items-center gap-3 border-b border-border p-5"><h2 className="mr-auto text-lg font-semibold">Insert diagram</h2><button className={button} onClick={/** Close the diagram picker. */ () => setDiagramOpen(false)}>Cancel</button><button className={`${button} bg-accent text-accent-foreground`} disabled={!diagramSource.trim()} onClick={insertDiagram}>Insert into page</button></header><div className="grid gap-6 p-5 md:grid-cols-2"><div><label className="block text-sm">Start from a template<select className={input} defaultValue="Flowchart" onChange={/** Load the selected Mermaid template. */ (event) => { const source = diagramTemplates[event.target.value as keyof typeof diagramTemplates]; setDiagramSource(source); setDiagramPreview(source); }}>{Object.keys(diagramTemplates).map(/** Offer a Mermaid diagram template. */ (name) => <option key={name}>{name}</option>)}</select></label><label className="mt-4 block text-sm">Diagram source<textarea className={`${input} min-h-72 font-mono leading-6`} maxLength={20_000} spellCheck={false} value={diagramSource} onChange={/** Update the Mermaid source. */ (event) => setDiagramSource(event.target.value)} /></label><p className="mt-2 text-xs text-muted">Use Mermaid syntax. Include accTitle and accDescr to describe the diagram for screen readers.</p><button className={`${button} mt-4`} onClick={/** Preview the current Mermaid source. */ () => setDiagramPreview(diagramSource)}>Preview diagram</button></div><div><h3 className="text-sm font-medium">Preview</h3><DocsDiagram code={diagramPreview} /><p className="text-xs text-muted">The diagram stays editable in the page as a Mermaid code block. The page preview and published guide show the rendered diagram.</p></div></div></dialog>}
    {history !== null && <dialog ref={historyDialog} aria-label="Revision history" onClose={/** Close history and clear the selected revision. */ () => { setHistory(null); setSelectedRevision(null); }} className="fixed inset-0 z-50 m-0 flex h-dvh max-h-none w-screen max-w-none flex-col bg-bg text-text"><header className="flex items-center gap-3 border-b border-border p-4"><h2 className="mr-auto text-xl font-semibold">Revision history</h2><button className={button} disabled={!selectedRevision || busy || conflict} onClick={/** Restore the selected revision as a draft. */ () => void restore()}>Restore as draft</button><button className={button} onClick={/** Close history and clear the selected revision. */ () => { setHistory(null); setSelectedRevision(null); }}>Close history</button></header><div className="flex min-h-0 flex-1"><nav className="w-72 overflow-auto border-r border-border p-4">{history.map(/** Show a revision in the history list. */ (entry) => <button key={entry.id} onClick={/** Select this revision for preview. */ () => setSelectedRevision(entry)} className={`mb-2 w-full rounded border border-border p-3 text-left text-sm ${selectedRevision?.id === entry.id ? "bg-panel" : ""}`}><span className="block font-medium">{entry.title}</span><span className="text-xs text-muted">{new Date(entry.created_at).toLocaleString()}{entry.id === page.published_revision_id ? " · Published" : ""}</span></button>)}{history.length < historyTotal && <button className={button} disabled={historyLoading} onClick={/** Load earlier revisions. */ () => void openHistory(history.length)}>Load earlier revisions</button>}</nav><article className="min-w-0 flex-1 overflow-auto p-8">{selectedRevision ? <><h2 className="mb-4 text-2xl font-semibold">{selectedRevision.title}</h2><DocsBlocks blocks={selectedRevision.blocks} idPrefix="history-" /></> : <p className="text-muted">Select a revision to preview it.</p>}</article></div></dialog>}
  </section>;
}
