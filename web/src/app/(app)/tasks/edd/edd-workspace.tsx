"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, Copy, Plus, Trash2, X } from "lucide-react";
import { type FormEvent, useEffect, useState } from "react";

import { RefinementAvailability } from "@/components/refinement-availability";
import { Chip } from "@/components/ui/chip";
import { Failure } from "@/components/workflow-refinement";
import {
  createEddBoard, deleteEddBoard, type EddBoard, type EddBriefStage, fetchEddBoard,
  fetchEddBoards, fetchEddTemplates, logEddIteration, type LogEddIterationInput,
  previewEddBrief, updateEddBoard,
} from "@/data/edd-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { cn } from "@/lib/utils";

import { EddAgentLoopView } from "./edd-agent-loop-view";
import { EddPaperMarkdown } from "./edd-paper-markdown";
import { EddPathsView } from "./edd-paths-view";
import { EddScaffoldModal } from "./edd-scaffold-modal";
import { EddSeedView } from "./edd-seed-view";
import {
  boardEdges, boardNodes, BRIEF_STAGES, copyToClipboard, EDD_DIALOG, EDD_LABEL, EDD_MODAL,
  EDD_VIEWS, eddErrorMessage, eddKeys, eddPreviewKeys, eddTemplateKeys, eddUrl,
  type EddView, eddViewFrom, humanToken, isEddNotFound,
} from "./edd-types";

/** Hub `/tasks?section=edd` workspace gated on refinement service availability. */
export function EddWorkspace({
  userId, canWrite, initialBoardId, initialView,
}: {
  userId: string; canWrite: boolean; initialBoardId?: string; initialView?: string;
}) {
  return (
    <section aria-label="EDD" data-docs-target="tasks-edd" tabIndex={-1} className="grid min-h-0 min-w-0 content-start gap-3">
      <RefinementAvailability userId={userId}>
        <ConfiguredEddWorkspace userId={userId} canWrite={canWrite} initialBoardId={initialBoardId} initialView={initialView} />
      </RefinementAvailability>
    </section>
  );
}

