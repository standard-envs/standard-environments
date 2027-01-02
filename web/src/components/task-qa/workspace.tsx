"use client";

import { Button as HeroButton, Popover } from "@heroui/react";
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { CreditRefusalText } from "@/components/credit-refusal-text";
import { qaRequest, qaContextRequest, qaEvidenceGroups, qaEvidenceSelection, type QaContext, type QaEvidenceSelection, type QaIssueStart, type QaSession } from "@/data/task-qa-client";
import { fetchLeaderboardGroupsSummary } from "@/data/custom-benchmark-leaderboard";
import { forgetQaAnalyzeSelection, useQaAnalyzeSelection } from "@/data/task-qa-analyze";
import { useIdentity } from "@/lib/identity";
import { Conversation, TerminalTitle, useConversationLayout } from "./conversation";
import { conversationOptions } from "./conversation-title";
import styles from "./conversation.module.css";
import { TASK_QA_PLUGIN, type TaskQaProps } from "./types";
import { AnalyzeSelection } from "./analyze-selection";
import { GroupPicker } from "./group-picker";
import { IssueStart } from "./issue-start";
import { MAX_SELECTED_RUNS, emptyFilter, sameSelection, selectionContext } from "./evidence-selection";
import { useLeaderboardGroupSelection } from "@/lib/leaderboard-group-selection";
import { GROUPING_ROWS } from "@/lib/leaderboard-grouping";
import { pluginSettingsHref } from "@/app/(app)/settings/settings-sections";
import { useGroupingChoice } from "@/components/leaderboard-model-groups";
import { Button, buttonVariants } from "@/components/ui/button";
import { restoreVisibleFocus, trapTab } from "@/lib/modal-focus";
import { useMarkContent } from "@/lib/page-reads";

const emptyContext: QaContext = {
  task_ids: [],
  group_ids: [],
  job_ids: [],
  analysis_ids: [],
  editable_paths: [],
};

/** Resolve the active shared group, or the saved model groups under Model groups, into bounded evidence for a new benchmark chat. */
async function benchmarkEvidenceContext(
  context: QaContext,
  benchmarkId: string,
  selectedGroupId: string | null | undefined,
  models: boolean,
): Promise<{ context: QaContext; preview?: QaEvidenceSelection }> {
  // Model groups applies once a saved group exists; otherwise the chat starts from Standard, as the picker opens.
  const modelChoice = GROUPING_ROWS.models.choiceId;
  let activeGroupId = selectedGroupId;
  if (!models && !activeGroupId) {
    activeGroupId = (await fetchLeaderboardGroupsSummary(benchmarkId)).groups[0]?.group_id;
    if (!activeGroupId) return { context };
  }
  const groups = await qaEvidenceGroups(benchmarkId, undefined, qaRequest);
  const onModels = models && groups.groups.some((item) => item.id === modelChoice && !item.unavailable);
  if (onModels) activeGroupId = modelChoice;
  else if (!activeGroupId) activeGroupId = (await fetchLeaderboardGroupsSummary(benchmarkId)).groups[0]?.group_id;
  if (!activeGroupId) return { context };

  const group = groups.groups.find((item) => item.id === activeGroupId);
  if (!group || group.unavailable) throw new Error("The active group is unavailable. Choose an available group before starting a conversation.");

  const filter = { ...emptyFilter, comparison_id: activeGroupId };
  const { data, capacity } = await qaEvidenceSelection(benchmarkId, filter, 0, undefined, qaRequest);
  if (data.unavailable) throw new Error("The active group is unavailable. Choose an available group before starting a conversation.");
  if (!data.run_count) return { context };
  if (capacity || data.oversized) return { preview: data, context: { ...context, evidence_filter: filter } };
  return { context: selectionContext(context, data.selection, filter) };
}

/** What a conversation's history and remount belong to: its plugin, benchmark or My tasks. */
export function workspaceScope({ benchmarkId, plugin }: Pick<TaskQaProps, "benchmarkId" | "plugin">) {
  return plugin?.name ?? benchmarkId ?? "my-tasks";
}

