"use client";

import {
  AssistantRuntimeProvider,
  ComposerPrimitive,
  MessageNotSentError,
  ThreadPrimitive,
  useAuiState,
  useExternalStoreRuntime,
} from "@assistant-ui/react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import Link from "next/link";
import {
  qaRequest,
  qaContextRequest,
  qaStream,
  type QaContext,
  type QaExperiment,
  type QaProposal,
  type QaSession,
  type QaTurn,
} from "@/data/task-qa-client";
import { useIdentity } from "@/lib/identity";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { promptWorkspaceKeys } from "@/data/prompt-workspaces-hooks";
import { API_BASE_URL } from "@/lib/api-base";
import { CreditRefusalText } from "@/components/credit-refusal-text";
import { PaidDownloadLink, useScopedDownloadError } from "@/components/paid-download-link";
import { Button } from "@/components/ui/button";
import { BenchmarkPicksCard } from "./benchmark-picks-card";
import { BUILDER } from "./builder";
import { EvidencePicker } from "./evidence-picker";
import { ComparisonVerdicts } from "@/components/measured-verdicts";
import { Refinement, refinementObjectiveError, type RefinementHandle } from "./refinement";
import { Experiment } from "./experiment";
import { READING_EVIDENCE, messages } from "./transcript";
import { RevisionSlot, TurnView, timeline, type RevisionAnchor } from "./timeline";
import { SelectorDivider, useSelectorLayout } from "./selector-divider";
import styles from "./conversation.module.css";
import type { QaPlugin, TaskOption } from "./types";
import type { QaAnalyzeHandoff } from "@/data/task-qa-analyze";

export type MessageMode = "question" | "refine";

/** Composer mode and selection rail state, kept by the workspace across conversations. */
export function useConversationLayout() {
  const [mode, setMode] = useState<MessageMode>("question");
  const [showSelectors, setShowSelectors] = useState<boolean | null>(null);
  const [selectorWidth, setSelectorWidth] = useState(304);
  return { mode, setMode, showSelectors, setShowSelectors, selectorWidth, setSelectorWidth };
}

export type ConversationLayout = ReturnType<typeof useConversationLayout>;

/** Keep compact evidence counts readable for single sources. */
function count(value: number, noun: string) {
  return `${value} ${noun}${value === 1 ? "" : "s"}`;
}

/** The saved evidence scope in one line: runs, tasks, reports, attempts and model rows. */
export function evidenceCounts(context: QaContext) {
  return [
    count(context.group_ids.length + context.job_ids.length, "run"),
    count(context.task_ids.length, "task"),
    count(context.analysis_ids.length, "report"),
    ...(context.trial_ids != null ? [count(context.trial_ids.length, "attempt")] : []),
    ...(context.analyze_snapshot ? [count(context.analyze_snapshot.rows.length, "model row")]
      : context.evidence_filter?.model_keys ? [count(context.evidence_filter.model_keys.length, "model row")] : []),
  ].join(" · ");
}

/** Keep proposal preparation separate from Send while using the same composer text. */
function PrepareProposal({ disabled, lastObjective, onPrepare }: {
  disabled: boolean;
  lastObjective: string;
  onPrepare: (objective: string) => void;
}) {
  const text = useAuiState((state) => state.composer.text);
  const objective = text.trim() || lastObjective;
  const error = refinementObjectiveError(objective);
  const errorId = useId();
  return <div className="flex min-w-0 flex-col items-end gap-2">
    {error ? <p id={errorId} role="alert" className="text-sm text-err">{error}</p> : null}
    <button type="button" className="button-secondary" disabled={disabled || !objective || Boolean(error)}
      aria-describedby={error ? errorId : undefined} onClick={() => onPrepare(objective)}>Prepare proposal</button>
  </div>;
}

/** The terminal window's title bar: three neutral window lights, the plugin's name, then the conversation's title. */
export function TerminalTitle({ title, detail }: { title: string; detail?: string }) {
  return (
    <div className={styles.titleBar}>
      <span aria-hidden="true" className={styles.lights}><span /><span /><span /></span>
      <span className="min-w-0 truncate"><strong>{title}</strong>{detail && detail !== title ? ` · ${detail}` : null}</span>
    </div>
  );
}

