"use client";

import { useIsMutating, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, Copy, Plus, Trash2, X } from "lucide-react";
import { useSearchParams } from "next/navigation";
import { type FormEvent, useState } from "react";

import { RefinementAvailability } from "@/components/refinement-availability";
import { Chip } from "@/components/ui/chip";
import { Failure } from "@/components/workflow-refinement";
import {
  createEddBoard, deleteEddBoard, type EddBoard, type EddBriefStage, fetchEddBoard,
  fetchEddBoards, fetchEddTemplates, isEddBoardId, logEddIteration,
  previewEddBrief, updateEddBoard,
} from "@/data/edd-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { replaceUrl } from "@/lib/url-view";
import { cn } from "@/lib/utils";

import { EddAgentLoopView } from "./edd-agent-loop-view";
import { logDraftIsDirty, nodesUpdate, pathsUpdate, useEddDrafts } from "./edd-drafts";
import { EddSavedLink, EddSaveModal, useEddLibrary } from "./edd-library";
import { EddPaperMarkdown } from "./edd-paper-markdown";
import { EddPathsView } from "./edd-paths-view";
import { EddReposPanel, useEddRepoWrites } from "./edd-repos-panel";
import { EddScaffoldModal } from "./edd-scaffold-modal";
import { EddSeedView } from "./edd-seed-view";
import {
  boardEdges, boardNodes, boardPaths, BRIEF_STAGES, copyToClipboard, EDD_DIALOG, EDD_LABEL, EDD_MODAL,
  EDD_VIEWS, eddErrorMessage, eddKeys, eddPreviewKeys, eddRepoWriteFilter, eddTemplateKeys, eddUrl,
  type EddView, eddViewFrom, humanToken, isEddNotFound,
} from "./edd-types";

/** Hub `/tasks?section=edd` workspace gated on refinement service availability. */
export function EddWorkspace({ userId, canWrite }: { userId: string; canWrite: boolean }) {
  return (
    <section aria-label="EDD" data-docs-target="tasks-edd" tabIndex={-1} className="grid min-h-0 min-w-0 content-start gap-3">
      <RefinementAvailability userId={userId}>
        <ConfiguredEddWorkspace userId={userId} canWrite={canWrite} />
      </RefinementAvailability>
    </section>
  );
}

