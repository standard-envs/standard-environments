"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Fragment, useEffect, useImperativeHandle, useMemo, useRef, useState, type ReactNode, type Ref } from "react";
import { createPortal } from "react-dom";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { isZeroRevoked, useZeroCustomMemberPage } from "@/lib/zero-reads";
import {
  fetchCustomBenchmark,
  fetchCustomBenchmarks,
  fetchCustomBenchmarkMembers,
} from "@/data/custom-benchmarks-client";
import {
  qaRequest,
  type QaExperiment,
  type QaSession,
} from "@/data/task-qa-client";
import { usePluginCards } from "@/data/plugin-cards-hooks";
import { pluginSettingsHref } from "@/app/(app)/settings/settings-sections";
import { FourRowScroll } from "@/components/four-row-scroll";
import { ComparisonVerdicts } from "@/components/measured-verdicts";
import { Experiment } from "./experiment";
import { PromptsDraftReview } from "./prompts-draft-review";
import type { RevisionAnchor } from "./timeline";

type Target = {
  key: string;
  label: string;
  plugin?: string;
  overlay_id?: string;
  prompt_workspace?: boolean;
  paths: string[];
  default_paths?: string[];
};
type Revision = {
  refinement_id: string;
  objective: string;
  target: {
    key: string;
    benchmark_id?: string;
    paths: string[];
    request: { plugin?: string; overlay_id?: string; prompt_workspace?: boolean };
  };
  status: string;
  execution_status: string | null;
  error: string | null;
  active_refinement_id?: string | null;
  candidate: {
    rationale?: string;
    evaluation_notes?: string;
    counterexamples?: string[];
    changes?: {
      path: string;
      claims: {
        rationale: string;
        basis: string;
        source_ids: string[];
        expected_effect: string;
        limitations: string[];
      }[];
    }[];
  };
  diffs?: { path: string; diff: string }[];
  feedback: { reason?: string; outcome?: string; decision?: string; refinement_id?: string }[];
  evidence_unavailable?: boolean;
  artifact_unavailable?: boolean;
  proposal_id: string | null;
  candidate_overlay_id?: string | null;
  experiment?: (QaExperiment & { benchmark_id: string }) | null;
  evaluation?: { group_ids?: string[]; benchmark_id?: string };
  discussion?: { turn_ids: string[]; omitted_turns: number; omitted_bytes: number };
  created_at?: string;
};

export type RefinementHandle = { prepare: (objective: string) => Promise<boolean> };

/** Match the API's objective limit without shortening the saved discussion. */
export function refinementObjectiveError(objective: string): string | null {
  return [...objective].length > 16000
    ? "Use an objective of 16,000 characters or fewer. Enter a concise objective above; your full saved discussion is unchanged."
    : null;
}

/** Whether a retained revision still targets the currently available skill bundle. */
function targetMatchesRevision(target: Target, revision: Revision): boolean {
  return target.prompt_workspace
    ? revision.target.request.prompt_workspace === true
    : target.plugin
      ? target.plugin === revision.target.request.plugin
      : target.overlay_id === revision.target.request.overlay_id;
}