/** Conversation downloads: the export bundle and each retained trace. */
function ConversationExports({ sessionId, artifacts, evidence }: {
  sessionId: string;
  artifacts: QaSession["artifacts"];
  evidence: boolean;
}) {
  const menu = useRef<HTMLDetailsElement>(null);
  const [open, setOpen] = useState(false);
  const [downloadError, setDownloadError] = useScopedDownloadError(sessionId);
  const sessionUrl = `${API_BASE_URL}/task-qa/sessions/${encodeURIComponent(sessionId)}`;
  /** Close the menu on a press outside it. */
  useEffect(() => {
    if (!open) return;
    /** Close the menu unless the press landed inside it. */
    const pressed = (event: Event) => {
      if (!menu.current?.contains(event.target as Node)) menu.current?.removeAttribute("open");
    };
    document.addEventListener("pointerdown", pressed);
    return () => document.removeEventListener("pointerdown", pressed);
  }, [open]);
  return (
    <>
      <details ref={menu} className={styles.exports} onToggle={(event) => setOpen(event.currentTarget.open)}>
        <summary className="button-secondary">Export</summary>
        <div className={styles.exportMenu} onClick={() => menu.current?.removeAttribute("open")}>
          <a href={`${sessionUrl}/export`} download>{evidence ? "Export conversation and evidence" : "Export conversation"}</a>
          {artifacts?.map((artifact, index) => (
            <PaidDownloadLink
              key={artifact.path}
              href={`${sessionUrl}/artifacts/${index}`}
              fallbackFilename={`conversation-${sessionId}-artifact-${index}`}
              download
              onError={setDownloadError}
            >
              {artifact.format.toUpperCase()} trace {index + 1}
              {artifact.atif_status === "failed" && " (ATIF conversion failed)"}
              {artifact.atif_status === "unavailable" && " (ATIF unavailable)"}
            </PaidDownloadLink>
          ))}
        </div>
      </details>
      {downloadError ? <p role="alert" className="text-xs text-err"><CreditRefusalText text={downloadError} /></p> : null}
    </>
  );
}