/** Live EDD workspace shell coordinating board CRUD, URL state, and non-canvas sub-views. */
function ConfiguredEddWorkspace({
  userId, canWrite, initialBoardId, initialView,
}: {
  userId: string; canWrite: boolean; initialBoardId?: string; initialView?: string;
}) {
  const queryClient = useQueryClient();
  const [selectedId, setSelectedId] = useState<string | null>(initialBoardId ?? null);
  const [view, setView] = useState<EddView>(() => eddViewFrom(initialView));
  const [newOpen, setNewOpen] = useState(false);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [deleteError, setDeleteError] = useState<string>();
  const [scaffoldOpen, setScaffoldOpen] = useState(false);
  const [briefStage, setBriefStage] = useState<EddBriefStage | null>(null);

  const boardsQuery = useQuery({ queryKey: eddKeys.boards(userId), queryFn: ({ signal }) => fetchEddBoards(signal), retry: false });
  // Live updates invalidate only stored board queries, never preview queries.
  useLiveSubjects([liveSubject.refinementEvals(userId)], eddKeys.all(userId));
  useMarkContent(queryView(boardsQuery, { keepsData: true }) === "content");

  const boards = boardsQuery.data?.boards ?? [];
  const activeBoardId = selectedId ?? boards[0]?.id ?? null;
  const boardQuery = useQuery({
    queryKey: eddKeys.board(userId, activeBoardId ?? ""),
    queryFn: ({ signal }) => fetchEddBoard(activeBoardId!, signal),
    enabled: Boolean(activeBoardId), retry: false,
  });

  /** Mirror board and view changes to the browser URL without adding history entries. */
  const syncUrl = (nextBoardId: string | null, nextView: EddView) => {
    if (typeof window !== "undefined") window.history.replaceState(null, "", eddUrl(window.location.search, nextBoardId, nextView));
  };

  /** Select a board and update the URL query string. */
  function selectBoard(nextBoardId: string | null) {
    setSelectedId(nextBoardId);
    setDeleteOpen(false);
    setDeleteError(undefined);
    syncUrl(nextBoardId, view);
  }

  /** Switch the active sub-view and update the URL query string. */
  function selectView(nextView: EddView) {
    setView(nextView);
    syncUrl(activeBoardId, nextView);
  }

  useEffect(() => {
    /** Restore local board and view state on browser back/forward navigation. */
    const onPopState = () => {
      const params = new URLSearchParams(window.location.search);
      setSelectedId(params.get("board"));
      setView(eddViewFrom(params.get("view")));
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  /** Persist a board update and keep list/detail caches aligned. */
  async function handleSaveBoard(nextBoard: EddBoard): Promise<EddBoard> {
    const saved = await updateEddBoard(nextBoard.id, nextBoard);
    queryClient.setQueryData(eddKeys.board(userId, saved.id), saved);
    void queryClient.invalidateQueries({ queryKey: eddKeys.boards(userId) });
    return saved;
  }

  /** Append an iteration entry and refresh the cached board. */
  async function handleLogIteration(input: LogEddIterationInput): Promise<EddBoard> {
    const targetId = boardQuery.data?.id ?? activeBoardId;
    if (!targetId) throw new Error("No board selected.");
    const saved = await logEddIteration(targetId, input);
    queryClient.setQueryData(eddKeys.board(userId, saved.id), saved);
    void queryClient.invalidateQueries({ queryKey: eddKeys.boards(userId) });
    return saved;
  }

  /** Delete the selected board after confirmation and return to the remaining list. */
  async function confirmDelete() {
    if (!canWrite || !activeBoardId || deleteBusy) return;
    setDeleteBusy(true);
    setDeleteError(undefined);
    try {
      await deleteEddBoard(activeBoardId);
      const remaining = boards.filter((item) => item.id !== activeBoardId);
      const nextId = remaining[0]?.id ?? null;
      queryClient.setQueryData(eddKeys.boards(userId), (current: typeof boardsQuery.data) =>
        current ? { ...current, boards: current.boards.filter((item) => item.id !== activeBoardId) } : current,
      );
      queryClient.removeQueries({ queryKey: eddKeys.board(userId, activeBoardId) });
      setDeleteOpen(false);
      setSelectedId(nextId);
      syncUrl(nextId, view);
      void queryClient.invalidateQueries({ queryKey: eddKeys.boards(userId) });
    } catch (err) {
      setDeleteError(eddErrorMessage(err, "Could not delete board."));
    } finally {
      setDeleteBusy(false);
    }
  }

  /** Apply a newly created board to the cache and select it. */
  function handleCreated(created: EddBoard) {
    queryClient.setQueryData(eddKeys.board(userId, created.id), created);
    setNewOpen(false);
    setSelectedId(created.id);
    syncUrl(created.id, view);
    void queryClient.invalidateQueries({ queryKey: eddKeys.boards(userId) });
  }

  if (!boardsQuery.data && boardsQuery.isError) {
    return <Failure text={eddErrorMessage(boardsQuery.error, "Could not load your EDD boards.")} onRetry={() => void boardsQuery.refetch()} />;
  }
  if (!boardsQuery.data) return <p role="status" className="font-mono text-[11px] text-faint">Loading EDD boards…</p>;
  const board = boardQuery.data;

  return (
    <div className="grid min-w-0 gap-3">
      {boardsQuery.isError ? <Failure text={`Could not refresh EDD boards: ${eddErrorMessage(boardsQuery.error, "request failed")}`} onRetry={() => void boardsQuery.refetch()} /> : null}

      <div className="surface-card grid min-w-0 gap-3 p-4">
        <div className="flex min-w-0 flex-wrap items-center justify-between gap-3">
          <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2">
            <label className="flex min-w-0 items-center gap-2">
              <span className={EDD_LABEL}>Board</span>
              <select aria-label="EDD board" className="input min-w-0 max-w-full text-[13px]" value={activeBoardId ?? ""} disabled={boards.length === 0} onChange={(e) => selectBoard(e.target.value || null)}>
                {boards.length === 0 ? <option value="">No boards yet</option> : null}
                {boards.map((item) => <option key={item.id} value={item.id}>{item.name || item.id}</option>)}
              </select>
            </label>
            {canWrite ? <button type="button" className="button-primary gap-1.5" onClick={() => setNewOpen(true)}><Plus className="size-3.5" aria-hidden="true" />New board</button> : null}
          </div>
          {activeBoardId ? (
            <div className="flex min-w-0 flex-wrap items-center gap-2">
              <button type="button" className="button-secondary" onClick={() => setScaffoldOpen(true)}>Validate &amp; Compose</button>
              <button type="button" className="button-secondary" onClick={() => setBriefStage("design_and_build")}>Brief</button>
              {canWrite ? <button type="button" className="button-secondary gap-1.5 text-err" onClick={() => { setDeleteError(undefined); setDeleteOpen(true); }}><Trash2 className="size-3.5" aria-hidden="true" />Delete board</button> : null}
            </div>
          ) : null}
        </div>
        <div role="tablist" aria-label="EDD views" className="flex min-w-0 flex-wrap gap-1 border-t border-border-soft pt-3">
          {EDD_VIEWS.map((item) => {
            const active = view === item.id;
            return (
              <button key={item.id} type="button" role="tab" aria-selected={active} onClick={() => selectView(item.id)} className={cn("rounded-lg px-2.5 py-1.5 text-[12px] font-medium transition-colors", active ? "bg-accent-dim text-accent shadow-[inset_0_0_0_1px_color-mix(in_oklab,var(--accent)_25%,transparent)]" : "text-muted hover:bg-elev hover:text-text")}>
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
      ) : !board && boardQuery.isError ? (
        <Failure text={isEddNotFound(boardQuery.error) ? "Board not found." : eddErrorMessage(boardQuery.error, "Could not load board.")} onRetry={() => void boardQuery.refetch()} />
      ) : !board ? (
        <p role="status" className="font-mono text-[11px] text-faint">Loading board…</p>
      ) : (
        <div className="grid min-w-0 gap-3">
          {boardQuery.isError ? <Failure text={`Could not refresh board: ${eddErrorMessage(boardQuery.error, "request failed")}`} onRetry={() => void boardQuery.refetch()} /> : null}
          {view === "paths" ? <EddPathsView key={board.id} board={board} canWrite={canWrite} onSave={handleSaveBoard} />
            : view === "seed" ? <EddSeedView key={board.id} board={board} canWrite={canWrite} onSave={handleSaveBoard} onOpenBrief={() => setBriefStage("seed_world")} onOpenScaffold={() => setScaffoldOpen(true)} />
            : view === "agent" ? <EddAgentLoopView key={board.id} board={board} canWrite={canWrite} onOpenBrief={setBriefStage} onLogIteration={handleLogIteration} />
            : <EddBoardSummary board={board} />}
        </div>
      )}

      {newOpen ? <EddNewBoardModal userId={userId} onCreated={handleCreated} onClose={() => setNewOpen(false)} /> : null}
      {deleteOpen && activeBoardId ? (
        <div role="dialog" aria-modal="true" aria-label="Delete board confirmation" className={EDD_DIALOG}>
          <div className="surface-card grid w-full max-w-md min-w-0 gap-3 rounded-2xl p-5">
            <h2 className="text-[15px] font-semibold text-text">Delete board?</h2>
            <p className="text-[12.5px] text-muted">This permanently removes <span className="font-mono text-text">{activeBoardId}</span>.</p>
            {deleteError ? <Failure text={deleteError} /> : null}
            <div className="flex justify-end gap-2">
              <button type="button" className="button-secondary" disabled={deleteBusy} onClick={() => setDeleteOpen(false)}>Cancel</button>
              <button type="button" className="button-secondary text-err" disabled={deleteBusy} onClick={() => void confirmDelete()}>{deleteBusy ? "Deleting…" : "Confirm delete"}</button>
            </div>
          </div>
        </div>
      ) : null}
      {scaffoldOpen && activeBoardId ? <EddScaffoldModal userId={userId} boardId={activeBoardId} onClose={() => setScaffoldOpen(false)} /> : null}
      {briefStage && activeBoardId ? <EddBriefModal userId={userId} boardId={activeBoardId} stage={briefStage} onChangeStage={setBriefStage} onClose={() => setBriefStage(null)} /> : null}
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
                  {node.seed_strategy && node.seed_strategy !== "none" ? <Chip tone="accent">{humanToken(String(node.seed_strategy))}</Chip> : null}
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
          ) : !briefQuery.data ? (
            <p role="status" className="font-mono text-[11px] text-faint">Generating brief preview…</p>
          ) : (
            <>
              {briefQuery.isError ? <Failure text={`Could not refresh brief: ${eddErrorMessage(briefQuery.error, "request failed")}`} onRetry={() => void briefQuery.refetch()} /> : null}
              <EddPaperMarkdown markdown={briefQuery.data.markdown} />
            </>
          )}
        </div>
      </div>
    </div>
  );
}
