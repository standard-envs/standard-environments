"use client";

import {
  AssistantRuntimeProvider,
  ComposerPrimitive,
  MessagePrimitive,
  ThreadPrimitive,
  useExternalStoreRuntime,
  type ThreadMessageLike,
} from "@assistant-ui/react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import Link from "next/link";
import {
  BenchmarkRunLauncher,
  type PromptArms,
} from "@/app/(app)/runs/benchmark-run-launcher";
import { fetchCorpusTask } from "@/data/dataset-client";
import { SelectionRun } from "@/app/(app)/tasks/selection-run";
import { fetchAnalyses } from "@/data/analyses-client";
import {
  customBenchmarkSource,
  fetchRunGroups,
  type RunGroup,
} from "@/data/run-groups-client";
import {
  qaRequest,
  qaStream,
  type QaContext,
  type QaExperiment,
  type QaSession,
  type QaTurn,
} from "@/data/task-qa-client";
import { useIdentity } from "@/lib/identity";
import { API_BASE_URL } from "@/lib/api-base";

type TaskOption = { id: string; title: string };

const emptyContext: QaContext = {
  task_ids: [],
  group_ids: [],
  job_ids: [],
  analysis_ids: [],
  editable_paths: [],
};

/** A private entry point, remounted when its identity or workspace changes. */
export function TaskQa(props: {
  benchmarkId?: string;
  taskIds?: string[];
  availableTasks?: TaskOption[];
}) {
  const { identity, capabilities } = useIdentity();
  return capabilities.isAdmin ? (
    <TaskQaWorkspace
      key={`${identity.userId}:${props.benchmarkId ?? "my-tasks"}`}
      {...props}
    />
  ) : null;
}

