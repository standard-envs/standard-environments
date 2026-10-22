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
import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import Link from "next/link";
import {
  qaRequest,
  qaContextRequest,
  qaStream,
  type QaContext,
  type QaExperiment,
  type QaSession,
  type QaTurn,
} from "@/data/task-qa-client";
import { useIdentity } from "@/lib/identity";
import { promptWorkspaceKeys } from "@/data/prompt-workspaces-hooks";
import { API_BASE_URL } from "@/lib/api-base";
import { EvidencePicker } from "./evidence-picker";
import { Refinement, refinementObjectiveError, type RefinementHandle } from "./refinement";
import { Experiment } from "./experiment";
import { AssistantMessage, UserMessage, messages } from "./transcript";
import { SelectorDivider, useSelectorLayout } from "./selector-divider";
import styles from "./conversation.module.css";
import type { TaskOption } from "./types";
import type { QaAnalyzeHandoff } from "@/data/task-qa-analyze";

type MessageMode = "question" | "refine";

/** Keep compact evidence counts readable for single sources. */
function count(value: number, noun: string) {
  return `${value} ${noun}${value === 1 ? "" : "s"}`;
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

/** Keep server history authoritative while applying ordered stream deltas locally. */
export function Conversation({
  sessionId,
  benchmarkId,
  taskIds,
  availableTasks,
  analyze,
}: {
  sessionId: string;
  benchmarkId?: string;
  taskIds: string[];
  availableTasks: TaskOption[];
  analyze?: QaAnalyzeHandoff;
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
  const [error, setError] = useState<string | null>(null);
  const [connected, setConnected] = useState(false);
  const [sending, setSending] = useState(false);
  const [submitted, setSubmitted] = useState<QaTurn | null>(null);
  const [savingContext, setSavingContext] = useState(false);
  const layout = useRef<HTMLDivElement>(null);
  const selectors = useRef<HTMLElement>(null);
  const selectorDivider = useRef<HTMLDivElement>(null);
  const editSelection = useRef<HTMLButtonElement>(null);
  const hideSelectors = useRef<HTMLButtonElement>(null);
  const focusSelectors = useRef(false);
  const selectorsId = useId();
  const { compact, width: selectorWidth, maximum: selectorMaximum, resize: resizeSelectors } = useSelectorLayout(layout);
  const [showSelectors, setShowSelectors] = useState<boolean | null>(null);
  const selectorsOpen = showSelectors ?? !compact;
  const [mode, setMode] = useState<MessageMode>("question");
  const [canRefine, setCanRefine] = useState(false);
  const [preparing, setPreparing] = useState(false);
  const refinement = useRef<RefinementHandle>(null);
  const composerInput = useRef<HTMLTextAreaElement>(null);
  const [reviewContainer, setReviewContainer] = useState<HTMLDivElement | null>(null);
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
        if (event.kind === "activity")
          setActivity(
            `${event.payload.type ?? "Evidence tool"} · ${event.payload.status ?? "working"}`,
          );
        if (event.kind !== "text" && event.kind !== "activity")
          void client.invalidateQueries({
            queryKey: ["task-qa", identity.userId, sessionId],
          });
      },
      setConnected,
    );
  }, [ready, sessionId, identity.userId, client]);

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

  const runtime = useExternalStoreRuntime({
    messages: messages(turns),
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
  if (query.error)
    return (
      <p role="alert" className="p-4 text-err">
        {query.error.message}
      </p>
    );
  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <div ref={layout} data-task-qa-layout className={styles.workspaceFrame}>
      <ThreadPrimitive.Root className={styles.workspace} data-compact={compact}>
        <aside ref={selectors} id={selectorsId} hidden={!selectorsOpen} className={styles.selectors} style={{ flexBasis: selectorWidth }} aria-label="Task QA controls">
          <div className={styles.selectorsHeader}>
            <h2>Selection</h2>
            <button ref={hideSelectors} type="button" className="button-secondary" onClick={() => {
              setShowSelectors(false);
              editSelection.current?.focus();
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
          reviewContainer={reviewContainer} onPrepareError={setError}
          onAvailabilityChange={setCanRefine} onObjectiveChange={(objective) => {
            setMode("refine");
            setShowSelectors(true);
            runtime.thread.composer.setText(objective);
            composerInput.current?.focus();
          }} /> : null}
        </aside>
        <SelectorDivider ref={selectorDivider} controlsId={selectorsId} hidden={!selectorsOpen || compact}
          width={selectorWidth} maximum={selectorMaximum} resize={resizeSelectors} />
        <div className={styles.conversation}>
          {row?.prompt_selection_error ? <p role="alert" className="p-3 text-sm text-err">Could not load current prompt selection: {row.prompt_selection_error} <button onClick={() => void query.refetch()}>Retry prompt selection</button></p> : null}
          <div className={styles.evidenceSummary} role="region" aria-label="Attached evidence">
            <div className="min-w-0 flex-1">
              <p className="font-semibold">{row?.context.analyze_snapshot?.group_name ?? "Attached evidence"}</p>
              <p className="text-xs text-muted">
                {row ? `${count(row.context.group_ids.length + row.context.job_ids.length, "run")} · ${count(row.context.task_ids.length, "task")} · ${count(row.context.analysis_ids.length, "report")}` : "Loading saved selection…"}
                {row?.context.trial_ids != null ? ` · ${count(row.context.trial_ids.length, "attempt")}` : ""}
                {row?.context.analyze_snapshot ? ` · ${count(row.context.analyze_snapshot.rows.length, "model row")}` : row?.context.evidence_filter?.model_keys ? ` · ${count(row.context.evidence_filter.model_keys.length, "model row")}` : ""}
              </p>
              <p className="text-xs text-muted">{row ? `Saved sources for future messages · ${row.context.editable_paths.length} files allow prompt proposals` : "Loading saved prompt selection…"}</p>
            </div>
            <button ref={editSelection} type="button" className="button-secondary" aria-controls={selectorsId}
              aria-expanded={selectorsOpen} onClick={() => {
                if (selectorsOpen) hideSelectors.current?.focus();
                else {
                  focusSelectors.current = true;
                  setShowSelectors(true);
                }
              }}>
              Edit selection
            </button>
          </div>
        <ThreadPrimitive.Viewport
          className={`paper ${styles.chatPaper} ${styles.transcript} min-h-0 flex-1 space-y-5 overflow-y-auto p-4`}
        >
          <ThreadPrimitive.Empty>
            <div className="space-y-3 p-3 text-sm text-muted">
              <p>Ask a question, or select evidence for a grounded review.</p>
              {[
                "Which failures are caused by the prompt, and which by the environment?",
                "Where are we spending tokens without improving quality?",
                "Read the weak trajectories and propose a focused prompt improvement.",
              ].map((prompt) => (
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
          <ThreadPrimitive.Messages
            components={{ UserMessage, AssistantMessage }}
          />
          {row?.turns
            .filter((turn) => !["queued", "running"].includes(turn.status))
            .map((turn) => (
              <details
                key={turn.turn_id}
                className="border-t border-border-soft pt-2 text-xs"
              >
                <summary>
                  Evidence and feedback · {turn.message.slice(0, 50)}
                </summary>
                <div className="space-y-2 py-2">
                  <p>
                    Evidence revision {turn.context_revision} · {turn.status}
                  </p>
                  {turn.evidence.map((source, index) => (
                    <div key={index}>
                      {typeof source.url === "string" ? (
                        <Link
                          className="text-accent underline underline-offset-2"
                          href={source.url}
                        >
                          {String(source.path ?? source.group_id ?? "Source")}
                        </Link>
                      ) : (
                        String(source.path ?? "Source")
                      )}{" "}
                      {typeof source.digest === "string" ? (
                        <code title={source.digest}>
                          {source.digest.slice(0, 20)}…
                        </code>
                      ) : null}
                      {source.step_ids ? (
                        <span> · steps {String(source.step_ids)}</span>
                      ) : null}
                    </div>
                  ))}
                  <pre className="overflow-auto">
                    {JSON.stringify(turn.usage, null, 2)}
                  </pre>
                  <button
                    className="button-secondary"
                    aria-pressed={turn.feedback === "positive"}
                    onClick={() =>
                      void action(
                        `/turns/${turn.turn_id}/feedback`,
                        { value: "positive" },
                        "PUT",
                      )
                    }
                  >
                    Useful
                  </button>{" "}
                  <button
                    className="button-secondary"
                    aria-pressed={turn.feedback === "negative"}
                    onClick={() =>
                      void action(
                        `/turns/${turn.turn_id}/feedback`,
                        { value: "negative" },
                        "PUT",
                      )
                    }
                  >
                    Needs work
                  </button>
                </div>
              </details>
            ))}
          {row?.proposals.map((proposal) => (
            <section
              key={proposal.proposal_id}
              className="space-y-3 rounded border border-border-soft p-3 text-sm"
            >
              <h3 className="font-semibold">
                Prompt proposal · {proposal.status}
              </h3>
              <p>{proposal.rationale}</p>
              {proposal.changes.map((change) => (
                <details key={change.path} open>
                  <summary>{change.path}</summary>
                  <pre className="overflow-auto whitespace-pre text-xs">
                    {change.diff}
                  </pre>
                </details>
              ))}
              {proposal.status === "proposed" ? (
                <button
                  className="button-primary"
                  disabled={active}
                  onClick={() =>
                    void action(`/proposals/${proposal.proposal_id}/approve`)
                  }
                >
                  Approve these prompt edits
                </button>
              ) : row?.prompts_tab ? (
                <Link
                  className="text-accent underline underline-offset-2"
                  href={`/benchmarks/custom/${benchmarkId}?view=prompts`}
                >
                  Test these edits from Prompts
                </Link>
              ) : !proposal.result.group_ids ? (
                <button
                  className="button-primary"
                  onClick={async () => {
                    try {
                      const spec = await qaRequest<QaExperiment>(
                        `/sessions/${sessionId}/proposals/${proposal.proposal_id}/experiment`,
                        "POST",
                      );
                      setExperiment({ proposalId: proposal.proposal_id, spec });
                    } catch (cause) {
                      setError(String(cause));
                    }
                  }}
                >
                  Configure comparison
                </button>
              ) : null}
              {proposal.result.group_ids?.map((id, index) => (
                <Link
                  key={id}
                  className="block text-accent underline underline-offset-2"
                  href={`/benchmarks/custom/${proposal.result.benchmark_id ?? benchmarkId}?view=runs&group=${id}`}
                >
                  {index === 0 ? "Committed prompts" : "Edited prompts"} ·{" "}
                  {id.slice(0, 8)}
                </Link>
              ))}
            </section>
          ))}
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
        </ThreadPrimitive.Viewport>
        <footer
          className={`${styles.composerFooter} shrink-0 space-y-2 p-3`}
        >
          {error || row?.error ? (
            <p role="alert" className="text-sm text-err">
              {error ?? row?.error}
            </p>
          ) : null}
          <ComposerPrimitive.Root className={`${styles.composer} rounded-lg border border-border p-2 focus-within:border-accent focus-within:ring-2 focus-within:ring-focus focus-within:ring-offset-1`}>
            <div className="flex flex-wrap items-center gap-2 pb-2">
            <label className="flex shrink-0 items-center gap-2 text-xs">
              Action
              <select aria-label="Message action" value={mode} disabled={active || sending || savingContext || preparing}
                className="min-w-0 rounded border border-border-soft bg-panel px-2 py-1 text-sm"
                onChange={(event) => {
                  if (event.target.value === "question" || event.target.value === "refine") {
                    setMode(event.target.value);
                    if (event.target.value === "refine") setShowSelectors(true);
                  }
                }}>
                <option value="question">Ask a question</option>
                <option value="refine">Refine skills</option>
              </select>
            </label>
            <div aria-live="polite" className="min-w-0 flex-1 truncate text-right text-xs text-muted">
              {preparing ? "Preparing refinement…" : sending
                ? "Sending…"
                : active
                  ? activity || "Task QA is working…"
                  : connected
                    ? `${row?.model ?? "Task QA"} · ready`
                    : "Reconnecting to saved conversation…"}
            </div>
            </div>
            {mode === "refine" ? <p className="pb-2 text-xs text-muted">Discuss changes with Task QA, then prepare a proposal from this draft or your latest refinement message and the saved discussion.</p> : null}
            <ComposerPrimitive.Input
              ref={composerInput}
              aria-label="Message Task QA"
              placeholder={mode === "refine" ? "Describe what the selected skills should improve…" : "Ask about the selected tasks and runs…"}
              className={`paper ${styles.chatPaper} min-h-12 max-h-40 w-full resize-none overflow-y-auto rounded p-2 text-sm caret-accent outline-none placeholder:text-faint`}
            />
            <div className="flex justify-end gap-2">
              {mode === "refine" ? <PrepareProposal disabled={!canRefine || active || sending || savingContext || preparing || Boolean(row?.prompt_selection_error)}
                lastObjective={turns.filter((turn) => turn.context?.intent === "refine" && ["completed", "failed", "interrupted"].includes(turn.status)).at(-1)?.message ?? ""}
                onPrepare={(objective) => void prepareProposal(objective)} /> : null}
              <ComposerPrimitive.Cancel disabled={sending || preparing} className="button-secondary">
                Stop
              </ComposerPrimitive.Cancel>
              <ComposerPrimitive.Send className="button-primary">
                Send
              </ComposerPrimitive.Send>
            </div>
          </ComposerPrimitive.Root>
          <a
            className="text-xs text-accent underline underline-offset-2"
            href={`${API_BASE_URL}/task-qa/sessions/${sessionId}/export`}
            download
          >
            Export conversation and evidence
          </a>
          {row?.artifacts?.map((artifact, index) => (
            <a
              key={artifact.path}
              className="ml-2 text-xs text-accent underline underline-offset-2"
              download
              href={`${API_BASE_URL}/task-qa/sessions/${sessionId}/artifacts/${index}`}
            >
              {artifact.format.toUpperCase()} trace {index + 1}
              {artifact.atif_status === "failed" && " (ATIF conversion failed)"}
              {artifact.atif_status === "unavailable" && " (ATIF unavailable)"}
            </a>
          ))}
        </footer>
        </div>
      </ThreadPrimitive.Root>
      </div>
    </AssistantRuntimeProvider>
  );
}