/** Keep server history authoritative while applying ordered stream deltas locally. */
export function Conversation({
  sessionId,
  benchmarkId,
  taskIds,
  availableTasks,
  analyze,
  layout,
  headerSlot,
  plugin,
  objective,
}: {
  sessionId: string;
  benchmarkId?: string;
  taskIds: string[];
  availableTasks: TaskOption[];
  analyze?: QaAnalyzeHandoff;
  layout: ConversationLayout;
  plugin?: QaPlugin;
  /** The workspace header's place for this conversation's status and actions. */
  headerSlot?: HTMLElement | null;
  /** What to refine, placed in the composer once when the conversation opens. */
  objective?: string;
}) {
  const { identity } = useIdentity();
  const client = useQueryClient();
  const queryKey = ["task-qa", identity.userId, sessionId];
  const query = useQuery({
    queryKey,
    queryFn: async ({ signal }) => {
      const saved = await qaRequest<QaSession>(
        `/sessions/${sessionId}`,
        "GET",
        undefined,
        signal,
      );
      const current = client.getQueryData<QaSession>(queryKey);
      if (!current || current.cursor <= saved.cursor) return saved;
      return saved.context_revision >= current.context_revision
        ? { ...current, context: saved.context, context_revision: saved.context_revision, prompt_selection_error: saved.prompt_selection_error }
        : current;
    },
  });
  const row = query.data;
  useMarkContent(queryView(query) === "content");
  // The session says what its plugin shows; until it loads, the workspace's plugin does.
  const evidence = row?.evidence ?? !plugin;
  const title = row?.plugin_title ?? plugin?.title ?? "Task QA";
  const { mode, setMode, showSelectors, setShowSelectors } = layout;
  const [error, setError] = useState<string | null>(null);
  const [connected, setConnected] = useState(false);
  const [opened, setOpened] = useState(false);
  const [sending, setSending] = useState(false);
  const [submitted, setSubmitted] = useState<QaTurn | null>(null);
  const [savingContext, setSavingContext] = useState(false);
  const frame = useRef<HTMLDivElement>(null);
  const selectors = useRef<HTMLElement>(null);
  const selectorDivider = useRef<HTMLDivElement>(null);
  const editSelection = useRef<HTMLButtonElement>(null);
  const hideSelectors = useRef<HTMLButtonElement>(null);
  const focusSelectors = useRef(false);
  const selectorsId = useId();
  const { compact, width: selectorWidth, maximum: selectorMaximum, resize: resizeSelectors } =
    useSelectorLayout(frame, layout.selectorWidth, layout.setSelectorWidth);
  const selectorsOpen = evidence && (showSelectors ?? !compact);
  const [canRefine, setCanRefine] = useState(false);
  const [preparing, setPreparing] = useState(false);
  const refinement = useRef<RefinementHandle>(null);
  const composerInput = useRef<HTMLTextAreaElement>(null);
  const [reviewContainer, setReviewContainer] = useState<HTMLDivElement | null>(null);
  const [revisionAnchors, setRevisionAnchors] = useState<RevisionAnchor[]>([]);
  const [revisionSlots, setRevisionSlots] = useState<ReadonlyMap<string, HTMLElement>>(new Map());
  const contextSavePending = useRef(false);
  const pending = useRef<{ message: string; intent: MessageMode; id: string } | null>(null);
  const [activity, setActivity] = useState("");
  const [experiment, setExperiment] = useState<{
    proposalId: string;
    spec: QaExperiment;
  } | null>(null);
  const turns =
    submitted && !row?.turns.some((turn) =>
      turn.turn_id === submitted.turn_id ||
      (submitted.request_id && turn.request_id === submitted.request_id),
    )
      ? [...(row?.turns ?? []), submitted]
      : row?.turns ?? [];
  const active = turns.some((turn) =>
    ["queued", "running"].includes(turn.status),
  );
  const ready = Boolean(row);
  const openedChat = useRef(false);
  /** Queue a builder chat once on mount; this page does not ask again after a later idle. */
  useEffect(() => {
    if (openedChat.current || !row || row.plugin !== BUILDER.name) return;
    openedChat.current = true;
    const openedStatus = row.status;
    const openedError = row.error;
    void qaRequest<QaSession>(`/sessions/${sessionId}/open`, "POST").then((saved) => {
      // A newer read wins. This response is the state from when the chat opened.
      client.setQueryData<QaSession>(["task-qa", identity.userId, sessionId], (current) =>
        !current || current.status !== openedStatus || current.error !== openedError
          ? current
          : { ...current, status: saved.status, error: saved.error });
    }).catch((cause: unknown) => {
      setError(cause instanceof Error ? cause.message : String(cause));
    });
  }, [client, identity.userId, row, sessionId]);

  /** Record where revision *id*'s card renders, or forget it when its place unmounts. */
  const registerSlot = useCallback((id: string, element: HTMLElement | null) => {
    setRevisionSlots((slots) => {
      if (element ? slots.get(id) === element : !slots.has(id)) return slots;
      const next = new Map(slots);
      if (element) next.set(id, element);
      else next.delete(id);
      return next;
    });
  }, []);

  /** Keep focus on visible controls when selectors open or collapse. */
  useLayoutEffect(() => {
    if (selectorsOpen && focusSelectors.current) {
      hideSelectors.current?.focus();
      focusSelectors.current = false;
    } else if ((!selectorsOpen && selectors.current?.contains(document.activeElement)) ||
      ((!selectorsOpen || compact) && selectorDivider.current === document.activeElement)) {
      editSelection.current?.focus();
    }
  }, [selectorsOpen, compact]);

  /** Connect once after history loads; reconnect resumes rather than re-sending questions. */
  useEffect(() => {
    if (!ready) return;
    const snapshot = client.getQueryData<QaSession>([
      "task-qa",
      identity.userId,
      sessionId,
    ]);
    if (!snapshot) return;
    return qaStream(
      sessionId,
      snapshot.cursor,
      (event) => {
        if (event.kind === "unavailable") {
          setError(
            "This conversation or its selected evidence is no longer available.",
          );
          void client.invalidateQueries({
            queryKey: ["task-qa", identity.userId, sessionId],
          });
          return;
        }
        client.setQueryData<QaSession>(
          ["task-qa", identity.userId, sessionId],
          (current) => {
            if (!current || event.sequence <= current.cursor) return current;
            const turns = current.turns.map((turn) =>
              turn.turn_id !== event.turn_id
                ? turn
                : {
                    ...turn,
                    ...(event.kind === "text"
                      ? {
                          answer:
                            turn.answer + String(event.payload.text ?? ""),
                        }
                      : {}),
                    ...(event.kind === "started" ? { status: "running" } : {}),
                    ...(["completed", "failed", "interrupted"].includes(
                      event.kind,
                    )
                      ? {
                          status: event.kind,
                          error:
                            event.kind === "failed" &&
                            typeof event.payload.error === "string"
                              ? event.payload.error
                              : null,
                        }
                      : {}),
                  },
            );
            return {
              ...current,
              turns,
              cursor: event.sequence,
              ...(event.kind === "context" &&
              typeof event.payload.revision === "number" &&
              event.payload.revision > current.context_revision
                ? {
                    context: event.payload.context as QaContext,
                    context_revision: event.payload.revision,
                  }
                : {}),
            };
          },
        );
        if (event.kind === "started") setActivity("");
        if (event.kind === "activity" && evidence) setActivity(READING_EVIDENCE);
        if (event.kind === "refinement") void client.invalidateQueries({ queryKey: ["refinements", sessionId] });
        if (event.kind !== "text" && event.kind !== "activity")
          void client.invalidateQueries({
            queryKey: ["task-qa", identity.userId, sessionId],
          });
      },
      (open) => {
        setConnected(open);
        if (open) setOpened(true);
      },
    );
  }, [ready, sessionId, identity.userId, client, evidence]);

  /** Send a retry-safe question using the exact evidence revision displayed. */
  async function send(text: string) {
    if (!row || contextSavePending.current) {
      const message = "Wait for the evidence selection to finish saving.";
      setError(message);
      throw new MessageNotSentError(message);
    }
    setError(null);
    setSending(true);
    if (pending.current?.message !== text || pending.current?.intent !== mode)
      pending.current = { message: text, intent: mode, id: crypto.randomUUID() };
    setSubmitted({
      turn_id: pending.current.id,
      request_id: pending.current.id,
      message: text,
      answer: "Sending your message…",
      status: "queued",
      context_revision: row.context_revision,
      context: { ...row.context, intent: mode },
      usage: {},
      evidence: [],
      feedback: null,
    });
    try {
      const accepted = await qaRequest<QaTurn>(`/sessions/${sessionId}/messages`, "POST", {
        request_id: pending.current.id,
        message: text,
        context_revision: row.context_revision,
        ...(mode === "refine" ? { intent: "refine" } : {}),
      });
      setSubmitted(accepted);
      client.setQueryData<QaSession>(queryKey, (current) =>
        !current || current.turns.some((turn) => turn.turn_id === accepted.turn_id)
          ? current
          : { ...current, turns: [...current.turns, accepted] },
      );
      pending.current = null;
      void client.invalidateQueries({ queryKey: ["task-qa-history", identity.userId] });
    } catch (cause) {
      setSubmitted(null);
      setError(`${String(cause)}. Review the error and send again to retry.`);
      throw new MessageNotSentError(String(cause));
    } finally {
      setSending(false);
      void client.invalidateQueries({ queryKey });
    }
  }

  /** All controls show server refusals in the panel and then refresh durable state. */
  async function action(path: string, body?: unknown, method = "POST") {
    setError(null);
    try {
      await qaRequest(`/sessions/${sessionId}${path}`, method, body);
    } catch (cause) {
      setError(String(cause));
    } finally {
      await client.invalidateQueries({ queryKey });
    }
  }

  /** Serialize evidence saves and wait for the displayed revision before accepting a question. */
  async function saveContext(context: QaContext) {
    if (!row || contextSavePending.current) return;
    contextSavePending.current = true;
    setSavingContext(true);
    try {
      await action(
        "/context",
        { expected_revision: row.context_revision, context: qaContextRequest(context) },
        "PUT",
      );
    } finally {
      if (benchmarkId) {
        void client.invalidateQueries({ queryKey: promptWorkspaceKeys.listing(identity.userId, benchmarkId) });
        void client.invalidateQueries({ queryKey: ["refinement-targets", benchmarkId] });
      }
      contextSavePending.current = false;
      setSavingContext(false);
    }
  }

  /** Freeze the saved discussion only after an explicit proposal request. */
  async function prepareProposal(objective: string) {
    if (preparing || active || sending || savingContext || contextSavePending.current) return;
    setPreparing(true);
    setError(null);
    try {
      if (!await refinement.current?.prepare(objective)) {
        setError((current) => current || "Select editable skill files before preparing a proposal.");
      }
    } finally {
      setPreparing(false);
    }
  }

  /** A Task QA prompt proposal with its review action, shown under the turn that prepared it. */
  function proposalCard(proposal: QaProposal) {
    return (
      <section key={proposal.proposal_id} className="space-y-3 rounded border border-border-soft p-3 text-sm">
        <h3 className="font-semibold">Prompt proposal · {proposal.status}</h3>
        <p>{proposal.rationale}</p>
        {proposal.changes.map((change) => (
          <details key={change.path} open>
            <summary>{change.path}</summary>
            <pre className="overflow-auto whitespace-pre text-xs">{change.diff}</pre>
          </details>
        ))}
        {proposal.status === "proposed" ? (
          <button className="button-primary" disabled={active}
            onClick={() => void action(`/proposals/${proposal.proposal_id}/approve`)}>
            Approve these prompt edits
          </button>
        ) : row?.prompts_tab ? (
          <Link className="text-accent underline underline-offset-2" href={`/benchmarks/custom/${benchmarkId}?view=prompts`}>
            Test these edits from Prompts
          </Link>
        ) : !proposal.result.group_ids ? (
          <button className="button-primary" onClick={async () => {
            try {
              const spec = await qaRequest<QaExperiment>(
                `/sessions/${sessionId}/proposals/${proposal.proposal_id}/experiment`,
                "POST",
              );
              setExperiment({ proposalId: proposal.proposal_id, spec });
            } catch (cause) {
              setError(String(cause));
            }
          }}>
            Configure comparison
          </button>
        ) : null}
        {proposal.result.group_ids?.map((id, index) => (
          <Link key={id} className="block text-accent underline underline-offset-2"
            href={`/benchmarks/custom/${proposal.result.benchmark_id ?? benchmarkId}?view=runs&group=${id}`}>
            {index === 0 ? "Committed prompts" : "Edited prompts"} · {id.slice(0, 8)}
          </Link>
        ))}
        {proposal.result.group_ids?.length ? <ComparisonVerdicts groupIds={proposal.result.group_ids.slice(0, 1)} /> : null}
      </section>
    );
  }

  const runtime = useExternalStoreRuntime({
    messages: messages(turns, evidence),
    convertMessage: (message) => message,
    isRunning: active || sending,
    isLoading: query.isPending,
    isSendDisabled: savingContext || preparing || !row || Boolean(row.prompt_selection_error),
    onNew: async (message) => {
      const text = message.content
          .filter((part) => part.type === "text")
          .map((part) => part.text)
          .join("\n");
      await send(text);
    },
    onCancel: async () => {
      await action("/interrupt");
    },
  });
  // Review note (PR 1368): a guard per mount is enough. The composer lives in this
  // mount's runtime and `key` remounts it per conversation, so switching away already
  // dropped any typed text, and an untouched conversation shows its objective again.
  const objectivePlaced = useRef(false);
  const untouched = row !== undefined && turns.length === 0;
  useEffect(() => {
    if (!objective || !untouched || objectivePlaced.current) return;
    objectivePlaced.current = true;
    runtime.thread.composer.setText(objective);
  }, [objective, untouched, runtime]);
  if (query.error)
    return (
      <p role="alert" className="p-4 text-err">
        {query.error.message}
      </p>
    );
  const status = preparing ? "Preparing refinement…" : sending
    ? "Sending…"
    : active
      ? activity || `${title} is working…`
      : !row
        ? ""
        : connected
          ? `${row.model} · ready`
          : opened ? "Reconnecting…" : "Connecting…";
  const bar = (
    <div className={styles.conversationBar}>
      {evidence && !selectorsOpen ? <div role="region" aria-label="Attached evidence" className="flex min-w-0 items-center gap-2">
        <span className="truncate text-xs text-muted">{row ? evidenceCounts(row.context) : "Loading saved selection…"}</span>
        <button ref={editSelection} type="button" className="button-secondary shrink-0" aria-controls={selectorsId}
          aria-expanded={false} onClick={() => {
            focusSelectors.current = true;
            setShowSelectors(true);
          }}>Show selection</button>
      </div> : null}
      <ConversationExports sessionId={sessionId} artifacts={row?.artifacts ?? []} evidence={evidence} />
    </div>
  );
  return (
    <AssistantRuntimeProvider runtime={runtime}>
      {headerSlot ? createPortal(bar, headerSlot) : bar}
      <div ref={frame} data-docs-target={(row?.plugin ? row.plugin === "task-qa" : !plugin) ? "task-qa" : undefined} tabIndex={-1} data-task-qa-layout className={styles.workspaceFrame}>
      <ThreadPrimitive.Root className={styles.workspace} data-compact={compact}>
        {evidence ? <aside ref={selectors} id={selectorsId} hidden={!selectorsOpen} className={styles.selectors} style={{ flexBasis: selectorWidth }} aria-label="Task QA controls">
          <div className={styles.selectorsHeader}>
            {selectorsOpen ? <div role="region" aria-label="Attached evidence" className="min-w-0 flex-1">
              <h2>{row?.context.analyze_snapshot?.group_name ?? "Selection"}</h2>
              <p className="text-xs text-muted">{row ? evidenceCounts(row.context) : "Loading saved selection…"}</p>
              <p className="text-xs text-muted">{row ? `${row.context.editable_paths.length} files allow prompt proposals` : "Loading saved prompt selection…"}</p>
            </div> : null}
            <button ref={hideSelectors} type="button" className="button-secondary shrink-0" onClick={() => {
              setShowSelectors(false);
            }}>Hide selectors</button>
          </div>
        {row ? (
          <EvidencePicker
            key={row.context_revision}
            row={row}
            benchmarkId={benchmarkId}
            taskIds={taskIds}
            availableTasks={availableTasks}
            disabled={active || sending || savingContext}
            saving={savingContext}
            onSave={saveContext}
            analyze={analyze}
            initiallyOpen
          />
        ) : null}
        {row ? <Refinement ref={refinement} row={row} benchmarkId={benchmarkId} active={mode === "refine" ? true : undefined}
          reviewContainer={reviewContainer} revisionSlots={revisionSlots} onRevisionsChange={setRevisionAnchors}
          onPrepareError={setError}
          onAvailabilityChange={setCanRefine} onObjectiveChange={(objective) => {
            setMode("refine");
            setShowSelectors(true);
            runtime.thread.composer.setText(objective);
            composerInput.current?.focus();
          }} /> : null}
        </aside> : null}
        {evidence ? <SelectorDivider ref={selectorDivider} controlsId={selectorsId} hidden={!selectorsOpen || compact}
          width={selectorWidth} maximum={selectorMaximum} resize={resizeSelectors} /> : null}
        <div className={`${styles.terminal} ${styles.window} ${styles.conversation}`}>
          <TerminalTitle title={title} detail={row?.title} />
          {row?.prompt_selection_error ? <p role="alert" className="p-3 text-sm text-err">Could not load current prompt selection: {row.prompt_selection_error} <Button type="button" variant="default" size="sm" className="ml-2" onClick={() => void query.refetch()}>Retry prompt selection</Button></p> : null}
        <ThreadPrimitive.Viewport className={`${styles.transcript} min-h-0 flex-1 overflow-y-auto`}>
          <div className={`${styles.column} space-y-5 px-4 py-6`}>
          {query.isPending ? <p role="status" className="text-sm text-muted">Loading conversation…</p> : null}
          <ThreadPrimitive.Empty>
            <div className="space-y-3 text-sm text-muted">
              <p>{plugin?.intro ?? "Ask a question, or select evidence for a grounded review."}</p>
              {(plugin ? [] : [
                "Which failures are caused by the prompt, and which by the environment?",
                "Where are we spending tokens without improving quality?",
                "Read the weak trajectories and propose a focused prompt improvement.",
              ]).map((prompt) => (
                <ThreadPrimitive.Suggestion
                  key={prompt}
                  prompt={prompt}
                  method="replace"
                  autoSend={false}
                  className="block w-full rounded border border-border-soft p-3 text-left transition-colors hover:border-border hover:bg-elev focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
                >
                  {prompt}
                </ThreadPrimitive.Suggestion>
              ))}
            </div>
          </ThreadPrimitive.Empty>
          {timeline(turns, revisionAnchors, row?.proposals ?? []).map((item) =>
            item.kind === "turn" ? (
              <TurnView key={item.turn.turn_id} turn={item.turn} title={title} sources={evidence}
                onFeedback={(value) => void action(`/turns/${item.turn.turn_id}/feedback`, { value }, "PUT")} />
            ) : item.kind === "revision" ? (
              <RevisionSlot key={`revision:${item.id}`} id={item.id} onSlot={registerSlot} />
            ) : item.proposal.kind === "benchmark_picks"
              ? <BenchmarkPicksCard key={item.proposal.proposal_id} list={item.proposal} builtBenchmarkId={row?.built_benchmark_id} />
              : proposalCard(item.proposal))}
          {experiment ? (
            <Experiment
              key={experiment.proposalId}
              benchmarkId={benchmarkId}
              experiment={experiment}
              onLaunched={() => {
                setExperiment(null);
                void client.invalidateQueries({ queryKey });
              }}
            />
          ) : null}
          <div ref={setReviewContainer} />
          </div>
        </ThreadPrimitive.Viewport>
        <footer className="shrink-0 px-4 pb-3 pt-1">
          <div className={`${styles.column} space-y-2`}>
          {error || row?.error ? (
            <p role="alert" className="text-sm text-err">
              <CreditRefusalText text={error ?? row?.error ?? ""} />
            </p>
          ) : null}
          <ComposerPrimitive.Root className={styles.composer}>
            <ComposerPrimitive.Input
              ref={composerInput}
              aria-label={`Message ${title}`}
              placeholder={plugin?.placeholder ?? (mode === "refine" ? "Describe what the selected skills should improve…" : "Ask about the selected tasks and runs…")}
              rows={1}
              className={`${styles.composerInput} min-h-8 max-h-48 w-full resize-none overflow-y-auto bg-transparent caret-accent outline-none placeholder:text-faint`}
            />
            <div className="flex flex-wrap items-end gap-2 pt-1">
              {evidence ? <select aria-label="Message action" value={mode} disabled={active || sending || savingContext || preparing}
                className="min-w-0 rounded border border-border-soft bg-panel px-2 py-1 text-xs"
                onChange={(event) => {
                  if (event.target.value === "question" || event.target.value === "refine") {
                    setMode(event.target.value);
                    if (event.target.value === "refine") setShowSelectors(true);
                  }
                }}>
                <option value="question">Ask a question</option>
                <option value="refine">Refine skills</option>
              </select> : null}
              <div className="ml-auto flex items-end gap-2">
                {mode === "refine" ? <PrepareProposal disabled={!canRefine || active || sending || savingContext || preparing || Boolean(row?.prompt_selection_error)}
                  lastObjective={turns.filter((turn) => turn.context?.intent === "refine" && ["completed", "failed", "interrupted"].includes(turn.status)).at(-1)?.message ?? ""}
                  onPrepare={(objective) => void prepareProposal(objective)} /> : null}
                {active || sending ? (
                  <ComposerPrimitive.Cancel disabled={sending || preparing} className="button-secondary">Stop</ComposerPrimitive.Cancel>
                ) : (
                  <ComposerPrimitive.Send className="button-primary">Send</ComposerPrimitive.Send>
                )}
              </div>
            </div>
          </ComposerPrimitive.Root>
          <div className={styles.statusLine}>
            <span aria-live="polite" className="min-w-0 truncate">{status}</span>
            <span className="shrink-0"><kbd>enter</kbd> send  <kbd>shift+enter</kbd> newline</span>
          </div>
          </div>
        </footer>
        </div>
      </ThreadPrimitive.Root>
      </div>
    </AssistantRuntimeProvider>
  );
}