/** Tabs share the selected conversation without owning its lifetime. */
function TaskQaWorkspace({
  benchmarkId,
  taskIds = [],
  availableTasks = [],
}: {
  benchmarkId?: string;
  taskIds?: string[];
  availableTasks?: TaskOption[];
}) {
  const { capabilities, identity } = useIdentity();
  const [open, setOpen] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [width, setWidth] = useState(520);
  const [sessionId, setSessionId] = useState<string | null>(() => {
    if (typeof window === "undefined") return null;
    try {
      return localStorage.getItem(
        `ge.task-qa:${identity.userId}:${benchmarkId ?? "my-tasks"}`,
      );
    } catch {
      return null;
    }
  });
  const [error, setError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const client = useQueryClient();
  const scope = benchmarkId ?? "my-tasks";
  const historyKey = ["task-qa-history", identity.userId, scope];
  const history = useQuery({
    queryKey: historyKey,
    enabled: open && capabilities.isAdmin,
    queryFn: ({ signal }) =>
      qaRequest<{ items: QaSession[] }>(
        `/sessions${benchmarkId ? `?benchmark_id=${benchmarkId}` : ""}`,
        "GET",
        undefined,
        signal,
      ),
  });

  /** Remember a conversation ID, without storing its private content in local storage. */
  function select(id: string | null) {
    setSessionId(id);
    const key = `ge.task-qa:${identity.userId}:${scope}`;
    if (id) localStorage.setItem(key, id);
    else localStorage.removeItem(key);
  }

  /** Compute starts on the first message, after the user selects evidence. */
  async function create() {
    setCreating(true);
    setError(null);
    try {
      const row = await qaRequest<QaSession>("/sessions", "POST", {
        benchmark_id: benchmarkId ?? null,
        context: { ...emptyContext, task_ids: taskIds },
      });
      select(row.session_id);
      await client.invalidateQueries({ queryKey: historyKey });
    } catch (cause) {
      setError(String(cause));
    } finally {
      setCreating(false);
    }
  }

  if (!capabilities.isAdmin) return null;
  return (
    <>
      <button
        type="button"
        className="button-primary fixed bottom-5 right-5 z-30 shadow-lg"
        onClick={() => setOpen(true)}
      >
        Task QA
      </button>
      {open ? (
        <aside
          aria-label="Task QA"
          className="fixed bottom-0 right-0 top-14 z-40 flex max-w-full flex-col border-l border-border-soft bg-panel shadow-2xl"
          style={{
            width: expanded ? "min(1100px, 100vw)" : `min(${width}px, 100vw)`,
          }}
        >
          <header className="flex flex-wrap items-center gap-2 border-b border-border-soft p-3">
            <strong className="mr-auto text-sm">
              Task QA <span className="font-normal text-muted">· private</span>
            </strong>
            <button
              className="button-secondary"
              onClick={() => setExpanded(!expanded)}
            >
              {expanded ? "Collapse" : "Expand"}
            </button>
            <button
              className="button-secondary"
              aria-label="Close Task QA"
              onClick={() => setOpen(false)}
            >
              Close
            </button>
            <label className="flex w-full items-center gap-2 text-xs">
              Panel width
              <input
                aria-label="Panel width"
                type="range"
                min={360}
                max={1000}
                step={20}
                value={width}
                onChange={(event) => setWidth(Number(event.target.value))}
                disabled={expanded}
              />
            </label>
            <select
              aria-label="Conversation history"
              className="min-w-0 flex-1 rounded border border-border-soft bg-panel p-2 text-sm"
              value={sessionId ?? ""}
              onChange={(event) => select(event.target.value || null)}
            >
              <option value="">Choose a conversation</option>
              {history.data?.items.map((row) => (
                <option value={row.session_id} key={row.session_id}>
                  {row.title} · {row.session_id.slice(0, 8)}
                </option>
              ))}
            </select>
            <button
              className="button-secondary"
              onClick={() => void create()}
              disabled={creating}
            >
              New
            </button>
          </header>
          {error || history.error ? (
            <p role="alert" className="p-3 text-sm text-err">
              {error ?? history.error?.message}
            </p>
          ) : null}
          {sessionId ? (
            <Conversation
              key={`${identity.userId}:${sessionId}`}
              sessionId={sessionId}
              benchmarkId={benchmarkId}
              taskIds={taskIds}
              availableTasks={availableTasks}
            />
          ) : (
            <div className="space-y-4 p-6 text-sm">
              <h2 className="font-semibold">
                Understand a task. Test a better prompt.
              </h2>
              <p>
                Select completed runs and reports, then ask about quality, cost,
                weak prompts or failure patterns. Answers link to the evidence
                they use.
              </p>
              <p>
                Prompt edits appear as proposals for your review. Configure Task
                QA’s Codex model and credential in Settings → Plugins.
              </p>
              <button
                className="button-primary"
                disabled={creating}
                onClick={() => void create()}
              >
                Start conversation
              </button>
            </div>
          )}
        </aside>
      ) : null}
    </>
  );
}

/** Render model text as Markdown, including evidence links, without raw HTML. */
function MarkdownText({ text }: { text: string }) {
  return (
    <div className="prose prose-sm max-w-none break-words text-text">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{ img: () => <span>[image]</span> }}
      >
        {text}
      </ReactMarkdown>
    </div>
  );
}

/** User questions retain their own distinct surface in the transcript. */
function UserMessage() {
  return (
    <MessagePrimitive.Root className="ml-8 rounded-lg bg-surface p-3">
      <div className="mb-1 text-xs text-muted">You</div>
      <MessagePrimitive.Content components={{ Text: MarkdownText }} />
    </MessagePrimitive.Root>
  );
}

/** Assistant messages share GE typography and keep citations interactive. */
function AssistantMessage() {
  return (
    <MessagePrimitive.Root className="mr-3 p-3">
      <div className="mb-1 text-xs text-muted">Task QA</div>
      <MessagePrimitive.Content components={{ Text: MarkdownText }} />
    </MessagePrimitive.Root>
  );
}