/** Tabs share the selected conversation without owning its lifetime. */
export function TaskQaWorkspace({
  inline = false,
  benchmarkId,
  taskIds = [],
  availableTasks = [],
  availableTasksPending = false,
  availableTasksError,
  onRetryAvailableTasks,
  onOpen,
  plugin,
  issueId,
  onIssueLeft,
  blocked,
}: TaskQaProps) {
  const { identity } = useIdentity();
  const title = plugin?.title ?? "Task QA";
  // Each plugin keeps its own history and last conversation, apart from Task QA's.
  const scope = workspaceScope({ benchmarkId, plugin });
  const [open, setOpen] = useState(inline);
  const [expanded, setExpanded] = useState(false);
  const [width, setWidth] = useState(520);
  const [widthOpen, setWidthOpen] = useState(false);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const drawerRef = useRef<HTMLElement>(null);
  const restoreFocus = useRef(false);

  /** Close the floating drawer and return keyboard focus to its trigger. */
  function closeDrawer() {
    setWidthOpen(false);
    restoreFocus.current = true;
    setOpen(false);
  }

  /** Keep Tab in the floating drawer, and handle Escape without discarding drafts or skipping open disclosures. */
  function handleFloatingKeyDown(event: KeyboardEvent<HTMLElement>) {
    // Keys from the portalled Width popover bubble here too, and it manages its own focus.
    if (event.target instanceof Node && drawerRef.current?.contains(event.target)) trapTab(event, drawerRef.current);
    if (event.key !== "Escape" || widthOpen || event.defaultPrevented || event.nativeEvent.isComposing) return;
    if (event.target instanceof HTMLElement) {
      if (event.target.matches('textarea, input:not([type="button"]):not([type="checkbox"]):not([type="radio"]):not([type="range"]), [contenteditable="true"]')) return;
      const openDetails = event.target.closest("details[open]");
      if (openDetails) {
        event.stopPropagation();
        openDetails.removeAttribute("open");
        openDetails.querySelector<HTMLElement>(":scope > summary")?.focus();
        return;
      }
    }
    event.stopPropagation();
    closeDrawer();
  }

  useEffect(/** Move focus into the floating drawer on open and restore trigger focus on close. */ () => {
    if (inline) return;
    if (open) drawerRef.current?.focus();
    else if (restoreFocus.current) {
      restoreFocus.current = false;
      restoreVisibleFocus(triggerRef.current);
    }
  }, [inline, open]);
  const [sessionId, setSessionId] = useState<string | null>(() => {
    if (typeof window === "undefined") return null;
    try {
      return localStorage.getItem(`ge.task-qa:${identity.userId}:${scope}`);
    } catch {
      return null;
    }
  });
  const [error, setError] = useState<string | null>(null);
  const [contextNotice, setContextNotice] = useState("");
  const [creating, setCreating] = useState(false);
  const [precreate, setPrecreate] = useState<{ context: QaContext; preview: QaEvidenceSelection | null; summary: QaEvidenceSelection | null; pending: boolean; blocked: boolean; initialTaskIds: string[] } | null>(null);
  const [objective, setObjective] = useState<{ sessionId: string; text: string } | null>(null);
  // The URL drops the issue a server round trip later, so a started issue hides at once.
  const [startedIssue, setStartedIssue] = useState<string | null>(null);
  if (startedIssue && !issueId) setStartedIssue(null);
  // An issue waiting to start takes the panel: its start, or what blocks one.
  const issuePending = Boolean(issueId && benchmarkId && startedIssue !== issueId);
  // A restored conversation marks once its history loads; every other panel is its own content.
  useMarkContent(!(sessionId && !issuePending && !precreate));
  const issueStart = useQuery({
    queryKey: ["task-qa-issue-start", identity.userId, benchmarkId, issueId],
    enabled: open && !blocked && Boolean(benchmarkId && issueId),
    queryFn: ({ signal }) => qaRequest<QaIssueStart>(`/benchmarks/${benchmarkId}/issues/${issueId}/start`, "GET", undefined, signal),
    retry: false,
    refetchOnWindowFocus: false,
  });
  // Composer mode and rail state survive switching conversations, which remounts each one.
  const layout = useConversationLayout();
  const [headerSlot, setHeaderSlot] = useState<HTMLDivElement | null>(null);
  // New chats start from the grouping the Leaderboard, Analyze and the evidence picker open on.
  const grouping = useGroupingChoice({ benchmarkId: benchmarkId ?? "", devUserId: identity.userId ?? "", ownerKind: "custom" });
  const analyze = useQaAnalyzeSelection(identity.userId, benchmarkId, open, grouping.models);
  const navigation = useLeaderboardGroupSelection(identity.userId, benchmarkId ?? "", open && Boolean(benchmarkId));
  const groupingPending = Boolean(benchmarkId) && grouping.models === undefined;
  const membersUnavailable = Boolean(benchmarkId && !analyze.selected && !taskIds.length && (availableTasksPending || availableTasksError));
  // A blocked normal start skips the start-evidence read; an open precreate (which renders GroupPicker) keeps it.
  const startEvidenceActive = !blocked || Boolean(precreate);
  const benchmarkEvidence = useQuery({
    queryKey: ["task-qa-start-evidence", identity.userId, benchmarkId, navigation.groupId, grouping.models === true],
    enabled: open && membersUnavailable && !groupingPending && startEvidenceActive,
    retry: false,
    queryFn: () => benchmarkEvidenceContext(emptyContext, benchmarkId!, navigation.groupId, grouping.models === true),
  });
  const analyzeUnavailable = analyze.selected && (analyze.isPending || Boolean(analyze.error));
  // Bounded run evidence supplies its own task IDs; oversized narrowing retains the benchmark task scope.
  // A blocked normal start does not wait on the skipped read; an open precreate keeps this guard.
  const tasksUnavailable = membersUnavailable && startEvidenceActive && (precreate
    ? !precreate.context.group_ids.length
    : !benchmarkEvidence.data?.context.group_ids.length && !benchmarkEvidence.data?.preview);
  const selectedRuns = precreate?.summary?.run_count ?? 0;
  const selectedIdentities = (precreate?.summary?.job_count ?? 0) + (precreate?.summary?.trial_count ?? 0);
  const runLimit = precreate?.summary?.max_selected_runs ?? MAX_SELECTED_RUNS;
  const precreateValid = Boolean(precreate && !precreate.pending && !precreate.blocked && selectedRuns && selectedRuns <= runLimit && sameSelection(precreate.context, precreate.preview?.selection ?? null));
  const client = useQueryClient();
  const historyKey = ["task-qa-history", identity.userId, scope];
  const history = useInfiniteQuery({
    queryKey: historyKey,
    enabled: open,
    initialPageParam: 0,
    queryFn: ({ signal, pageParam }) => {
      const params = new URLSearchParams();
      if (benchmarkId) params.set("benchmark_id", benchmarkId);
      if (plugin) params.set("plugin", plugin.name);
      if (pageParam) params.set("offset", String(pageParam));
      return qaRequest<{
        items: Pick<QaSession, "session_id" | "title">[];
        next_offset: number | null;
      }>(
        `/sessions${params.toString() ? `?${params}` : ""}`,
        "GET",
        undefined,
        signal,
      );
    },
    getNextPageParam: (lastPage) => lastPage.next_offset,
  });

  const conversations = conversationOptions(history.data?.pages.flatMap((page) => page.items) ?? []);

  /** Remember a conversation ID, without storing its private content in local storage. */
  function select(id: string | null) {
    // A blocked start cannot use the waiting issue, so choosing anything else lets it go.
    if (blocked && issuePending) onIssueLeft?.();
    setSessionId(id);
    setContextNotice("");
    const key = `ge.task-qa:${identity.userId}:${scope}`;
    try {
      if (id) localStorage.setItem(key, id);
      else localStorage.removeItem(key);
    } catch {
      // Storage only restores the last conversation; selection still works without it.
    }
  }

  /** List a new conversation at once and open it; the refetch replaces this page. */
  async function adopt(row: QaSession) {
    client.setQueryData<typeof history.data>(historyKey, (data) => data ? {
      ...data, pages: data.pages.map((page, index) => index ? page : { ...page, items: [row, ...page.items] }),
    } : { pages: [{ items: [row], next_offset: null }], pageParams: [0] });
    select(row.session_id);
    await client.invalidateQueries({ queryKey: historyKey });
  }

  /** Open a conversation on the issue's frozen evidence, Refine skills chosen. */
  async function startFromIssue(start: QaIssueStart) {
    setCreating(true);
    setError(null);
    try {
      const row = await qaRequest<QaSession>("/sessions", "POST", {
        benchmark_id: benchmarkId,
        title: start.title,
        context: qaContextRequest(start.context),
      });
      layout.setMode("refine");
      layout.setShowSelectors(true);
      setObjective({ sessionId: row.session_id, text: start.objective });
      setStartedIssue(issueId ?? null);
      onIssueLeft?.();
      await adopt(row);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setCreating(false);
    }
  }

  /** Create the conversation, which queues its runtime so it boots while the user types. */
  async function create({ withoutAnalyze = false } = {}) {
    if (tasksUnavailable) return setError("Benchmark tasks are still loading; start the conversation once they load.");
    if (precreate && !precreateValid) return setError("Narrow the selection to the run and job limits before creating the conversation.");
    const fromAnalyze = analyze.selected && !withoutAnalyze && !precreate;
    setCreating(true);
    setError(null);
    setContextNotice("");
    try {
      let notice = "";
      let context = precreate?.context ?? (fromAnalyze ? analyze.data! : { ...emptyContext,
        task_ids: taskIds.length || !benchmarkId ? taskIds : availableTasks.map((task) => task.id) });
      if (benchmarkId && !fromAnalyze && !precreate) {
        const result = await benchmarkEvidence.refetch();
        if (result.error) throw result.error;
        const selected = result.data!;
        if (membersUnavailable && !selected.context.group_ids.length && !selected.preview) {
          return setError("Benchmark tasks are unavailable and the active group has no completed runs to start from.");
        }
        if (selected.preview) {
          setPrecreate({ context: { ...selected.context, task_ids: context.task_ids, editable_paths: context.editable_paths }, preview: selected.preview, summary: selected.preview, pending: false, blocked: false, initialTaskIds: context.task_ids });
          return;
        }
        if (selected.context.group_ids.length) context = selected.context;
        if (!context.task_ids.length && !context.group_ids.length) {
          notice = "No tasks or completed runs are available for this benchmark yet. You can discuss the selected Prompts files.";
        }
      }
      const row = await qaRequest<QaSession>("/sessions", "POST", {
        benchmark_id: benchmarkId ?? null,
        ...(plugin ? { plugin: plugin.name } : {}),
        context: qaContextRequest(context),
      });
      if (fromAnalyze && benchmarkId) forgetQaAnalyzeSelection(identity.userId, benchmarkId);
      setPrecreate(null);
      const adopted = adopt(row);
      setContextNotice(notice);
      await adopted;
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setCreating(false);
    }
  }

  return (
    <>
      {!inline ? (
        <Button
          ref={triggerRef}
          type="button"
          variant="primary"
          className="fixed bottom-5 right-5 z-30 shadow-lg"
          // The open drawer covers the trigger, so keyboard focus skips it until the drawer closes.
          tabIndex={open ? -1 : undefined}
          onClick={() => {
            setOpen(true);
            onOpen?.();
          }}
        >
          {title}
        </Button>
      ) : null}
      {open ? (
        <aside
          ref={drawerRef}
          role={inline ? undefined : "dialog"}
          aria-label={title}
          tabIndex={inline ? undefined : -1}
          onKeyDown={inline ? undefined : handleFloatingKeyDown}
          className={inline
            ? "flex h-full min-h-0 w-full flex-col bg-panel"
            : "fixed bottom-0 right-0 top-12 z-40 flex max-w-full flex-col border-l border-border-soft bg-panel shadow-2xl outline-none md:top-0"}
          style={inline ? undefined : {
            width: expanded ? "min(1100px, 100vw)" : `min(${width}px, 100vw)`,
          }}
        >
          <header className="flex shrink-0 flex-wrap items-center gap-2 border-b border-border-soft px-3 py-2">
            <strong className="mr-auto text-sm">
              {title} <span className="font-normal text-muted">· private</span>
            </strong>
            {!inline ? (
              <>
                <Popover isOpen={widthOpen} onOpenChange={setWidthOpen}>
                  <HeroButton
                    variant="tertiary"
                    className={`${buttonVariants({ variant: "default" })} md:h-7 data-[pressed=true]:scale-100`}
                  >
                    Width
                  </HeroButton>
                  <Popover.Content placement="bottom end" offset={6} className="w-60 rounded-xl border border-border bg-panel p-3 text-text shadow-overlay">
                    <Popover.Dialog aria-label="Panel width settings" className="outline-none">
                      <label className="flex flex-col gap-2 text-xs text-muted">
                        <span className="flex items-center justify-between gap-2 font-medium text-text">
                          <span>Panel width</span>
                          <span className="font-mono tabular-nums text-muted">{expanded ? "Expanded" : `${width}px`}</span>
                        </span>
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
                    </Popover.Dialog>
                  </Popover.Content>
                </Popover>
                <Button
                  type="button"
                  variant="default"
                  onClick={() => setExpanded(!expanded)}
                >
                  {expanded ? "Collapse" : "Expand"}
                </Button>
                <Button
                  type="button"
                  variant="default"
                  aria-label={`Close ${title}`}
                  onClick={closeDrawer}
                >
                  Close
                </Button>
              </>
            ) : null}
            <select
              aria-label="Conversation history"
              className="min-w-0 flex-[1_1_9rem] rounded border border-border-soft bg-panel p-2 text-sm"
              value={sessionId ?? ""}
              title={conversations.find((row) => row.session_id === sessionId)?.label ?? "Choose a conversation"}
              onChange={(event) => select(event.target.value || null)}
            >
              <option value="">Choose a conversation</option>
              {conversations.map((row) => (
                <option value={row.session_id} key={row.session_id} title={row.label}>
                  {row.label}
                </option>
              ))}
            </select>
            {history.hasNextPage ? (
              <Button
                type="button"
                variant="default"
                disabled={history.isFetchingNextPage}
                onClick={() => void history.fetchNextPage()}
              >
                {history.isFetchingNextPage ? "Loading older conversations…" : "Load older conversations"}
              </Button>
            ) : null}
            <Button
              type="button"
              variant="default"
              // An unresolved handoff opens the start panel, which says why and offers to start without it.
              // A blocked start opens the start panel too, which says what is in the way.
              onClick={() => analyzeUnavailable || blocked ? select(null) : void create()}
              disabled={creating || tasksUnavailable || Boolean(precreate) || groupingPending}
            >
              New
            </Button>
            <div ref={setHeaderSlot} className="contents" />
          </header>
          {error || history.error ? (
            <p role="alert" className="p-3 text-sm text-err">
              <CreditRefusalText text={error ?? history.error?.message ?? ""} />
            </p>
          ) : null}
          {contextNotice ? <p role="status" className="shrink-0 p-3 text-sm text-muted">{contextNotice}</p> : null}
          {tasksUnavailable ? availableTasksError ? <p role="alert" className="p-3 text-sm text-err">
            Could not load benchmark tasks: {availableTasksError}{" "}
            <Button type="button" variant="default" size="sm" className="ml-2" onClick={onRetryAvailableTasks}>Retry benchmark tasks</Button>
          </p> : <p role="status" className="p-3 text-sm">Loading benchmark tasks…</p> : null}
          {precreate && benchmarkId ? <section aria-label="Choose conversation evidence" className="min-h-0 flex-1 space-y-3 overflow-y-auto p-4 text-sm">
            <h2 className="font-semibold">Choose conversation evidence</h2>
            <p>Narrow the active group by model, task, harness or run before creating a conversation.</p>
            <p role="status">{selectedRuns} runs · {selectedIdentities} jobs and trials selected. Limit: {runLimit} runs.</p>
            <fieldset disabled={creating}>
              <GroupPicker benchmarkId={benchmarkId} draft={precreate.context} onPendingChange={(pending) => setPrecreate((current) => current ? { ...current, pending } : current)} onBlockedChange={(blocked) => setPrecreate((current) => current ? { ...current, blocked } : current)} onPreviewChange={(preview) => setPrecreate((current) => current ? { ...current, preview, summary: preview ?? current.summary } : current)} onChange={(context) => setPrecreate((current) => current ? {
                ...current, summary: context.evidence_filter ? current.summary : null, context: { ...context, task_ids: context.evidence_filter ? context.task_ids : current.initialTaskIds },
              } : current)} />
            </fieldset>
            <div className="flex gap-2">
              <Button type="button" variant="primary" disabled={creating || tasksUnavailable || !precreateValid} onClick={() => void create()}>Create conversation</Button>
              <Button type="button" variant="default" disabled={creating} onClick={() => setPrecreate(null)}>Cancel</Button>
            </div>
          </section> : issuePending && !blocked ? (
            <IssueStart
              start={issueStart.data}
              error={issueStart.error?.message}
              creating={creating}
              onStart={(start) => void startFromIssue(start)}
              onCancel={() => onIssueLeft?.()}
            />
          ) : sessionId && !issuePending ? (
            <Conversation
              key={`${identity.userId}:${sessionId}`}
              sessionId={sessionId}
              objective={objective?.sessionId === sessionId ? objective.text : undefined}
              benchmarkId={benchmarkId}
              taskIds={taskIds}
              availableTasks={availableTasks}
              analyze={analyze}
              layout={layout}
              headerSlot={headerSlot}
              plugin={plugin}
            />
          ) : (
            <div className={`${styles.terminal} ${styles.window} ${styles.startWindow}`}>
              <TerminalTitle title={title} />
              <div className="space-y-4 p-6">
                <h2 className="font-semibold">
                  {plugin?.heading ?? "Understand a task. Test a better prompt."}
                </h2>
                {plugin ? <>
                  <p>{plugin.intro}</p>
                  <p>
                    Its harness, model and credential are set in{" "}
                    <a className="underline" href={pluginSettingsHref(plugin.name)}>Settings → Plugins</a>.
                  </p>
                </> : <>
                  <p>
                    Select completed runs and reports, then ask about quality, cost,
                    weak prompts or failure patterns. Answers link to the evidence
                    they use.
                  </p>
                  <p>
                    Prompt edits appear as proposals for your review. Configure Task
                    QA’s Codex model and credential in Settings → Plugins.
                  </p>
                </>}
                {analyze.data ? <AnalyzeSelection context={analyze.data} /> : null}
                {analyze.selected && analyze.isPending ? <p role="status">Loading Analyze selection…</p> : null}
                {blocked === "pick" ? <div role="status" className="flex flex-wrap items-center gap-3 text-warn">
                  <span>Choose the harness, model and credential your {title} conversations run on.</span>
                  <Link href={pluginSettingsHref(plugin?.name ?? TASK_QA_PLUGIN)} className={buttonVariants({ variant: "default", size: "sm" })}>Set up</Link>
                </div> : blocked === "closed" ? <p role="status" className="text-warn">
                  {title} is off or limited to admins, so no new conversation starts here. Your saved conversations stay readable.
                </p> : <>
                {analyze.error ? <div role="alert" className="space-y-2">
                  <p>{analyze.error.message}</p>
                  <div className="flex flex-wrap gap-2">
                    <Button type="button" variant="default" disabled={creating} onClick={() => void analyze.refetch()}>Retry Analyze selection</Button>
                    <Button type="button" variant="default" disabled={creating || tasksUnavailable || groupingPending} onClick={() => {
                      if (benchmarkId) forgetQaAnalyzeSelection(identity.userId, benchmarkId);
                      void create({ withoutAnalyze: true });
                    }}>Start without Analyze selection</Button>
                  </div>
                </div> : null}
                <Button
                  type="button"
                  variant="primary"
                  disabled={creating || analyzeUnavailable || tasksUnavailable || groupingPending}
                  onClick={() => void create()}
                >
                  Start conversation
                </Button>
                </>}
              </div>
            </div>
          )}
        </aside>
      ) : null}
    </>
  );
}