/** Live EDD workspace shell coordinating board CRUD, unsaved edits, and the views named in the URL. */
function ConfiguredEddWorkspace({ userId, canWrite }: { userId: string; canWrite: boolean }) {
  const queryClient = useQueryClient();
  const params = useSearchParams();
  const view = eddViewFrom(params.get("view"));
  const drafts = useEddDrafts();
  const library = useEddLibrary(userId);
  const [defaultId, setDefaultId] = useState<string | null>(null);
  const [deletedId, setDeletedId] = useState<string | null>(null);
  const [newOpen, setNewOpen] = useState(false);
  const [deleting, setDeleting] = useState<{ id: string; busy?: boolean; error?: string } | null>(null);
  const [scaffoldOpen, setScaffoldOpen] = useState(false);
  const [saveOpen, setSaveOpen] = useState(false);
  const [briefStage, setBriefStage] = useState<EddBriefStage | null>(null);

  const boardsQuery = useQuery({ queryKey: eddKeys.boards(userId), queryFn: ({ signal }) => fetchEddBoards(signal), retry: false });
  // Live updates invalidate only stored board queries, never preview queries.
  useLiveSubjects([liveSubject.refinementEvals(userId)], eddKeys.all(userId));

  const boards = boardsQuery.data?.boards ?? [];
  // The list is newest first, so a save elsewhere must not move the page to another board.
  if (!defaultId && boards[0]) setDefaultId(boards[0].id);
  const urlId = params.get("board");
  // A deleted board is ignored only until the URL moves off it.
  if (deletedId && urlId !== deletedId) setDeletedId(null);
  const activeBoardId = (urlId === deletedId ? null : urlId) || defaultId;
  const repoWrites = useEddRepoWrites(userId, activeBoardId);
  const deleteRepoFilter = eddRepoWriteFilter(userId, deleting?.id ?? null);
  const deleteRepoBusy = useIsMutating(deleteRepoFilter) > 0;
  const boardQuery = useQuery({
    queryKey: eddKeys.board(userId, activeBoardId ?? ""),
    queryFn: ({ signal }) => fetchEddBoard(activeBoardId!, signal),
    enabled: Boolean(activeBoardId), retry: false,
  });
  useMarkContent([boardsQuery, ...(activeBoardId ? [boardQuery] : [])].every((query) => queryView(query, { keepsData: true }) === "content"));

  /** Show a board and view by naming them in the URL, without adding a history entry. */
  const show = (boardId: string | null, nextView: EddView) => replaceUrl(eddUrl(window.location.search, boardId, nextView));

  /** Cache a board the service just answered with and re-read the list. */
  function storeBoard(saved: EddBoard) {
    queryClient.setQueryData(eddKeys.board(userId, saved.id), saved);
    void queryClient.invalidateQueries({ queryKey: eddKeys.boards(userId) });
  }

  /** Save one part's edits over the board as the service holds it now. */
  function saveEdits(boardId: string, part: "nodes" | "paths") {
    const edits = drafts.draftOf(boardId)[part];
    const update = part === "paths" ? pathsUpdate : nodesUpdate;
    void drafts.save(
      boardId, part,
      async () => storeBoard(await updateEddBoard(boardId, update(await fetchEddBoard(boardId), edits))),
      part === "paths" ? "Could not save paths." : "Could not save seeding settings.",
    );
  }

  /** Append the Log Iteration form's entry, without outcomes for paths since deleted, which the service refuses. */
  function logIteration(stored: EddBoard) {
    const { phase, path_results, ...text } = drafts.draftOf(stored.id).log;
    const outcomes = boardPaths(stored).filter((path) => path_results[path.id]).map((path) => [path.id, path_results[path.id]!]);
    void drafts.save(stored.id, "log", async () => storeBoard(await logEddIteration(stored.id, {
      phase, model_used: text.model_used.trim(), summary: text.summary.trim(),
      what_broke: text.what_broke.trim(), fix_plan: text.fix_plan.trim(),
      path_results: outcomes.length > 0 ? Object.fromEntries(outcomes) : null,
      linked_eval_id: text.linked_eval_id.trim() || null, linked_session_id: text.linked_session_id.trim() || null,
      linked_state_pack_id: text.linked_state_pack_id.trim() || null,
    })), "Could not log iteration.");
  }

  /** Delete the board the dialog was opened for and show the next one. */
  async function confirmDelete() {
    if (!deleting || deleting.busy || queryClient.isMutating(deleteRepoFilter)) return;
    const { id } = deleting;
    setDeleting({ id, busy: true });
    try {
      await deleteEddBoard(id);
      const nextId = boards.find((item) => item.id !== id)?.id ?? null;
      queryClient.setQueryData(eddKeys.boards(userId), (current: typeof boardsQuery.data) =>
        current ? { ...current, boards: current.boards.filter((item) => item.id !== id) } : current,
      );
      queryClient.removeQueries({ queryKey: eddKeys.board(userId, id) });
      drafts.forget(id);
      setDeleting(null);
      setDeletedId(id);
      setDefaultId(nextId);
      show(nextId, view);
      void queryClient.invalidateQueries({ queryKey: eddKeys.boards(userId) });
    } catch (err) {
      setDeleting({ id, error: eddErrorMessage(err, "Could not delete board.") });
    }
  }

  /** List a newly created board and show it. */
  function handleCreated(created: EddBoard) {
    queryClient.setQueryData(eddKeys.boards(userId), (current: typeof boardsQuery.data) =>
      current ? { ...current, boards: [{ id: created.id, name: created.name }, ...current.boards] } : current,
    );
    storeBoard(created);
    setNewOpen(false);
    show(created.id, view);
  }

  if (!boardsQuery.data && boardsQuery.isError) {
    return <Failure text={eddErrorMessage(boardsQuery.error, "Could not load your EDD boards.")} onRetry={() => void boardsQuery.refetch()} />;
  }
  if (!boardsQuery.data) return <p role="status" className="font-mono text-[11px] text-faint">Loading EDD boards…</p>;
  // An id no board can have may be a crafted link, so nothing acts on it even before the read answers.
  const missing = isEddNotFound(boardQuery.error) || Boolean(activeBoardId && !isEddBoardId(activeBoardId));
  // A dialog open on a board that went missing must not open again on the next one.
  if (missing && scaffoldOpen) setScaffoldOpen(false);
  if (missing && briefStage) setBriefStage(null);
  if (missing && saveOpen) setSaveOpen(false);
  const openId = missing ? null : activeBoardId;
  const board = openId ? boardQuery.data : undefined;
  const unlisted = activeBoardId && !boards.some((item) => item.id === activeBoardId) ? activeBoardId : null;
  const draft = drafts.draftOf(activeBoardId ?? "");
  const pathsDirty = Object.keys(draft.paths).length > 0;
  const nodesDirty = Object.keys(draft.nodes).length > 0;
  const logDirty = logDraftIsDirty(draft);
  const boardBusy = Object.values(draft.status).some((status) => status.busy)
    || (board && library.saveOf(board).busy) || deleting?.id === activeBoardId;
  const boardCanWrite = canWrite && !repoWrites.busy;
  let repoGuard: string | undefined;
  if (boardBusy) {
    repoGuard = "Wait for the current board change to finish.";
  } else if (pathsDirty || nodesDirty || logDirty) {
    repoGuard = "Save or discard unsaved board edits before changing repositories.";
  }

  return (
    <div className="grid min-w-0 gap-3">
      {boardsQuery.isError ? <Failure text={`Could not refresh EDD boards: ${eddErrorMessage(boardsQuery.error, "request failed")}`} onRetry={() => void boardsQuery.refetch()} /> : null}

      <div className="surface-card grid min-w-0 gap-3 p-4">
        <div className="flex min-w-0 flex-wrap items-center justify-between gap-3">
          <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2">
            <label className="flex min-w-0 items-center gap-2">
              <span className={EDD_LABEL}>Board</span>
              <select aria-label="EDD board" data-edd-board-picker className="input min-w-0 max-w-full text-[13px]" value={activeBoardId ?? ""} disabled={boards.length === 0} onChange={(e) => show(e.target.value, view)}>
                {!activeBoardId ? <option value="">No boards yet</option> : null}
                {unlisted ? <option value={unlisted}>{unlisted}</option> : null}
                {boards.map((item) => <option key={item.id} value={item.id}>{item.name || item.id}</option>)}
              </select>
            </label>
            {canWrite ? <button type="button" className="button-primary gap-1.5" onClick={() => setNewOpen(true)}><Plus className="size-3.5" aria-hidden="true" />New board</button> : null}
          </div>
          {openId ? (
            <div className="flex min-w-0 flex-wrap items-center gap-2">
              <button type="button" className="button-secondary" onClick={() => setScaffoldOpen(true)}>Validate &amp; Compose</button>
              <button type="button" className="button-secondary" onClick={() => setBriefStage("design_and_build")}>Brief</button>
              {board ? <button type="button" className="button-secondary" disabled={repoWrites.busy} onClick={() => setSaveOpen(true)}>Save to library</button> : null}
              {board ? <EddSavedLink board={board} /> : null}
              {canWrite ? <button type="button" className="button-secondary gap-1.5 text-err" disabled={repoWrites.busy} onClick={() => setDeleting({ id: openId })}><Trash2 className="size-3.5" aria-hidden="true" />Delete board</button> : null}
            </div>
          ) : null}
        </div>
        <div role="group" aria-label="EDD views" className="flex min-w-0 flex-wrap gap-1 border-t border-border-soft pt-3">
          {EDD_VIEWS.map((item) => {
            const active = view === item.id;
            return (
              <button key={item.id} type="button" aria-pressed={active} onClick={() => show(activeBoardId, item.id)} className={cn("rounded-lg px-2.5 py-1.5 text-[12px] font-medium transition-colors", active ? "bg-accent-dim text-accent shadow-[inset_0_0_0_1px_color-mix(in_oklab,var(--accent)_25%,transparent)]" : "text-muted hover:bg-elev hover:text-text")}>
                {item.label}
              </button>
            );
          })}
        </div>
      </div>

      {!activeBoardId ? (
        <div className="surface-card grid justify-items-start gap-2 p-6 text-[13px] text-muted">
          <p>No EDD boards yet.</p>
          {canWrite ? <button type="button" className="button-primary" onClick={() => setNewOpen(true)}>Create your first board</button> : null}
        </div>
      ) : null}
      {missing ? <Failure text="Board not found." /> : null}
      {openId && !board && boardQuery.isError ? <Failure text={eddErrorMessage(boardQuery.error, "Could not load board.")} onRetry={() => void boardQuery.refetch()} /> : null}
      {openId && !board && !boardQuery.isError ? <p role="status" className="font-mono text-[11px] text-faint">Loading board…</p> : null}
      {board ? (
        <div className="grid min-w-0 gap-3">
          {boardQuery.isError ? <Failure text={`Could not refresh board: ${eddErrorMessage(boardQuery.error, "request failed")}`} onRetry={() => void boardQuery.refetch()} /> : null}
          <EddReposPanel key={board.id} board={board} canWrite={canWrite} guard={repoGuard} writes={repoWrites} />
          {view === "paths" ? (
            <EddPathsView
              board={{ ...board, ...pathsUpdate(board, draft.paths) }} canWrite={boardCanWrite} dirty={pathsDirty} status={draft.status.paths}
              onEdit={(id, patch) => drafts.edit(board.id, "paths", id, patch)} onSave={() => saveEdits(board.id, "paths")} onDiscard={() => drafts.discard(board.id, "paths")}
            />
          ) : null}
          {view === "seed" ? (
            <EddSeedView
              userId={userId} board={{ ...board, ...nodesUpdate(board, draft.nodes) }} canWrite={boardCanWrite} dirty={nodesDirty} status={draft.status.nodes}
              onEdit={(id, patch) => drafts.edit(board.id, "nodes", id, patch)} onSave={() => saveEdits(board.id, "nodes")} onDiscard={() => drafts.discard(board.id, "nodes")}
              onOpenBrief={() => setBriefStage("seed_world")} onOpenScaffold={() => setScaffoldOpen(true)}
            />
          ) : null}
          {view === "agent" ? (
            <EddAgentLoopView
              board={board} canWrite={boardCanWrite} draft={draft.log} dirty={logDirty} status={draft.status.log}
              onEdit={(patch) => drafts.editLog(board.id, patch)} onSubmit={() => logIteration(board)} onDiscard={() => drafts.discard(board.id, "log")} onOpenBrief={setBriefStage}
            />
          ) : null}
          {view === "board" ? <EddBoardSummary board={board} /> : null}
        </div>
      ) : null}

      {newOpen ? <EddNewBoardModal userId={userId} onCreated={handleCreated} onClose={() => setNewOpen(false)} /> : null}
      {deleting ? (
        <div role="dialog" aria-modal="true" aria-label="Delete board confirmation" className={EDD_DIALOG}>
          <div className="surface-card grid w-full max-w-md min-w-0 gap-3 rounded-2xl p-5">
            <h2 className="text-[15px] font-semibold text-text">Delete board?</h2>
            <p className="text-[12.5px] text-muted">This permanently removes <span className="font-mono text-text">{deleting.id}</span>.</p>
            {deleting.error ? <Failure text={deleting.error} /> : null}
            {deleteRepoBusy ? <p role="status" className="text-[12px] text-muted">Wait for the repository update to finish.</p> : null}
            <div className="flex justify-end gap-2">
              <button type="button" className="button-secondary" disabled={deleting.busy} onClick={() => setDeleting(null)}>Cancel</button>
              <button type="button" className="button-secondary text-err" disabled={deleting.busy || deleteRepoBusy} onClick={() => void confirmDelete()}>{deleting.busy ? "Deleting…" : "Confirm delete"}</button>
            </div>
          </div>
        </div>
      ) : null}
      {scaffoldOpen && openId ? (
        <EddScaffoldModal
          userId={userId} boardId={openId} board={board} boardError={!board && boardQuery.isError} repoBusy={repoWrites.busy}
          onOpenSave={board ? () => { setScaffoldOpen(false); setSaveOpen(true); } : undefined}
          onClose={() => setScaffoldOpen(false)}
        />
      ) : null}
      {saveOpen && board ? (
        <EddSaveModal
          board={board} library={library} repoBusy={repoWrites.busy}
          onSave={() => { if (!repoWrites.isBusy()) void library.submit(board); }}
          onClose={() => setSaveOpen(false)}
        />
      ) : null}
      {briefStage && openId ? <EddBriefModal userId={userId} boardId={openId} stage={briefStage} onChangeStage={setBriefStage} onClose={() => setBriefStage(null)} /> : null}
    </div>
  );
}