/** Translate durable turns into the external store runtime's presentation messages. */
function messages(turns: QaTurn[]): ThreadMessageLike[] {
  return turns.flatMap((turn): ThreadMessageLike[] => [
    {
      id: `${turn.turn_id}:user`,
      role: "user",
      content: [{ type: "text", text: turn.message }],
    },
    {
      id: turn.turn_id,
      role: "assistant",
      content: [
        {
          type: "text",
          text:
            turn.answer ||
            (turn.status === "queued"
              ? "Waiting for the conversation runtime…"
              : turn.status === "running"
                ? "Reading selected evidence…"
                : `Turn ${turn.status}.`),
        },
      ],
      status:
        turn.status === "running" || turn.status === "queued"
          ? { type: "running" }
          : turn.status === "completed"
            ? { type: "complete", reason: "stop" }
            : {
                type: "incomplete",
                reason: turn.status === "interrupted" ? "cancelled" : "error",
              },
    },
  ]);
}

/** Keep server history authoritative while applying ordered stream deltas locally. */
function Conversation({
  sessionId,
  benchmarkId,
  taskIds,
  availableTasks,
}: {
  sessionId: string;
  benchmarkId?: string;
  taskIds: string[];
  availableTasks: TaskOption[];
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
      return current && current.cursor > saved.cursor ? current : saved;
    },
  });
  const row = query.data;
  const [error, setError] = useState<string | null>(null);
  const [connected, setConnected] = useState(false);
  const [sending, setSending] = useState(false);
  const pending = useRef<{ message: string; id: string } | null>(null);
  const [activity, setActivity] = useState("");
  const [experiment, setExperiment] = useState<{
    proposalId: string;
    spec: QaExperiment;
  } | null>(null);
  const active =
    row?.turns.some((turn) => ["queued", "running"].includes(turn.status)) ??
    false;
  const ready = Boolean(row);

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
                      ? { status: event.kind }
                      : {}),
                  },
            );
            return { ...current, turns, cursor: event.sequence };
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
    if (!row) return;
    setError(null);
    setSending(true);
    if (pending.current?.message !== text)
      pending.current = { message: text, id: crypto.randomUUID() };
    try {
      await qaRequest(`/sessions/${sessionId}/messages`, "POST", {
        request_id: pending.current.id,
        message: text,
        context_revision: row.context_revision,
      });
      pending.current = null;
      await client.invalidateQueries({ queryKey });
    } catch (cause) {
      setError(String(cause));
      throw cause;
    } finally {
      setSending(false);
    }
  }

  /** All controls show server refusals in the panel and then refresh durable state. */
  async function action(path: string, body?: unknown, method = "POST") {
    setError(null);
    try {
      await qaRequest(`/sessions/${sessionId}${path}`, method, body);
      await client.invalidateQueries({ queryKey });
    } catch (cause) {
      setError(String(cause));
    }
  }

  const runtime = useExternalStoreRuntime({
    messages: messages(row?.turns ?? []),
    convertMessage: (message) => message,
    isRunning: active || sending,
    isLoading: query.isPending,
    isSendDisabled:
      !row || (!row.context.task_ids.length && !row.context.group_ids.length),
    onNew: async (message) => {
      await send(
        message.content
          .filter((part) => part.type === "text")
          .map((part) => part.text)
          .join("\n"),
      );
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
      <ThreadPrimitive.Root className="flex min-h-0 flex-1 flex-col">
        {row ? (
          <EvidencePicker
            key={row.context_revision}
            row={row}
            benchmarkId={benchmarkId}
            taskIds={taskIds}
            availableTasks={availableTasks}
            disabled={active || sending}
            onSave={async (context) => {
              await action(
                "/context",
                { expected_revision: row.context_revision, context },
                "PUT",
              );
            }}
          />
        ) : null}
        <ThreadPrimitive.Viewport className="min-h-0 flex-1 space-y-4 overflow-y-auto p-3">
          <ThreadPrimitive.Empty>
            <div className="space-y-3 p-3 text-sm text-muted">
              <p>Select evidence above to begin.</p>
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
                  className="block w-full rounded border border-border-soft p-3 text-left"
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
                        <Link className="underline" href={source.url}>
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
                  className="block underline"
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
        </ThreadPrimitive.Viewport>
        <footer className="space-y-2 border-t border-border-soft p-3">
          <div aria-live="polite" className="text-xs text-muted">
            {active
              ? activity || "Task QA is working…"
              : connected
                ? `${row?.model ?? "Task QA"} · ready`
                : "Reconnecting to saved conversation…"}
          </div>
          {error || row?.error ? (
            <p role="alert" className="text-sm text-err">
              {error ?? row?.error}
            </p>
          ) : null}
          <ComposerPrimitive.Root className="rounded border border-border-soft p-2">
            <ComposerPrimitive.Input
              aria-label="Message Task QA"
              placeholder="Ask about the selected tasks and runs…"
              className="min-h-20 w-full resize-none bg-transparent text-sm outline-none"
            />
            <div className="flex justify-end gap-2">
              <ComposerPrimitive.Cancel className="button-secondary">
                Stop
              </ComposerPrimitive.Cancel>
              <ComposerPrimitive.Send className="button-primary">
                Send
              </ComposerPrimitive.Send>
            </div>
          </ComposerPrimitive.Root>
          <a
            className="text-xs underline"
            href={`${API_BASE_URL}/task-qa/sessions/${sessionId}/export`}
            download
          >
            Export conversation and evidence
          </a>
          {row?.artifacts?.map((artifact, index) => (
            <a
              key={artifact.path}
              className="ml-2 text-xs underline"
              download
              href={`${API_BASE_URL}/task-qa/sessions/${sessionId}/artifacts/${index}`}
            >
              {artifact.format.toUpperCase()} trace {index + 1}
            </a>
          ))}
        </footer>
      </ThreadPrimitive.Root>
    </AssistantRuntimeProvider>
  );
}

/** Explicit evidence and edit selection, independent of Analyze's URL selection. */
function EvidencePicker({
  row,
  benchmarkId,
  taskIds,
  availableTasks,
  disabled,
  onSave,
}: {
  row: QaSession;
  benchmarkId?: string;
  taskIds: string[];
  availableTasks: TaskOption[];
  disabled: boolean;
  onSave: (context: QaContext) => Promise<void>;
}) {
  const { identity } = useIdentity();
  const [draft, setDraft] = useState<QaContext>(row.context);
  const [filter, setFilter] = useState("");
  const [offset, setOffset] = useState(0);
  const groups = useQuery({
    queryKey: ["task-qa-runs", identity.userId, benchmarkId, offset],
    enabled: Boolean(benchmarkId),
    queryFn: ({ signal }) =>
      fetchRunGroups(
        customBenchmarkSource(benchmarkId!),
        { offset, limit: 50 },
        signal,
      ),
  });
  const taskRuns = useQuery({
    queryKey: [
      "task-qa-task-runs",
      identity.userId,
      row.session_id,
      row.context_revision,
      offset,
    ],
    enabled: !benchmarkId,
    queryFn: ({ signal }) =>
      qaRequest<{
        items: {
          job_id: string;
          task_id: string;
          status: string;
          created_at: string;
        }[];
        next_offset: number | null;
      }>(
        `/sessions/${row.session_id}/task-runs?offset=${offset}`,
        "GET",
        undefined,
        signal,
      ),
  });
  const prompts = useQuery({
    queryKey: [
      "task-qa-prompts",
      identity.userId,
      row.session_id,
      row.context_revision,
    ],
    queryFn: ({ signal }) =>
      qaRequest<{ path: string }[]>(
        `/sessions/${row.session_id}/prompts`,
        "GET",
        undefined,
        signal,
      ),
  });
  const analyses = useQuery({
    queryKey: ["task-qa-reports", identity.userId, draft.group_ids],
    queryFn: async ({ signal }) =>
      (
        await Promise.all(
          draft.group_ids.map((groupId) =>
            fetchAnalyses({ kind: "run_group", groupId }, signal),
          ),
        )
      )
        .flat()
        .filter((analysis) => analysis.status === "ready"),
  });

  /** Stage checkbox changes locally; only Apply changes expands the model's scope. */
  function toggle(field: keyof QaContext, value: string) {
    setDraft((current) => ({
      ...current,
      [field]: current[field].includes(value)
        ? current[field].filter((id) => id !== value)
        : [...current[field], value],
    }));
  }
  return (
    <details className="border-b border-border-soft p-3 text-sm">
      <summary>
        Evidence · {row.context.group_ids.length + row.context.job_ids.length}{" "}
        runs · {row.context.task_ids.length} tasks ·{" "}
        {row.context.editable_paths.length} editable prompts
      </summary>
      <fieldset
        disabled={disabled}
        className="max-h-80 space-y-3 overflow-auto py-3"
      >
        <p className="text-xs text-muted">
          Selections apply to future messages. Reports and trajectories are
          readable; only selected prompt text can be proposed for editing.
        </p>
        <p className="text-xs text-muted">
          Select tasks from the Tasks page, including tasks that cannot run yet.
        </p>
        {availableTasks.map((task) => (
          <label key={task.id} className="flex gap-2 text-xs">
            <input
              type="checkbox"
              checked={draft.task_ids.includes(task.id)}
              onChange={() => toggle("task_ids", task.id)}
            />
            {task.title}
          </label>
        ))}
        {benchmarkId ? (
          <>
            <input
              aria-label="Filter runs"
              placeholder="Filter this page of runs"
              className="w-full rounded border border-border-soft bg-transparent p-2"
              value={filter}
              onChange={(event) => setFilter(event.target.value)}
            />
            {groups.data?.items
              .filter((group) =>
                label(group).toLowerCase().includes(filter.toLowerCase()),
              )
              .map((group) => (
                <label key={group.groupId} className="flex gap-2 text-xs">
                  <input
                    type="checkbox"
                    checked={draft.group_ids.includes(group.groupId)}
                    disabled={
                      group.progress.terminalCount < group.children.length
                    }
                    onChange={() => toggle("group_ids", group.groupId)}
                  />
                  <span>
                    {label(group)} · {group.progress.terminalCount}/
                    {group.children.length} completed
                  </span>
                </label>
              ))}
            <div className="flex gap-2">
              <button
                className="button-secondary"
                disabled={offset === 0}
                onClick={() => setOffset(Math.max(0, offset - 50))}
              >
                Previous runs
              </button>
              <button
                className="button-secondary"
                disabled={offset + 50 >= (groups.data?.total ?? 0)}
                onClick={() => setOffset(offset + 50)}
              >
                More runs
              </button>
            </div>
          </>
        ) : (
          <>
            <p>{taskIds.length} tasks currently selected in My Tasks.</p>
            <button
              className="button-secondary"
              onClick={() =>
                setDraft((current) => ({ ...current, task_ids: taskIds }))
              }
            >
              Use selected tasks
            </button>
            {taskRuns.data?.items.map((run) => (
              <label key={run.job_id} className="flex gap-2 text-xs">
                <input
                  type="checkbox"
                  checked={draft.job_ids.includes(run.job_id)}
                  onChange={() => toggle("job_ids", run.job_id)}
                />
                {run.created_at} · {run.status} · {run.job_id.slice(0, 8)}
              </label>
            ))}
            <button
              className="button-secondary"
              disabled={!taskRuns.data?.next_offset}
              onClick={() => setOffset(taskRuns.data?.next_offset ?? 0)}
            >
              More task runs
            </button>
          </>
        )}
        {analyses.data?.map((analysis) => (
          <label key={analysis.analysisId} className="flex gap-2 text-xs">
            <input
              type="checkbox"
              checked={draft.analysis_ids.includes(analysis.analysisId)}
              onChange={() => toggle("analysis_ids", analysis.analysisId)}
            />
            Report: {analysis.producer} · {analysis.createdAt}
          </label>
        ))}
        <details>
          <summary>
            Allow prompt proposals ({draft.editable_paths.length} selected)
          </summary>
          {prompts.data?.map((prompt) => (
            <label key={prompt.path} className="flex gap-2 py-1 text-xs">
              <input
                type="checkbox"
                checked={draft.editable_paths.includes(prompt.path)}
                onChange={() => toggle("editable_paths", prompt.path)}
              />
              <span className="break-all">{prompt.path}</span>
            </label>
          ))}
          {prompts.error ? <p role="alert">{prompts.error.message}</p> : null}
        </details>
        {groups.error || analyses.error ? (
          <p role="alert">{groups.error?.message ?? analyses.error?.message}</p>
        ) : null}
        <button
          className="button-primary"
          disabled={analyses.isFetching || Boolean(analyses.error)}
          onClick={() =>
            void onSave({
              task_ids: draft.task_ids,
              job_ids: draft.job_ids,
              group_ids: draft.group_ids,
              editable_paths: draft.editable_paths,
              analysis_ids: draft.analysis_ids.filter((id) =>
                analyses.data?.some((analysis) => analysis.analysisId === id),
              ),
            })
          }
        >
          Apply selection
        </button>
      </fieldset>
    </details>
  );
}

/** The run's recorded model and harness distinguish otherwise identical run names. */
function label(group: RunGroup) {
  return `${new Date(group.createdAt).toLocaleString()} · ${group.targets.map((target) => `${target.modelName ?? target.harness} ${target.reasoningEffort ?? ""}`).join(", ")} · ${group.groupId.slice(0, 8)}`;
}

/** The established launcher displays spend, lane, models and judge before submission. */
function Experiment({
  benchmarkId,
  experiment,
  onLaunched,
}: {
  benchmarkId?: string;
  experiment: { proposalId: string; spec: QaExperiment };
  onLaunched: () => void;
}) {
  const { identity } = useIdentity();
  const [selected, setSelected] = useState<string[]>(
    experiment.spec.affected_task_ids.slice(0, 1),
  );
  const spec = experiment.spec;
  const tasks = useQuery({
    queryKey: ["task-qa-experiment-tasks", identity.userId, selected],
    enabled: !benchmarkId,
    queryFn: ({ signal }) =>
      Promise.all(selected.map((id) => fetchCorpusTask(id, signal))),
  });
  const arms: PromptArms = {
    qaProposalId: experiment.proposalId,
    committedOverlayId: spec.committed_overlay_id,
    editedOverlayId: spec.edited_overlay_id,
    taskDrafts: Object.fromEntries(
      Object.entries(spec.task_drafts)
        .filter(([id]) => selected.includes(id))
        .map(([id, value]) => [
          id,
          {
            draftId: value.draft_id,
            expectedRevisionId: value.expected_revision_id,
          },
        ]),
    ),
  };
  return (
    <section className="space-y-3 rounded border border-border-soft p-3 text-sm">
      <h3 className="font-semibold">Review prompt comparison</h3>
      <p>
        Committed versus edited prompts · fixed judge · exact revisions from{" "}
        {spec.commit === "immutable tasks"
          ? spec.commit
          : spec.commit.slice(0, 8)}
        . Start with one task per arm.
      </p>
      <details>
        <summary className="cursor-pointer">
          Review all prompt changes in these arms
        </summary>
        <p className="text-xs text-fg-muted">
          Includes existing workspace edits as well as this proposal.
        </p>
        {spec.prompt_diffs?.map((file) => (
          <div key={file.path} className="my-2">
            <p className="font-mono text-xs">{file.path}</p>
            <pre className="max-h-64 overflow-auto whitespace-pre-wrap text-xs">
              {file.diff}
            </pre>
          </div>
        ))}
      </details>
      {spec.task_ids.map((id) => (
        <label className="flex gap-2" key={id}>
          <input
            type="checkbox"
            checked={selected.includes(id)}
            onChange={() =>
              setSelected((current) =>
                current.includes(id)
                  ? current.filter((value) => value !== id)
                  : [...current, id],
              )
            }
          />
          {id}
        </label>
      ))}
      {!benchmarkId && tasks.data?.length ? (
        <SelectionRun
          devUserId={identity.userId}
          tasks={tasks.data}
          onClear={() => setSelected([])}
          canCreate
          locked={false}
          promptArms={arms}
          onLaunched={onLaunched}
        />
      ) : selected.length && benchmarkId ? (
        <BenchmarkRunLauncher
          source={customBenchmarkSource(benchmarkId)}
          devUserId={identity.userId}
          taskSelection={{ mode: "subset", taskIds: selected }}
          selectedTaskCount={selected.length}
          totalTaskCount={spec.task_ids.length}
          promptArms={arms}
          onLaunched={onLaunched}
        />
      ) : null}
    </section>
  );
}