/** Review skill revisions and save benchmark candidates into Prompts drafts. */
export function Refinement({
  row,
  benchmarkId,
  active,
  ref,
  onObjectiveChange,
  onAvailabilityChange,
  reviewContainer,
  revisionSlots,
  onRevisionsChange,
  onPrepareError,
}: {
  row: QaSession;
  benchmarkId?: string;
  active?: boolean;
  ref?: Ref<RefinementHandle>;
  onObjectiveChange: (objective: string) => void;
  onAvailabilityChange?: (available: boolean) => void;
  reviewContainer?: HTMLDivElement | null;
  /** Transcript places for recent revisions; given, each card renders where it was prepared. */
  revisionSlots?: ReadonlyMap<string, HTMLElement>;
  onRevisionsChange?: (revisions: RevisionAnchor[]) => void;
  onPrepareError?: (error: string) => void;
}) {
  const client = useQueryClient();
  const [prepared, setPrepared] = useState<Revision | null>(null);
  const review = useRef<HTMLDivElement>(null);
  const [expanded, setExpanded] = useState(false);
  const open = active ?? expanded;
  const [historyOffset, setHistoryOffset] = useState(0);
  const [activeOnly, setActiveOnly] = useState(false);
  const historyPageSize = 20;
  const [targetKey, setTargetKey] = useState("");
  const [pathSelection, setPathSelection] = useState<{
    targetKey: string;
    promptSelection: string;
    paths: string[];
  } | null>(null);
  const [parentId, setParentId] = useState<string | null>(null);
  const [historyId, setHistoryId] = useState("");
  const [historyOpen, setHistoryOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const attempt = useRef({ signature: "", id: "" });
  const [error, setError] = useState("");
  const base = `/sessions/${row.session_id}`;
  /** Release optimistic state only after the server's first page includes that revision. */
  async function readRevisions(offset: number, onlyActive: boolean, signal: AbortSignal) {
    const saved = await qaRequest<Revision[]>(`${base}/refinements?offset=${offset}&limit=${historyPageSize}&active_only=${onlyActive}`, "GET", undefined, signal);
    if (offset === 0 && !onlyActive) {
      setPrepared((current) => current && saved.some((item) => item.refinement_id === current.refinement_id) ? null : current);
    }
    return saved;
  }

  const targets = useQuery({
    queryKey: ["refinement-targets", benchmarkId ?? null, row.session_id],
    enabled: open,
    queryFn: ({ signal }) =>
      qaRequest<Target[]>(
        `${base}/refinement-targets`,
        "GET",
        undefined,
        signal,
      ),
  });
  const separateHistory = historyOffset !== 0 || activeOnly;
  const currentRevisions = useQuery({
    queryKey: ["refinements", row.session_id, 0, false],
    enabled: Boolean(row.session_id),
    queryFn: ({ signal }) => readRevisions(0, false, signal),
  });
  const pagedRevisions = useQuery({
    queryKey: ["refinements", row.session_id, historyOffset, activeOnly],
    enabled: open && separateHistory,
    queryFn: ({ signal }) => readRevisions(historyOffset, activeOnly, signal),
  });
  const revisions = separateHistory ? pagedRevisions : currentRevisions;
  const currentRevision = (prepared ? currentRevisions.data?.find((item) => item.refinement_id === prepared.refinement_id)
    : currentRevisions.data?.[0]) ?? prepared;
  const preparedId = prepared?.refinement_id;
  const historyError = revisions.error === currentRevisions.error ? null : revisions.error;
  const inline = revisionSlots !== undefined;
  // The first history page, plus a just-prepared revision the next refresh has not returned yet.
  const inlineRevisions = useMemo(() => {
    const saved = currentRevisions.data ?? [];
    return prepared && !saved.some((item) => item.refinement_id === prepared.refinement_id) ? [prepared, ...saved] : saved;
  }, [currentRevisions.data, prepared]);
  useEffect(() => {
    onRevisionsChange?.(inlineRevisions.map(({ refinement_id, created_at }) => ({ refinement_id, created_at })));
  }, [inlineRevisions, onRevisionsChange]);
  const preparedSlot = preparedId ? revisionSlots?.get(preparedId) : undefined;
  /** Whether the transcript already shows revision *id*. */
  const shownInChat = (id: string) => inline
    ? inlineRevisions.some((item) => item.refinement_id === id)
    : id === currentRevision?.refinement_id;

  /** Put the newly prepared proposal in the chat's visible reading and keyboard path. */
  useEffect(() => {
    if (!preparedId || !(reviewContainer || preparedSlot)) return;
    review.current?.scrollIntoView?.({ block: "start" });
    review.current?.focus();
  }, [preparedId, reviewContainer, preparedSlot]);
  const settings = usePluginCards(open);
  const configured = settings.data?.find(
    (item) => item.plugin === "skill-refinement",
  );
  const selectedKey = targets.data?.some((value) => value.key === targetKey)
    ? targetKey
    : targets.data?.find((value) => value.prompt_workspace)?.key || "";
  const target = targets.data?.find((value) => value.key === selectedKey);
  const defaultPaths = target?.default_paths ?? target?.paths ?? [];
  const promptSelectionKey = target?.prompt_workspace ? JSON.stringify(target.default_paths ?? null) : "";
  if (pathSelection && pathSelection.promptSelection !== promptSelectionKey) setPathSelection(null);
  const selectedPaths = pathSelection?.targetKey === selectedKey && pathSelection.promptSelection === promptSelectionKey
    ? pathSelection.paths.filter((path) => target?.paths.includes(path))
    : defaultPaths;
  const parentRevision = parentId
    ? [currentRevision, ...inlineRevisions, ...revisions.data ?? []].find((revision) => revision?.refinement_id === parentId)
    : undefined;
  const selectedParentId = parentRevision && target &&
    targetMatchesRevision(target, parentRevision) &&
    parentRevision.target.paths.every((path) => target.paths.includes(path))
    ? parentId
    : null;
  const effectiveHistoryId = revisions.data?.some((revision) => revision.refinement_id === historyId)
    ? historyId
    : revisions.data?.[0]?.refinement_id ?? "";
  const folders = [...new Set(target?.paths.map((path) => path.split("/")[0]))];
  const canPrepare = !busy && Boolean(target) && selectedPaths.length > 0;
  useEffect(() => { onAvailabilityChange?.(canPrepare); }, [canPrepare, onAvailabilityChange]);

  /** Keep the current proposal available while history pages and filters change. */
  function rememberRevision(revision: Revision) {
    setPrepared(revision);
    client.setQueryData<Revision[]>(["refinements", row.session_id, 0, false], (saved) => [
      revision, ...(saved ?? []).filter((item) => item.refinement_id !== revision.refinement_id),
    ]);
  }

  /** Reuse the revision's file scope and feedback for the next explicit proposal. */
  async function revise(revision: Revision) {
    const loaded = await targets.refetch();
    if (loaded.error) throw loaded.error;
    const available = loaded.data;
    const selected = available?.find((item) => targetMatchesRevision(item, revision));
    if (selected && revision.target.paths.every((path) => selected.paths.includes(path))) {
      setTargetKey(selected.key);
      setPathSelection({ targetKey: selected.key, promptSelection: selected.prompt_workspace ? JSON.stringify(selected.default_paths ?? null) : "", paths: revision.target.paths });
      onObjectiveChange(revision.objective);
      setParentId(revision.refinement_id);
      setError("");
      attempt.current = { signature: "", id: "" };
    } else if (selected) {
      throw new Error("This revision includes files no longer enabled in Prompts. Select the available files above and prepare a new refinement.");
    } else {
      throw new Error("This revision targets a skill outside the current Prompts selection. Prepare a new refinement from the enabled skills above.");
    }
  }

  /** Freeze the request first; launching it is a separate, explicit action. */
  async function prepare(objective: string) {
    const objectiveError = refinementObjectiveError(objective);
    if (objectiveError) {
      if (onPrepareError) onPrepareError(objectiveError);
      else setError(objectiveError);
      return false;
    }
    if (!target || !canPrepare || !objective.trim()) return false;
    const signature = JSON.stringify([
      selectedKey,
      target.paths,
      selectedPaths,
      objective,
      selectedParentId,
      row.context_revision,
      row.turns.filter((turn) => ["completed", "failed", "interrupted"].includes(turn.status)).map((turn) => turn.turn_id),
    ]);
    if (signature !== attempt.current.signature)
      attempt.current = { signature, id: crypto.randomUUID() };
    setBusy(true);
    setError("");
    onPrepareError?.("");
    try {
      const created = await qaRequest<Revision>(`${base}/refinements`, "POST", {
        request_id: attempt.current.id,
        objective,
        plugin: target.plugin ?? null,
        overlay_id: target.overlay_id ?? null,
        prompt_workspace: target.prompt_workspace ?? false,
        editable_paths: selectedPaths,
        parent_id: selectedParentId,
        expected_context_revision: row.context_revision,
      });
      rememberRevision(created);
      setParentId(null);
      attempt.current = { signature: "", id: "" };
      setHistoryOffset(0);
      setActiveOnly(false);
      setHistoryId(created.refinement_id);
      setHistoryOpen(true);
      void client.invalidateQueries({ queryKey: ["refinements", row.session_id] });
      return true;
    } catch (cause) {
      if (onPrepareError) onPrepareError(String(cause));
      else setError(String(cause));
      return false;
    } finally {
      setBusy(false);
    }
  }
  useImperativeHandle(ref, () => ({ prepare }));

  const currentCard = currentRevision || currentRevisions.error ? <div ref={review} role="region" aria-label="Current proposal" tabIndex={-1}
    className="rounded focus-visible:outline-2 focus-visible:outline-accent">
    {currentRevisions.error ? <div role="alert" className="space-y-2 p-3 text-sm text-err">
      <p>Could not load the current proposal: {currentRevisions.error.message}</p>
      <button className="button-secondary" disabled={currentRevisions.isFetching}
        onClick={() => void currentRevisions.refetch()}>Retry current proposal</button>
    </div> : null}
    {currentRevision ? <RevisionCard key={currentRevision.refinement_id} revision={currentRevision} base={base} benchmarkId={benchmarkId}
      onUpdate={rememberRevision} onRefresh={async () => { await currentRevisions.refetch(); }}
      onRevise={() => revise(currentRevision)} /> : null}
  </div> : null;

  /** One revision's card in the transcript; the newest is the current proposal. */
  const inlineCard = (revision: Revision) => {
    const current = revision.refinement_id === currentRevision?.refinement_id;
    const card = <RevisionCard revision={revision} base={base} benchmarkId={benchmarkId}
      onUpdate={current ? rememberRevision : undefined}
      onRefresh={async () => { await currentRevisions.refetch(); }}
      onRevise={() => revise(revision)} />;
    return current
      ? <div ref={review} role="region" aria-label="Current proposal" tabIndex={-1}
        className="rounded focus-visible:outline-2 focus-visible:outline-accent">{card}</div>
      : <EarlierProposal revision={revision}>{card}</EarlierProposal>;
  };
  const loadError = currentRevisions.error ? <div role="alert" className="space-y-2 p-3 text-sm text-err">
    <p>Could not load the current proposal: {currentRevisions.error.message}</p>
    <button className="button-secondary" disabled={currentRevisions.isFetching}
      onClick={() => void currentRevisions.refetch()}>Retry current proposal</button>
  </div> : null;

  return <>
    {inline ? inlineRevisions.map((revision) => {
      const slot = revisionSlots.get(revision.refinement_id);
      return slot ? createPortal(inlineCard(revision), slot, revision.refinement_id) : null;
    }) : null}
    {inline && loadError && reviewContainer ? createPortal(loadError, reviewContainer) : null}
    {!inline && reviewContainer && currentCard ? createPortal(currentCard, reviewContainer) : null}
    {!inline && currentCard && !reviewContainer ? currentCard : null}
    {(
    <details
      hidden={active === false}
      className="shrink-0 border-b border-border-soft p-4 text-sm"
      open={open}
      onToggle={(event) => setExpanded(event.currentTarget.open)}
    >
      <summary className="cursor-pointer font-semibold">Refine a skill</summary>
      {open ? (
        <div className="mt-3 space-y-3">
          <p className="text-xs text-muted">
            Discuss changes using Refine skills, then Prepare proposal. Each proposal appears in the conversation, and
            launching or {benchmarkId ? "applying it to Prompts drafts" : "activating it"} needs your review.
          </p>
          {target?.prompt_workspace ? (
            <p className="font-medium">Skills from Prompts · {folders.length} enabled</p>
          ) : (
          <label className="block">
            Skill
            <select
              className="block w-full rounded border border-border-soft bg-panel p-2"
              value={selectedKey}
              onChange={(event) => {
                setTargetKey(event.target.value);
                setPathSelection(null);
                setParentId(null);
                setError("");
                attempt.current = { signature: "", id: "" };
              }}
            >
              <option value="">
                Select a skill bundle
              </option>
              {targets.data?.map((item) => (
                <option key={item.key} value={item.key}>
                  {item.label}
                </option>
              ))}
            </select>
          </label>
          )}
          {targets.data?.length === 0 && benchmarkId ? (
            <p>No editable skills are enabled. Select skill folders with Pick prompts in this benchmark’s Prompts screen.</p>
          ) : null}
          <details>
            <summary className="cursor-pointer font-medium">Skill files · {folders.length} skills · {selectedPaths.length} files selected</summary>
            <div className="mt-2 overflow-hidden rounded-[10px] border border-border-soft">
              {/* Rows span several fieldsets, but the viewport is observed and every render
                  re-measures, so a rail resize or new rows still recompute the six-row height. */}
              <FourRowScroll label="Skill files" rows={6} rowSelector="[data-file-row]">
                {folders.map((folder) => {
                  const files = target?.paths.filter((path) => path.startsWith(`${folder}/`)) ?? [];
                  const ticked = files.filter((path) => selectedPaths.includes(path));
                  const allSelected = ticked.length === files.length;
                  const shared = sharedFolder(files);
                  /** Keep *paths* as this target's file choice. */
                  const choose = (paths: string[]) => setPathSelection({
                    targetKey: selectedKey,
                    promptSelection: promptSelectionKey,
                    paths,
                  });
                  return (
                    <fieldset key={folder} className="m-0 min-w-0 border-0 p-0">
                      <legend className="sr-only">{folder}</legend>
                      <label data-file-row className="sticky top-0 z-[1] flex cursor-pointer items-start gap-2 border-b border-border-soft bg-elev px-2.5 py-1.5 font-medium">
                        <input type="checkbox" aria-label={folder} checked={allSelected}
                          ref={(element) => { if (element) element.indeterminate = ticked.length > 0 && !allSelected; }}
                          onChange={() => choose(allSelected
                            ? selectedPaths.filter((path) => !files.includes(path))
                            : [...new Set([...selectedPaths, ...files])])} />
                        <PathText path={shared} />
                        <span className="shrink-0 font-mono tabular-nums text-faint">{ticked.length}/{files.length}</span>
                      </label>
                      <ul>
                        {files.map((path) => (
                          <li key={path} data-file-row className="border-b border-border-soft">
                            <label title={path} className="flex cursor-pointer items-start gap-2 py-1.5 pl-6 pr-2.5 hover:bg-elev">
                              <input
                                type="checkbox"
                                aria-label={path}
                                checked={selectedPaths.includes(path)}
                                onChange={() => choose(selectedPaths.includes(path)
                                  ? selectedPaths.filter((value) => value !== path)
                                  : [...selectedPaths, path])}
                              />
                              <PathText path={path.slice(shared.length)} />
                            </label>
                          </li>
                        ))}
                      </ul>
                    </fieldset>
                  );
                })}
              </FourRowScroll>
            </div>
          </details>
          {selectedParentId ? (
            <p>Using feedback from revision {selectedParentId.slice(0, 8)}. <button onClick={() => setParentId(null)}>Use current draft without older feedback</button></p>
          ) : null}
          <p className="text-xs">
            {configured?.model
              ? `Refinement runs with ${configured.agent} · ${configured.model}. `
              : "Configure Skill refinement before launching. "}
            <a href={pluginSettingsHref(configured?.plugin)} className="underline">Settings → Plugins → Skill refinement</a>
          </p>
          {targets.error ? (
            <div role="alert" className="text-err">
              <p>{targets.error.message}</p>
              <button
                className="button-secondary"
                disabled={targets.isFetching}
                onClick={() => void targets.refetch()}
              >
                {targets.isFetching ? "Retrying…" : "Retry loading skills"}
              </button>
            </div>
          ) : null}
          {error || historyError ? (
            <p role="alert" className="text-err">
              {error || historyError?.message}
            </p>
          ) : null}
          <details open={historyOpen} onToggle={(event) => {
            const opening = event.currentTarget.open;
            setHistoryOpen(opening);
            if (opening && !historyOpen && !separateHistory) void currentRevisions.refetch();
          }}>
          <summary className="cursor-pointer font-semibold">Refinement history · newest first</summary>
          <div className="space-y-3 py-3">
          <div className="flex flex-wrap items-center gap-2">
            <label className="flex gap-2">
              <input type="checkbox" checked={activeOnly} onChange={(event) => {
                setActiveOnly(event.target.checked); setHistoryOffset(0); setHistoryId("");
              }} />
              Currently active only
            </label>
            <button className="button-secondary" disabled={revisions.isFetching || historyOffset === 0}
              onClick={() => { setHistoryOffset((offset) => Math.max(0, offset - historyPageSize)); setHistoryId(""); }}>
              Newer revisions
            </button>
            <button className="button-secondary" disabled={revisions.isFetching || (revisions.data?.length ?? 0) < historyPageSize}
              onClick={() => { setHistoryOffset((offset) => offset + historyPageSize); setHistoryId(""); }}>
              Older revisions
            </button>
          </div>
          {revisions.data?.length ? <label className="block">Saved revision
            <select aria-label="Saved revision" value={effectiveHistoryId}
              className="block w-full rounded border border-border-soft bg-panel p-2"
              onChange={(event) => setHistoryId(event.target.value)}>
              {revisions.data.map((revision, index) => <option key={revision.refinement_id} value={revision.refinement_id}>
                {historyOffset === 0 && index === 0 ? "Latest · " : ""}{revision.objective} · {revision.status}
              </option>)}
            </select>
          </label> : <p className="text-xs text-muted">No saved revisions in this history.</p>}
          {effectiveHistoryId && shownInChat(effectiveHistoryId) ? <p className="text-xs text-muted">Shown in the conversation.{inline ? <>{" "}
            <button onClick={() => revisionSlots.get(effectiveHistoryId)?.scrollIntoView?.({ block: "start" })}>Go to proposal</button></> : null}</p> : null}
          {revisions.data?.filter((revision) => revision.refinement_id === effectiveHistoryId && !shownInChat(revision.refinement_id)).map((revision) => (
            <RevisionCard
              key={revision.refinement_id}
              revision={revision}
              base={base}
              benchmarkId={benchmarkId}
              onRefresh={async () => {
                await revisions.refetch();
              }}
              onRevise={() => revise(revision)}
            />
          ))}
          </div>
          </details>
        </div>
      ) : null}
    </details>
    )}
  </>;
}

/** An older revision, collapsed so the transcript stays readable; its card mounts when opened. */
function EarlierProposal({ revision, children }: { revision: Revision; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  return <details role="region" aria-label="Earlier proposal" className="rounded border border-border-soft p-3 text-sm"
    onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary className="cursor-pointer">Earlier proposal · {revision.objective} · {revision.status}</summary>
    {open ? <div className="pt-3">{children}</div> : null}
  </details>;
}

/** Resolve the evaluation task picker page from Zero, pending state, or REST fallback. */
function resolveEvalMembers(
  zeroPage: { items: readonly { taskId: string; name: string }[]; total: number; next: number | null } | undefined,
  zeroPending: boolean,
  rest: {
    data?: { items: readonly { task: { id: string; name: string } }[]; total: number };
    isFetching: boolean;
    error: Error | null;
  },
) {
  if (zeroPage !== undefined) {
    return {
      data: {
        items: zeroPage.items.map((row) => ({ task: { id: row.taskId, name: row.name } })),
        total: zeroPage.total,
        next: zeroPage.next,
      },
      isFetching: false,
      error: null as Error | null,
    };
  }
  if (zeroPending) {
    return { data: undefined, isFetching: true, error: null as Error | null };
  }
  return {
    data: rest.data
      ? { items: rest.data.items, total: rest.data.total, next: null as number | null }
      : undefined,
    isFetching: rest.isFetching,
    error: rest.error,
  };
}

/** Keep one revision’s evidence, evaluation selection and decision state together. */
function RevisionCard({
  revision,
  base,
  benchmarkId,
  onRefresh,
  onRevise,
  onUpdate,
}: {
  revision: Revision;
  base: string;
  benchmarkId?: string;
  onRefresh: () => Promise<void>;
  onRevise: () => Promise<void>;
  onUpdate?: (revision: Revision) => void;
}) {
  const [reason, setReason] = useState("");
  const isPrompts = revision.target.request?.prompt_workspace === true;
  const [evaluationBenchmark, setEvaluationBenchmark] = useState(
    revision.target.benchmark_id ?? benchmarkId ?? "",
  );
  const [tasks, setTasks] = useState<string[]>([]);
  const [taskOffset, setTaskOffset] = useState(0);
  const [taskCursors, setTaskCursors] = useState<readonly (number | undefined)[]>([undefined]);
  const taskPageSize = 100;
  const [busy, setBusy] = useState(false);
  const [revising, setRevising] = useState(false);
  const [error, setError] = useState("");
  const [sourceId, setSourceId] = useState("");
  const source = useQuery({
    queryKey: ["refinement-source", base, revision.refinement_id, sourceId],
    enabled: !!sourceId,
    queryFn: ({ signal }) =>
      qaRequest<{
        text: string;
        path: string;
        digest: string;
        kind: string;
        omitted_bytes: number;
      }>(
        `${base}/refinements/${revision.refinement_id}/evidence?source_id=${encodeURIComponent(sourceId)}`,
        "GET",
        undefined,
        signal,
      ),
  });
  const ready = revision.status === "proposed" && !revision.evidence_unavailable && !revision.artifact_unavailable;
  const targetBenchmark = revision.target.benchmark_id;
  const benchmarks = useQuery({
    queryKey: ["refinement-benchmarks", base, targetBenchmark],
    enabled: ready && !revision.experiment,
    // A benchmark's skills are evaluated in that benchmark, and an admin's own list omits other accounts' benchmarks.
    queryFn: async ({ signal }) => targetBenchmark
      ? [await fetchCustomBenchmark(targetBenchmark, signal)]
      : fetchCustomBenchmarks(signal),
  });
  const eligibleBenchmarks = benchmarks.data?.filter(
    (item) => item.visibility === "private" && !item.archivedAt,
  );
  const selectedBenchmark = eligibleBenchmarks?.some((item) => item.benchmarkId === evaluationBenchmark)
    ? evaluationBenchmark : "";
  const pickerEnabled = ready && !!selectedBenchmark && !revision.experiment;
  const pageIndex = Math.floor(taskOffset / taskPageSize);
  const pageCursor = taskCursors[pageIndex];
  const hasZeroCursor = pageIndex === 0 || pageCursor !== undefined;
  const zeroMembers = useZeroCustomMemberPage(
    selectedBenchmark && hasZeroCursor
      ? { benchmarkId: selectedBenchmark, after: pageCursor, limit: taskPageSize }
      : undefined,
    pickerEnabled && hasZeroCursor,
  );
  const zeroMemberPage =
    zeroMembers !== undefined && zeroMembers !== ZERO_PENDING && !isZeroRevoked(zeroMembers)
      ? zeroMembers
      : undefined;
  const zeroMembersPending = zeroMembers === ZERO_PENDING;
  const restMembers = useQuery({
    queryKey: ["refinement-eval-tasks", base, selectedBenchmark, taskOffset],
    enabled: pickerEnabled && (zeroMembers === undefined || isZeroRevoked(zeroMembers)),
    queryFn: ({ signal }) => fetchCustomBenchmarkMembers(
      selectedBenchmark, { offset: taskOffset, limit: taskPageSize }, signal,
    ),
  });
  const members = resolveEvalMembers(zeroMemberPage, zeroMembersPending, restMembers);

  /** Read the revision again after a storage failure hid its retained artifacts. */
  async function retryArtifacts() {
    setBusy(true);
    setError("");
    try {
      await onRefresh();
    } finally {
      setBusy(false);
    }
  }

  /** Preserve the candidate and display any refusal beside the requested action. */
  async function action(suffix: string, body?: unknown) {
    setBusy(true);
    setError("");
    try {
      const updated = await qaRequest<Revision>(
        `${base}/refinements/${revision.refinement_id}/${suffix}`,
        "POST",
        body,
      );
      if (suffix === "launch") onUpdate?.(updated);
      await onRefresh();
    } catch (cause) {
      setError(String(cause));
      await onRefresh();
    } finally {
      setBusy(false);
    }
  }

  /** Load revision controls before selecting a parent, with failures beside this action. */
  async function requestRevision() {
    setBusy(true);
    setRevising(true);
    setError("");
    try {
      await onRevise();
    } catch (cause) {
      setError(String(cause));
    } finally {
      setRevising(false);
      setBusy(false);
    }
  }

  /** Keep the evidence and diff presentation common to both review paths. */
  function renderEvidence(onDiffOpened: (path: string) => void) {
    return (
      <>
        {revision.candidate.rationale ? (
          <p>{revision.candidate.rationale}</p>
        ) : null}
        {revision.diffs?.map((file) => (
          <details key={file.path} onToggle={(event) => {
            if (event.currentTarget.open) onDiffOpened(file.path);
          }}>
            <summary>{file.path}</summary>
            <pre className="max-h-72 overflow-auto whitespace-pre-wrap text-xs">
              {file.diff}
            </pre>
          </details>
        ))}
        {revision.candidate.changes?.map((change) => (
          <details key={change.path}>
            <summary>Evidence for {change.path}</summary>
            {change.claims.map((claim, index) => (
              <div className="space-y-1 py-2" key={index}>
                <p>
                  {claim.basis}: {claim.rationale}
                </p>
                <p>Expected effect: {claim.expected_effect}</p>
                <p>{claim.limitations.join(" · ")}</p>
                <div className="flex flex-wrap gap-2">
                  {claim.source_ids.map((id, sourceIndex) => (
                    <button
                      key={id}
                      className="button-secondary"
                      onClick={() => setSourceId(id)}
                    >
                      Read source {sourceIndex + 1}
                    </button>
                  ))}
                </div>
              </div>
            ))}
          </details>
        ))}
        {sourceId ? (
          <aside className="rounded border border-border-soft p-2">
            <button className="button-secondary" onClick={() => setSourceId("")}>
              Close evidence
            </button>
            {source.data ? (
              <>
                <p>
                  {source.data.kind} · {source.data.path}
                </p>
                <p className="break-all text-xs">{source.data.digest}</p>
                <pre className="max-h-64 overflow-auto whitespace-pre-wrap text-xs">
                  {source.data.text}
                </pre>
                {source.data.omitted_bytes ? (
                  <p>
                    {source.data.omitted_bytes} more bytes remain in the retained
                    source file.
                  </p>
                ) : null}
              </>
            ) : (
              <p>{source.error?.message ?? "Loading evidence…"}</p>
            )}
          </aside>
        ) : null}
        {revision.candidate.counterexamples?.map((value, index) => (
          <p key={index} className="text-xs">
            {value}
          </p>
        ))}
        {revision.candidate.evaluation_notes ? (
          <p>{revision.candidate.evaluation_notes}</p>
        ) : null}
      </>
    );
  }

  return (
    <section className="space-y-3 rounded border border-border-soft p-3">
      <h3 className="font-semibold">{revision.objective}</h3>
      <p role="status">
        {revision.status}{" "}
        {revision.execution_status
          ? `· execution ${revision.execution_status}`
          : ""}{" "}
        · {revision.refinement_id.slice(0, 8)}
      </p>
      {revision.discussion ? <p className="text-xs text-muted">
        Prepared with {revision.discussion.turn_ids.length} discussion turn{revision.discussion.turn_ids.length === 1 ? "" : "s"}.
        {revision.discussion.omitted_turns || revision.discussion.omitted_bytes ? ` ${revision.discussion.omitted_turns} older turns and ${revision.discussion.omitted_bytes} bytes omitted.` : ""}
      </p> : null}
      {revision.error || error ? (
        <p role="alert" className="text-err">
          {error || revision.error}
        </p>
      ) : null}
      {revision.artifact_unavailable ? (
        <button className="button-secondary" disabled={busy} onClick={() => void retryArtifacts()}>
          {busy ? "Retrying…" : "Retry artifacts"}
        </button>
      ) : null}
      {/* Only admins reach this card (Task QA is admin-only), and Roll back reads no source
          evidence (test_legacy_archived_source_preserves_activation_recovery), so this holds. */}
      {revision.evidence_unavailable ? <p>Source access is unavailable. You can still roll back an active revision.</p> : null}
      {revision.status === "prepared" && !revision.evidence_unavailable ? (
        <button
          className="button-primary"
          disabled={busy}
          onClick={() => void action("launch")}
        >
          {busy ? "Launching refinement…" : "Launch refinement"}
        </button>
      ) : null}
      {isPrompts ? (
        <PromptsDraftReview
          refinementId={revision.refinement_id}
          base={base}
          benchmarkId={revision.target.benchmark_id}
          candidateOverlayId={revision.candidate_overlay_id}
          feedback={revision.feedback}
          diffPaths={revision.diffs?.map((file) => file.path) ?? []}
          ready={ready}
          busy={busy}
          revising={revising}
          onBusyChange={setBusy}
          onClearError={() => setError("")}
          onRefresh={onRefresh}
          onRevise={() => void requestRevision()}
          renderEvidence={renderEvidence}
        />
      ) : renderEvidence(() => {})}
      {ready && !isPrompts ? <button className="button-secondary" disabled={busy} onClick={() => void requestRevision()}>{revising ? "Loading skills…" : "Revise proposal"}</button> : null}
      {ready && !revision.experiment ? (
        <>
          <label className="block">
            Evaluation benchmark
            <select
              className="block w-full border border-border-soft bg-panel p-2"
              value={selectedBenchmark}
              onChange={(event) => {
                setEvaluationBenchmark(event.target.value);
                setTasks([]);
                setTaskOffset(0);
                setTaskCursors([undefined]);
              }}
            >
              <option value="">Choose evaluation tasks</option>
              {eligibleBenchmarks?.map((item) => (
                <option key={item.benchmarkId} value={item.benchmarkId}>
                  {item.name}
                </option>
              ))}
            </select>
          </label>
          <p className="text-xs">
            Choose independent cases with a fixed evaluator. For an analyst
            skill, select your analysis evaluation benchmark.
          </p>
          {members.data?.items.map(({ task }) => (
            <label key={task.id} className="flex gap-2">
              <input
                type="checkbox"
                checked={tasks.includes(task.id)}
                disabled={!tasks.includes(task.id) && tasks.length >= 200}
                onChange={() =>
                  setTasks((current) =>
                    current.includes(task.id)
                      ? current.filter((id) => id !== task.id)
                      : current.length < 200 ? [...current, task.id] : current,
                  )
                }
              />
              {task.name}
            </label>
          ))}
          {selectedBenchmark ? (
            <div className="flex items-center gap-2">
              <button className="button-secondary" disabled={members.isFetching || taskOffset === 0}
                onClick={() => setTaskOffset((offset) => Math.max(0, offset - taskPageSize))}>
                Previous tasks
              </button>
              <span>{tasks.length} / 200 selected · Page {Math.floor(taskOffset / taskPageSize) + 1}</span>
              <button className="button-secondary"
                disabled={members.isFetching || !members.data || (zeroMemberPage !== undefined ? zeroMemberPage.next === null : taskOffset + taskPageSize >= members.data.total)}
                onClick={() => {
                  const nextCursor = members.data?.next ?? undefined;
                  setTaskCursors((current) => {
                    const next = [...current.slice(0, pageIndex + 1)];
                    next[pageIndex + 1] = nextCursor;
                    return next;
                  });
                  setTaskOffset((offset) => offset + taskPageSize);
                }}>
                Next tasks
              </button>
            </div>
          ) : null}
          {members.error || benchmarks.error ? (
            <p role="alert">
              {members.error?.message || benchmarks.error?.message}
            </p>
          ) : null}
          <button
            className="button-secondary"
            disabled={busy || !selectedBenchmark || !tasks.length}
            onClick={() =>
              void action("experiment", {
                benchmark_id: selectedBenchmark,
                task_ids: tasks,
              })
            }
          >
            Configure baseline / candidate comparison
          </button>
        </>
      ) : null}
      {ready &&
      revision.experiment &&
      revision.proposal_id &&
      !revision.evaluation?.group_ids?.length ? (
        <Experiment
          benchmarkId={revision.experiment.benchmark_id}
          experiment={{
            proposalId: revision.proposal_id,
            spec: revision.experiment,
          }}
          onLaunched={() => void onRefresh()}
        />
      ) : null}
      {revision.evaluation?.group_ids?.map((id, index) => (
        <a
          key={id}
          className="block underline"
          href={`/benchmarks/custom/${revision.evaluation?.benchmark_id}?view=runs&group=${id}`}
        >
          Review {index === 0 ? "baseline" : "candidate"} evaluation
        </a>
      ))}
      {revision.evaluation?.group_ids?.length ? <ComparisonVerdicts groupIds={revision.evaluation.group_ids.slice(0, 1)} /> : null}
      {(!isPrompts || !ready) && (ready || revision.status === "active") ? (
        <>
          <label className="block">
            Review feedback
            <textarea
              className="block w-full border border-border-soft bg-panel p-2"
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              placeholder="Explain your decision, including quality and regressions."
            />
          </label>
          {ready ? (
            <>
              <button
                className="button-secondary"
                disabled={busy || !reason.trim()}
                onClick={() =>
                  void action("decision", { decision: "reject", reason })
                }
              >
                Reject with feedback
              </button>
              {revision.evaluation?.group_ids?.length ? (
                <button
                  className="button-primary"
                  disabled={busy || !reason.trim()}
                  onClick={() =>
                    void action("decision", {
                      decision: "activate",
                      reason,
                      expected_active_id: revision.active_refinement_id,
                    })
                  }
                >
                  Activate privately after review
                </button>
              ) : null}
            </>
          ) : (
            <button
              className="button-secondary"
              disabled={busy || !reason.trim()}
              onClick={() =>
                void action("decision", {
                  decision: "rollback",
                  reason,
                  expected_active_id: revision.active_refinement_id,
                })
              }
            >
              Roll back
            </button>
          )}
        </>
      ) : null}
      {revision.feedback.map((item, index) => (
        <p key={index} className="text-xs">
          {item.reason}
          {item.outcome ? <span className="block">{item.outcome}</span> : null}
        </p>
      ))}
      {["rejected", "invalid", "rolled_back"].includes(revision.status) ||
      ["failed", "cancelled"].includes(revision.execution_status ?? "") ||
      revision.status === "no_candidate" ? (
        <button className="button-secondary" onClick={() => void requestRevision()} disabled={busy || revision.evidence_unavailable}>
          {revising ? "Loading skills…" : "Revise with feedback"}
        </button>
      ) : null}
    </section>
  );
}

/** The folder every one of *paths* sits in, with its trailing slash; "" when they share none. */
function sharedFolder(paths: readonly string[]): string {
  const folders = paths.map((path) => path.split("/").slice(0, -1));
  const first = folders[0] ?? [];
  let depth = 0;
  while (depth < first.length && folders.every((folder) => folder[depth] === first[depth])) depth += 1;
  return depth ? `${first.slice(0, depth).join("/")}/` : "";
}

/** *path* with a line-break chance after each slash, so a long path wraps between folders. */
function PathText({ path }: { readonly path: string }) {
  const parts = path.split("/");
  return (
    <span className="min-w-0 flex-1 break-words">
      {parts.map((part, index) => (
        <Fragment key={index}>{part}{index < parts.length - 1 ? <>/<wbr /></> : null}</Fragment>
      ))}
    </span>
  );
}