/** Read-only summary of board nodes and edges until the interactive canvas lands. */
function EddBoardSummary({ board }: { board: EddBoard }) {
  const nodes = boardNodes(board);
  const edges = boardEdges(board);
  const labels = new Map(nodes.map((node) => [node.id, node.label]));
  return (
    <div className="grid min-w-0 grid-cols-1 gap-3 lg:grid-cols-2">
      <section aria-label="Board nodes" className="surface-card grid min-w-0 gap-2 p-4">
        <div className="flex items-center gap-2"><h2 className="text-[14px] font-semibold text-text">Nodes</h2><Chip className="font-mono tabular-nums">{nodes.length}</Chip></div>
        {nodes.length === 0 ? <p className="text-[12.5px] text-muted">No nodes on this board yet.</p> : (
          <ul className="divide-y divide-border-soft">
            {nodes.map((node) => (
              <li key={node.id} className="grid min-w-0 gap-1 py-2">
                <div className="flex flex-wrap items-center gap-1.5">
                  <strong className="text-[12.5px] font-semibold text-text">{node.label}</strong>
                  <Chip>{humanToken(node.kind)}</Chip>
                  {node.seed_strategy !== "none" ? <Chip tone="accent">{humanToken(node.seed_strategy)}</Chip> : null}
                </div>
                {node.description ? <p className="text-[12px] text-muted">{node.description}</p> : null}
              </li>
            ))}
          </ul>
        )}
      </section>
      <section aria-label="Board edges" className="surface-card grid min-w-0 gap-2 p-4">
        <div className="flex items-center gap-2"><h2 className="text-[14px] font-semibold text-text">Edges</h2><Chip className="font-mono tabular-nums">{edges.length}</Chip></div>
        {edges.length === 0 ? <p className="text-[12.5px] text-muted">No edges on this board yet.</p> : (
          <ul className="divide-y divide-border-soft">
            {edges.map((edge) => (
              <li key={edge.id} className="flex min-w-0 flex-wrap items-center gap-1.5 py-2 text-[12px]">
                <span className="font-medium text-text">{labels.get(edge.source) ?? edge.source}</span>
                <span className="text-faint">→</span>
                <span className="font-medium text-text">{labels.get(edge.target) ?? edge.target}</span>
                {edge.kind ? <Chip>{humanToken(edge.kind)}</Chip> : null}
                {edge.label ? <span className="text-muted">{edge.label}</span> : null}
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}

/** Modal creating a new EDD board using the service's architecture templates. */
function EddNewBoardModal({ userId, onCreated, onClose }: { userId: string; onCreated: (board: EddBoard) => void; onClose: () => void }) {
  const [name, setName] = useState("");
  const [boardId, setBoardId] = useState("");
  const [goal, setGoal] = useState("");
  const [templateId, setTemplateId] = useState("blank");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const templatesQuery = useQuery({ queryKey: eddTemplateKeys.all(userId), queryFn: ({ signal }) => fetchEddTemplates(signal), staleTime: Infinity, retry: false });
  const templates = templatesQuery.data?.templates ?? [];

  /** Submit the create-board form and report refusals inline. */
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || !name.trim()) return;
    setBusy(true);
    setError(undefined);
    try {
      onCreated(await createEddBoard({ id: boardId.trim() || null, name: name.trim(), goal: goal.trim(), template_id: templateId || null }));
    } catch (err) {
      setError(eddErrorMessage(err, "Could not create board."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div role="dialog" aria-modal="true" aria-label="New EDD board" className={EDD_DIALOG}>
      <div className="surface-card grid w-full max-w-lg min-w-0 gap-3 rounded-2xl p-5">
        <div className="flex items-center justify-between gap-2">
          <h2 className="text-[15px] font-semibold text-text">New EDD board</h2>
          <button type="button" aria-label="Close new board modal" className="button-secondary" onClick={onClose}><X className="size-3.5" aria-hidden="true" /></button>
        </div>
        <form className="grid min-w-0 gap-3" onSubmit={(e) => void submit(e)}>
          <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Name</span><input className="input w-full min-w-0 text-[13px]" value={name} disabled={busy} required placeholder="Payments agent eval" onChange={(e) => setName(e.target.value)} /></label>
          <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Board ID (optional)</span><input className="input w-full min-w-0 font-mono text-[12px]" value={boardId} disabled={busy} placeholder="payments-agent-eval" onChange={(e) => setBoardId(e.target.value)} /></label>
          <label className="grid min-w-0 gap-1">
            <span className={EDD_LABEL}>Template</span>
            {!templatesQuery.data && templatesQuery.isError ? (
              <Failure text={eddErrorMessage(templatesQuery.error, "Could not load templates.")} onRetry={() => void templatesQuery.refetch()} />
            ) : (
              <select aria-label="Template" className="input w-full min-w-0 text-[12px]" value={templateId} disabled={busy} onChange={(e) => setTemplateId(e.target.value)}>
                {templates.length === 0 ? <option value="blank">Blank / Undecided</option> : null}
                {templates.map((tpl) => <option key={tpl.id} value={tpl.id}>{tpl.name}</option>)}
              </select>
            )}
            {templatesQuery.data && templatesQuery.isError ? <Failure text={`Could not refresh templates: ${eddErrorMessage(templatesQuery.error, "request failed")}`} onRetry={() => void templatesQuery.refetch()} /> : null}
          </label>
          <label className="grid min-w-0 gap-1"><span className={EDD_LABEL}>Goal</span><textarea rows={2} className="input w-full min-w-0 text-[12px]" value={goal} disabled={busy} placeholder="What workflow should this board evaluate?" onChange={(e) => setGoal(e.target.value)} /></label>
          {error ? <Failure text={error} /> : null}
          <div className="flex justify-end gap-2">
            <button type="button" className="button-secondary" disabled={busy} onClick={onClose}>Cancel</button>
            <button type="submit" className="button-primary" disabled={busy || !name.trim()}>{busy ? "Creating…" : "Create board"}</button>
          </div>
        </form>
      </div>
    </div>
  );
}

/** Modal previewing a stage brief on white paper using an isolated preview query key. */
function EddBriefModal({ userId, boardId, stage, onChangeStage, onClose }: { userId: string; boardId: string; stage: EddBriefStage; onChangeStage: (stage: EddBriefStage) => void; onClose: () => void }) {
  const [copied, setCopied] = useState(false);
  const briefQuery = useQuery({ queryKey: eddPreviewKeys.brief(userId, boardId, stage), queryFn: () => previewEddBrief(boardId, stage), staleTime: 0, refetchOnMount: "always", retry: false });

  /** Copy the rendered brief Markdown to the clipboard until refreshed or closed. */
  async function handleCopy() {
    if (briefQuery.data?.markdown && (await copyToClipboard(briefQuery.data.markdown))) setCopied(true);
  }

  return (
    <div role="dialog" aria-modal="true" aria-label="Stage brief preview" className={EDD_DIALOG}>
      <div className={EDD_MODAL}>
        <div className="flex min-w-0 flex-wrap items-center justify-between gap-2 border-b border-border-soft px-5 py-3">
          <div className="grid min-w-0 gap-0.5">
            <h2 className="text-[15px] font-semibold text-text">{briefQuery.data?.title || "Stage brief preview"}</h2>
            {briefQuery.data?.summary ? <p className="text-[12px] text-muted">{briefQuery.data.summary}</p> : null}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button type="button" className="button-secondary" disabled={briefQuery.isFetching} onClick={() => { setCopied(false); void briefQuery.refetch(); }}>Refresh</button>
            {briefQuery.data?.markdown ? <button type="button" className="button-secondary gap-1.5" onClick={() => void handleCopy()}>{copied ? <Check className="size-3.5" aria-hidden="true" /> : <Copy className="size-3.5" aria-hidden="true" />}{copied ? "Copied" : "Copy brief"}</button> : null}
            <button type="button" aria-label="Close brief modal" className="button-secondary" onClick={onClose}><X className="size-3.5" aria-hidden="true" /></button>
          </div>
        </div>
        <div className="grid min-h-0 min-w-0 gap-3 overflow-y-auto p-5">
          <div className="flex min-w-0 flex-wrap gap-1.5" role="group" aria-label="Brief stage">
            {BRIEF_STAGES.map((item) => (
              <button key={item.id} type="button" aria-pressed={item.id === stage} onClick={() => { setCopied(false); onChangeStage(item.id); }} className={cn("rounded-full border px-2.5 py-1 text-[11.5px] font-medium", item.id === stage ? "border-accent bg-accent-dim text-accent" : "border-border bg-elev text-muted hover:border-accent/50 hover:text-text")}>
                {item.title}
              </button>
            ))}
          </div>
          {!briefQuery.data && briefQuery.isError ? (
            <Failure text={eddErrorMessage(briefQuery.error, "Could not load stage brief.")} onRetry={() => void briefQuery.refetch()} />
          ) : null}
          {!briefQuery.data && !briefQuery.isError ? <p role="status" className="font-mono text-[11px] text-faint">Generating brief preview…</p> : null}
          {briefQuery.data ? (
            <>
              {briefQuery.isError ? <Failure text={`Could not refresh brief: ${eddErrorMessage(briefQuery.error, "request failed")}`} onRetry={() => void briefQuery.refetch()} /> : null}
              <EddPaperMarkdown markdown={briefQuery.data.markdown} />
            </>
          ) : null}
        </div>
      </div>
    </div>
  );
}
