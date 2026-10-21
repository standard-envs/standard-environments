"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Fragment, useCallback, useEffect, useRef, useState } from "react";

import { BenchmarkRunLauncher, type PromptArms } from "@/app/(app)/runs/benchmark-run-launcher";
import {
  buildPromptOverlays,
  clearPromptPicks,
  discardPromptFile,
  editInstructions,
  hasDeclaredRootInstruction,
  PromptFileNotText,
  savePromptFile,
  savePromptPicks,
  startPullRequest,
  type InstructionOutcome,
  type PromptFile,
  type PromptListing,
  type PromptRebaseConflict,
  type PromptRecoveryVersion,
  type PromptInstructionRecovery,
  type PromptTask,
  type PromptView,
} from "@/data/prompt-workspaces-client";
import {
  promptWorkspaceKeys,
  usePromptFile,
  usePromptListing,
  usePromptTree,
} from "@/data/prompt-workspaces-hooks";
import { AnalysisRecommendations } from "@/components/analysis-recommendations";
import { customBenchmarkSource, type RunGroup } from "@/data/run-groups-client";
import { cn } from "@/lib/utils";
import { usePromptViewReconciliation, useViewSaver, viewKey } from "./prompts-workspace-view-hooks";

const PANEL = "border-b border-border-soft p-4 text-[13px]";
const TASKS_PER_PAGE = 25;
const INSTRUCTIONS_PER_PAGE = 20;

const BUTTON =
  "rounded border border-border-soft px-2 py-1 text-[12px] text-muted hover:bg-elev disabled:opacity-50";
/** A card's one primary action while it can act: the accent fill. */
const PRIMARY_BUTTON =
  "rounded border border-accent bg-accent px-2 py-1 text-[12px] font-semibold text-accent-fg hover:opacity-90";

interface PromptsWorkspaceProps {
  readonly benchmarkId: string;
  readonly devUserId: string;
  /** The launched arms, so Analyze can select both and keep their recommendation origin. */
  readonly onLaunched: (groups: readonly RunGroup[]) => void;
  /** An archived benchmark, or a caller without write access: prompts read only. */
  readonly readOnly?: boolean;
}

/** A repository benchmark's prompts: tick files to edit them side by side, edit many
 * instructions at once, and run the edits against the committed prompts. */
export function PromptsWorkspace(props: PromptsWorkspaceProps) {
  // Keyed by benchmark and user: either changing remounts it, so no open file, draft or
  // tick carries over to another benchmark or into another user's saved view.
  return <BenchmarkPromptsWorkspace key={`${props.devUserId}:${props.benchmarkId}`} {...props} />;
}

/** One benchmark's workspace, mounted afresh for each benchmark. */
function BenchmarkPromptsWorkspace({
  benchmarkId,
  devUserId,
  onLaunched,
  readOnly = false,
}: PromptsWorkspaceProps) {
  const listing = usePromptListing(devUserId, benchmarkId);
  const conflict = listing.data?.rebaseConflict;
  const [recoveryDirty, setRecoveryDirty] = useState(false);
  const recovering = Boolean(conflict) || recoveryDirty;
  // The caller's ticks, kept in the database per benchmark, so they come back on any
  // browser or port. Seeded from the first listing on screen (cached or fresh).
  const [open, setOpen] = useState<readonly string[]>([]);
  const [unlistedOpen, setUnlistedOpen] = useState<readonly string[]>([]);
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const [dirty, setDirty] = useState<ReadonlySet<string>>(() => new Set());
  /** Records whether the editor of *path* holds unsaved text. */
  const markDirty = useCallback((path: string, unsaved: boolean) => {
    setDirty((current) => {
      if (current.has(path) === unsaved) return current;
      const next = new Set(current);
      if (unsaved) next.add(path);
      else next.delete(path);
      return next;
    });
  }, []);
  const [picking, setPicking] = useState(false);
  const viewSaver = useViewSaver(benchmarkId, devUserId);
  const saveView = viewSaver.save;
  const rebaseView = viewSaver.rebase;
  const currentKey = viewKey({ openPaths: open, selectedTaskIds: [...selected] });
  const { baseline, touch: touchView } = usePromptViewReconciliation({
    listing: recovering ? { ...listing, data: undefined } : listing,
    currentKey,
    viewSaver,
    setOpen,
    setSelected,
  });
  const lastSent = useRef<string | null>(null);
  useEffect(() => {
    if (!recovering && currentKey === baseline) rebaseView({ openPaths: open, selectedTaskIds: [...selected] });
  }, [baseline, recovering, currentKey, open, rebaseView, selected]);
  useEffect(
    /** Saves the ticks whenever they differ from what the server last had. */
    () => {
      if (recovering || baseline === null) return;
      const view: PromptView = { openPaths: open, selectedTaskIds: [...selected] };
      const key = viewKey(view);
      if (key === baseline && !viewSaver.saving) { lastSent.current = key; return; }
      if (key === (lastSent.current ?? baseline)) return;
      lastSent.current = key;
      saveView(view);
    },
    [baseline, recovering, open, saveView, selected, viewSaver.saving],
  );

  if (listing.isPending) return <p className={PANEL}>loading…</p>;
  // A failed refetch keeps the cached listing on screen, so open editors keep their drafts.
  const failed = listing.error ? (
    <p role="alert" className={cn(PANEL, "text-err")}>
      {listing.error.message}
    </p>
  ) : null;
  if (!listing.data) return failed;
  const data = listing.data;
  const bulkTaskIds = new Set(
    data.tasks.filter(hasDeclaredRootInstruction).map((task) => task.taskId),
  );
  const unlistedPaths = new Set(data.unlisted.map((file) => file.path));
  const recoverableInstructions = new Set(data.tasks.flatMap((task) => task.otherChanges
    .filter((path) => path === "instruction.md" || /^steps\/[^/]+\/instruction\.md$/.test(path))
    .map((path) => `${task.folder}/${path}`)));
  const writablePaths = new Set([
    ...data.skills.flatMap((skill) => skill.files.map((file) => file.path)),
    ...data.files.map((file) => file.path),
    ...data.tasks.flatMap((task) => task.instructionPaths),
    ...[...unlistedPaths].filter((path) => recoverableInstructions.has(path)),
  ]);
  const editorPaths = [...new Set([...open, ...unlistedOpen.filter((path) => unlistedPaths.has(path)), ...dirty])];
  /** Opens retained edits without persisting an executable prompt selection. */
  const openUnlisted = (path: string) => setUnlistedOpen((paths) => paths.includes(path) ? paths : [...paths, path]);
  /** Closes the single mounted editor while retaining any unsaved text. */
  const closeEditor = (path: string) => {
    if (dirty.has(path)) return;
    if (unlistedOpen.includes(path)) setUnlistedOpen((paths) => paths.filter((value) => value !== path));
    else toggleOpen(path);
  };
  /** Opens or closes an editor for *path*; one holding unsaved text stays open. */
  const toggleOpen = (path: string) => {
    if (dirty.has(path)) return;
    touchView();
    setOpen((paths) => (paths.includes(path) ? paths.filter((p) => p !== path) : [...paths, path]));
  };
  /** Adds or removes a task from the bulk edit's selection. */
  const toggleSelected = (taskId: string) => {
    if (!bulkTaskIds.has(taskId)) return;
    touchView();
    setSelected((ids) => {
      const next = new Set(ids);
      if (!next.delete(taskId)) next.add(taskId);
      return next;
    });
  };
  /** Ticks every task with a declared root instruction, or clears them all. */
  const selectAllTasks = (ticked: boolean) => {
    touchView();
    setSelected(new Set(ticked ? bulkTaskIds : []));
  };

  return (
    <div>
      <AnalysisRecommendations />
      {failed}
      <PromptRebaseRecovery benchmarkId={benchmarkId} devUserId={devUserId}
        conflict={conflict ?? null} readOnly={readOnly} repository={`${data.fullName} at ${data.commit.slice(0, 7)}`} onDirtyChange={setRecoveryDirty} />
      {recovering ? null : (
      <div className={cn(PANEL, "flex flex-wrap items-center gap-3 text-muted")}>
        <span className="min-w-0 flex-1">
          {data.fullName} at {data.commit.slice(0, 7)} · prompts{" "}
          {data.picked ? "you picked" : "from ge.toml"}. A skill edit reaches every task in
          the run; a picked file outside a skill folder only goes into the pull request.
          {readOnly ? " This benchmark is read-only here, so its prompts can be read only." : null}
          {viewSaver.failure ? (
            <span role="status" className="block text-warn">
              Your ticks were not saved, so they may not come back next visit: {viewSaver.failure}
            </span>
          ) : null}
        </span>
        {readOnly ? null : (
          <>
            <button type="button" className={BUTTON} onClick={() => setPicking((open) => !open)}>
              Pick prompts
            </button>
            <PullRequestButton benchmarkId={benchmarkId} listing={data} unsaved={dirty.size > 0} />
          </>
        )}
      </div>
      )}
      {picking && !readOnly && !recovering ? (
        <PromptPicker
          benchmarkId={benchmarkId}
          devUserId={devUserId}
          listing={data}
          onClose={() => setPicking(false)}
        />
      ) : null}
      <div hidden={recovering} className={recovering ? "hidden" : "grid gap-0 lg:grid-cols-[minmax(16rem,22rem)_1fr]"}>
        {!recovering ? <PromptTree
          listing={data}
          open={open}
          selected={selected}
          bulkTaskIds={bulkTaskIds}
          onToggleOpen={toggleOpen}
          onToggleSelected={toggleSelected}
          onSelectAll={selectAllTasks}
        /> : null}
        <div className="grid auto-rows-min gap-3 p-4 xl:grid-cols-2">
          {editorPaths.length === 0 ? (
            <p className="text-[13px] text-muted">
              Tick a file, or Open a task&apos;s instruction, to edit it here.
            </p>
          ) : (
            editorPaths.map((path) => (
              <PromptEditor
                key={path}
                benchmarkId={benchmarkId}
                devUserId={devUserId}
                path={path}
                edited={isEdited(data, path)}
                readOnly={readOnly || recovering}
                recoveryUnavailable={!writablePaths.has(path)}
                onClose={() => closeEditor(path)}
                onDirtyChange={markDirty}
              />
            ))
          )}
        </div>
      </div>
      {!recovering && data.unlisted.length > 0 ? (
        <UnlistedEdits
          benchmarkId={benchmarkId}
          devUserId={devUserId}
          files={data.unlisted}
          readOnly={readOnly}
          onOpen={openUnlisted}
          openable={recoverableInstructions}
        />
      ) : null}
      {readOnly || recovering ? null : (
        <>
          <BulkInstructionBar
            benchmarkId={benchmarkId}
            devUserId={devUserId}
            tasks={data.tasks.filter((task) => bulkTaskIds.has(task.taskId) && selected.has(task.taskId))}
            onOpen={(path) => {
              touchView();
              setOpen((paths) => (paths.includes(path) ? paths : [...paths, path]));
            }}
          />
          <RunEdits
            benchmarkId={benchmarkId}
            devUserId={devUserId}
            listing={data}
            onLaunched={onLaunched}
          />
        </>
      )}
    </div>
  );
}

/** Recover old instruction drafts without exposing them as current runnable tasks. */
function PromptRebaseRecovery({ benchmarkId, devUserId, conflict, readOnly, repository, onDirtyChange }: {
  readonly benchmarkId: string;
  readonly devUserId: string;
  readonly conflict: PromptRebaseConflict | null;
  readonly readOnly: boolean;
  readonly repository: string;
  readonly onDirtyChange: (dirty: boolean) => void;
}) {
  const client = useQueryClient();
  const [open, setOpen] = useState<readonly string[]>([]);
  const [dirty, setDirty] = useState<ReadonlySet<string>>(new Set());
  /** Keep list actions from discarding text still held by an editor. */
  const markDirty = useCallback((path: string, unsaved: boolean) => {
    setDirty((current) => {
      if (current.has(path) === unsaved) return current;
      const next = new Set(current);
      if (unsaved) next.add(path);
      else next.delete(path);
      return next;
    });
  }, []);
  const discard = useMutation({
    mutationFn: (file: PromptInstructionRecovery) => discardPromptFile(benchmarkId, file.path, file),
    onSuccess: () => client.invalidateQueries({ queryKey: promptWorkspaceKeys.listing(devUserId, benchmarkId) }),
  });
  useEffect(() => { onDirtyChange(dirty.size > 0); }, [dirty, onDirtyChange]);
  const instructions = conflict?.instructions ?? [];
  const available = new Set(instructions.map((file) => file.path));
  const editors = [...new Set([...open, ...dirty])].filter((path) => available.has(path) || dirty.has(path));
  if (!conflict && dirty.size === 0) return null;
  return <section aria-label="Prompt rebase recovery" className={PANEL}>
    <p className="text-muted">{repository}</p>
    <h2 className="mt-2 font-semibold">Recover retained instruction edits</h2>
    <p role="alert" className="mt-2 text-warn">{conflict?.message ?? "The retained instruction edits were cleared elsewhere. Your unsaved text is kept below."}</p>
    <p className="mt-2">These instructions belong to retained task drafts from the previous import. Open them to inspect or update that old version.
      Discard the retained instruction changes before picking prompts, running tasks or publishing a pull request.</p>
    {readOnly ? <p className="mt-2 text-muted">This benchmark is read-only here; retained instructions can only be inspected.</p> : null}
    <ul aria-label="Retained instruction edits" className="mt-3 space-y-2">
      {instructions.map((file) => <li key={file.path} className="flex flex-wrap items-center gap-2">
        <span className="min-w-0 flex-1 break-all">{file.path}</span>
        {file.digest === null ? <span className="text-warn">deleted in retained draft</span> : null}
        <button type="button" className={BUTTON} aria-label={`Open ${file.path}`}
          onClick={() => setOpen((paths) => paths.includes(file.path) ? paths : [...paths, file.path])}>Open</button>
        {readOnly ? null : <button type="button" className={BUTTON} aria-label={`Discard ${file.path}`}
          disabled={discard.isPending || dirty.has(file.path)} title={dirty.has(file.path) ? "Save or discard unsaved text in its editor first" : undefined}
          onClick={() => discard.mutate(file)}>Discard</button>}
      </li>)}
    </ul>
    {discard.error ? <p role="alert" className="mt-2 text-err">{discard.error.message}</p> : null}
    <div className="mt-3 grid auto-rows-min gap-3 xl:grid-cols-2">
      {editors.map((path) => {
        const version = instructions.find((file) => file.path === path);
        return <PromptEditor key={path} benchmarkId={benchmarkId} devUserId={devUserId}
          path={path} edited readOnly={readOnly} recovery={version} recoveryUnavailable={!available.has(path)} onDirtyChange={markDirty}
          onClose={() => setOpen((paths) => paths.filter((value) => value !== path))} />;
      })}
    </div>
  </section>;
}

/** Whether the workspace holds an edit of *path*. */
function isEdited(listing: PromptListing, path: string): boolean {
  const files = [...listing.skills.flatMap((skill) => skill.files), ...listing.files, ...listing.unlisted];
  return (
    files.some((file) => file.path === path && file.edited) ||
    listing.tasks.some((task) =>
      (task.path === path && task.instructionPaths.includes(path) && task.edited) ||
      (task.instructionPaths.includes(path) && task.otherChanges.includes(path.slice(task.folder.length + 1))),
    )
  );
}

/** The skill, template and instruction files, each ticked to open its editor. */
function PromptTree({
  listing,
  open,
  selected,
  bulkTaskIds,
  onToggleOpen,
  onToggleSelected,
  onSelectAll,
}: {
  readonly listing: PromptListing;
  readonly open: readonly string[];
  readonly selected: ReadonlySet<string>;
  readonly bulkTaskIds: ReadonlySet<string>;
  readonly onToggleOpen: (path: string) => void;
  readonly onToggleSelected: (taskId: string) => void;
  readonly onSelectAll: (ticked: boolean) => void;
}) {
  const total = listing.tasks.length;
  const [taskPage, setTaskPage] = useState(0);
  const page = Math.min(taskPage, Math.max(0, Math.ceil(total / TASKS_PER_PAGE) - 1));
  if (page !== taskPage) setTaskPage(page);
  const offset = page * TASKS_PER_PAGE;
  const selectable = bulkTaskIds.size;
  const ticked = listing.tasks.filter(
    /** Ticked for the bulk edit. */ (task) => bulkTaskIds.has(task.taskId) && selected.has(task.taskId),
  ).length;
  const some = ticked > 0 && ticked < selectable;
  return (
    <nav aria-label="Prompts" className="border-r border-border-soft p-4 text-[13px]">
      {listing.skills.map((skill) => (
        <section key={skill.path} className="mb-4">
          <h3 className={RAIL_HEADING}>{skill.folder}</h3>
          {skill.files.map((file) => (
            <FileRow key={file.path} file={file} ticked={open.includes(file.path)} onToggle={onToggleOpen} />
          ))}
        </section>
      ))}
      {listing.files.length > 0 ? (
        <section className="mb-4">
          <h3 className={RAIL_HEADING}>Templates</h3>
          {listing.files.map((file) => (
            <FileRow key={file.path} file={file} ticked={open.includes(file.path)} onToggle={onToggleOpen} />
          ))}
        </section>
      ) : null}
      <section>
        <div className="mb-1 flex items-center gap-2 px-1.5">
          <input
            type="checkbox"
            className="accent-accent"
            aria-label={`Select all ${selectable} task instructions`}
            aria-checked={some ? "mixed" : selectable > 0 && ticked === selectable}
            ref={/** Shows the half-tick, which only the DOM property can set. */ (node) => {
              if (node) node.indeterminate = some;
            }}
            checked={selectable > 0 && ticked === selectable}
            disabled={selectable === 0}
            onChange={/** Ticks every eligible task, or clears them all. */ (event) => onSelectAll(event.target.checked)}
          />
          <h3 className={cn(RAIL_HEADING, "mb-0 px-0")}>Task instructions · {total}</h3>
        </div>
        {total > TASKS_PER_PAGE ? <div className="mb-2 flex flex-wrap items-center gap-2 text-xs">
          <button className={BUTTON} disabled={page === 0} onClick={() => setTaskPage(page - 1)}>Previous tasks</button>
          <span role="status">Tasks {offset + 1}–{Math.min(offset + TASKS_PER_PAGE, total)} of {total}</span>
          <button className={BUTTON} disabled={offset + TASKS_PER_PAGE >= total} onClick={() => setTaskPage(page + 1)}>Next tasks</button>
        </div> : null}
        {listing.tasks.slice(offset, offset + TASKS_PER_PAGE).map((task) => (
          <Fragment key={task.taskId}>
            <div className={railRow((bulkTaskIds.has(task.taskId) && selected.has(task.taskId)) || open.includes(task.path))}>
              <input
                type="checkbox"
                className="accent-accent"
                aria-label={`Select ${task.name}`}
                checked={bulkTaskIds.has(task.taskId) && selected.has(task.taskId)}
                disabled={!bulkTaskIds.has(task.taskId)}
                onChange={() => onToggleSelected(task.taskId)}
              />
              <span className="min-w-0 flex-1 truncate" title={task.path}>
                {task.name}
              </span>
              {task.edited ? <span className="text-accent">edited</span> : null}
              {task.instructionPaths.includes(task.path) ? (
                <button
                  type="button"
                  className="text-accent underline-offset-2 hover:underline"
                  aria-pressed={open.includes(task.path)}
                  onClick={() => onToggleOpen(task.path)}
                >
                  Open
                </button>
              ) : null}
            </div>
            <TaskInstructions task={task} open={open} onToggleOpen={onToggleOpen} />
          </Fragment>
        ))}
      </section>
    </nav>
  );
}

/** Page a task's declared steps while keeping edit checks within that task. */
function TaskInstructions({ task, open, onToggleOpen }: {
  readonly task: PromptTask;
  readonly open: readonly string[];
  readonly onToggleOpen: (path: string) => void;
}) {
  const paths = task.instructionPaths.filter((path) => path !== task.path);
  const [instructionPage, setInstructionPage] = useState(0);
  const page = Math.min(instructionPage, Math.max(0, Math.ceil(paths.length / INSTRUCTIONS_PER_PAGE) - 1));
  if (page !== instructionPage) setInstructionPage(page);
  const offset = page * INSTRUCTIONS_PER_PAGE;
  const edited = new Set(task.otherChanges);
  return <>
    {paths.length > INSTRUCTIONS_PER_PAGE ? <div className="mb-1 ml-5 flex flex-wrap items-center gap-2 text-xs">
      <button className={BUTTON} aria-label={`Previous instructions for ${task.name}`} disabled={page === 0}
        onClick={() => setInstructionPage(page - 1)}>Previous instructions</button>
      <span role="status">Instructions {offset + 1}–{Math.min(offset + INSTRUCTIONS_PER_PAGE, paths.length)} of {paths.length}</span>
      <button className={BUTTON} aria-label={`Next instructions for ${task.name}`} disabled={offset + INSTRUCTIONS_PER_PAGE >= paths.length}
        onClick={() => setInstructionPage(page + 1)}>Next instructions</button>
    </div> : null}
    {paths.slice(offset, offset + INSTRUCTIONS_PER_PAGE).map((path) => (
      <div key={path} className={cn(railRow(open.includes(path)), "ml-5")}>
        <span className="min-w-0 flex-1 truncate" title={path}>{path.slice(task.folder.length + 1)}</span>
        {edited.has(path.slice(task.folder.length + 1)) ? <span className="text-accent">edited</span> : null}
        <button type="button" className="text-accent underline-offset-2 hover:underline"
          aria-label={`Open ${path.slice(task.folder.length + 1)}`} aria-pressed={open.includes(path)}
          onClick={() => onToggleOpen(path)}>Open</button>
      </div>
    ))}
  </>;
}

/** A rail section's label: small caps in the faint chrome text. */
const RAIL_HEADING = "mb-1 px-1.5 text-[12px] font-semibold uppercase tracking-[0.07em] text-faint";

/** A rail row; a ticked one takes the raised fill and full-strength text. */
const railRow = (ticked: boolean) =>
  cn(
    "flex items-center gap-2 rounded px-1.5 py-1 hover:bg-elev",
    ticked ? "bg-elev text-text" : "text-muted",
  );

/** One file's tick box, marked when edited or changed upstream. */
function FileRow({
  file,
  ticked,
  onToggle,
}: {
  readonly file: PromptFile;
  readonly ticked: boolean;
  readonly onToggle: (path: string) => void;
}) {
  return (
    <label className={railRow(ticked)} title={file.path}>
      <input
        type="checkbox"
        className="accent-accent"
        aria-label={file.path}
        checked={ticked}
        onChange={() => onToggle(file.path)}
      />
      <span className="min-w-0 flex-1 truncate">{file.path.split("/").pop()}</span>
      {file.edited ? <span className="text-accent">edited</span> : null}
      {file.changedUpstream ? <span className="text-warn">changed upstream</span> : null}
    </label>
  );
}

/** One file's editor: save, discard or close, warning when it changed underneath. */
function PromptEditor({
  benchmarkId,
  devUserId,
  path,
  edited,
  readOnly,
  recoveryUnavailable = false,
  recovery,
  onClose,
  onDirtyChange,
}: {
  readonly benchmarkId: string;
  readonly devUserId: string;
  readonly path: string;
  readonly edited: boolean;
  readonly readOnly: boolean;
  readonly recoveryUnavailable?: boolean;
  readonly recovery?: PromptRecoveryVersion;
  readonly onClose: () => void;
  /** Told whether this editor holds unsaved text, so the page can hold a GitHub push. */
  readonly onDirtyChange: (path: string, dirty: boolean) => void;
}) {
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState<string | null>(null);
  const [boundRecovery, setBoundRecovery] = useState(recovery);
  const versionChanged = Boolean(recovery && (recovery.draftId !== boundRecovery?.draftId || recovery.revisionId !== boundRecovery?.revisionId));
  if (draft === null && versionChanged) setBoundRecovery(recovery);
  const file = usePromptFile(devUserId, benchmarkId, path, boundRecovery);
  // The text the draft started from, to tell when the file changed under it.
  const [draftBase, setDraftBase] = useState<string | null>(null);
  /** Refetches the listing and this file after a save or discard. */
  const refresh = () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: promptWorkspaceKeys.listing(devUserId, benchmarkId) }),
      queryClient.invalidateQueries({ queryKey: promptWorkspaceKeys.file(devUserId, benchmarkId, path) }),
    ]);
  const save = useMutation({
    mutationFn: (text: string) => savePromptFile(benchmarkId, path, text, boundRecovery),
    onSuccess: async (savedVersion) => {
      if (boundRecovery && savedVersion) setBoundRecovery(savedVersion);
      await refresh();
      setDraft(null);
    },
  });
  const discard = useMutation({
    mutationFn: () => discardPromptFile(benchmarkId, path, boundRecovery),
    onSuccess: async () => {
      await refresh();
      setDraft(null);
    },
  });
  const dirty = draft !== null;
  useEffect(() => {
    onDirtyChange(path, dirty);
    return () => onDirtyChange(path, false);
  }, [dirty, onDirtyChange, path]);
  const recoveryLost = recoveryUnavailable || (versionChanged && !save.isPending);
  const notText = file.error instanceof PromptFileNotText && !recoveryLost;
  const text = draft ?? file.data ?? "";
  const changedUnderDraft = draft !== null && file.data !== undefined && file.data !== draftBase;
  const busy = save.isPending || discard.isPending;
  const error = file.error ?? save.error ?? discard.error;
  const parts = path.split("/");
  const fileName = parts.at(-1);
  // The folder holding the file names its skill or task, which tells two SKILL.md apart.
  const folderName = parts.at(-2) ?? "";
  return (
    <section aria-label={path} className="paper flex flex-col overflow-hidden rounded-xl border text-[13px]">
      <header className="flex items-center gap-2 border-b border-border-soft px-4 py-2.5">
        <span className="flex min-w-0 flex-1 items-baseline gap-2" title={path}>
          <span className="shrink-0 font-semibold">{fileName}</span>
          <span className="min-w-0 truncate text-[12px] text-faint">{folderName}</span>
        </span>
        {draft !== null ? <span className="text-warn">unsaved</span> : edited ? <span className="text-accent">edited</span> : null}
        {readOnly || notText ? null : (
          <>
            <button
              type="button"
              className={draft !== null && !busy && !recoveryLost ? PRIMARY_BUTTON : BUTTON}
              aria-label={`Save ${path}`}
              disabled={draft === null || busy || recoveryLost}
              onClick={() => save.mutate(text)}
            >
              Save
            </button>
            <button
              type="button"
              className={BUTTON}
              aria-label={`Discard ${path}`}
              disabled={(!edited && draft === null) || busy}
              onClick={() => (edited && !recoveryLost ? discard.mutate() : setDraft(null))}
            >
              {recoveryLost ? "Discard unsaved text" : "Discard"}
            </button>
          </>
        )}
        <button
          type="button"
          className={BUTTON}
          aria-label={`Close ${path}`}
          disabled={dirty}
          title={dirty ? "Save or discard first" : undefined}
          onClick={onClose}
        >
          Close
        </button>
      </header>
      {error ? (
        <p role="alert" className="px-4 py-2 text-err">
          {error.message}
        </p>
      ) : null}
      {recoveryLost ? <p role="status" className="px-4 py-2 text-warn">{boundRecovery
        ? "This retained draft changed or was cleared elsewhere. Copy or discard the unsaved text; it cannot be saved to the current task."
        : "This file is no longer declared in the workspace. Copy or discard the unsaved text; it cannot be saved here."}</p> : null}
      {changedUnderDraft && !recoveryLost ? (
        <p role="status" className="px-4 py-2 text-warn">
          This file changed since you started editing; Discard to see it, or Save to
          overwrite it.
        </p>
      ) : null}
      {notText ? null : (
        <textarea
          aria-label={`Edit ${path}`}
          className="min-h-64 resize-y bg-panel px-4 py-3 font-mono text-[12.5px] leading-[1.6] text-text focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-accent"
          value={text}
          readOnly={readOnly || recoveryLost}
          disabled={file.isPending || busy}
          onChange={(event) => {
            if (draft === null) setDraftBase(file.data ?? "");
            setDraft(event.target.value);
          }}
        />
      )}
    </section>
  );
}

/** Replaces one passage in every selected task's instruction at once. */
function BulkInstructionBar({
  benchmarkId,
  devUserId,
  tasks,
  onOpen,
}: {
  readonly benchmarkId: string;
  readonly devUserId: string;
  readonly tasks: readonly PromptTask[];
  readonly onOpen: (path: string) => void;
}) {
  const queryClient = useQueryClient();
  const [expanded, setExpanded] = useState(false);
  const [text, setText] = useState("");
  const [replacement, setReplacement] = useState("");
  const apply = useMutation({
    mutationFn: () =>
      editInstructions(benchmarkId, {
        op: "replace",
        taskIds: tasks.map((task) => task.taskId),
        old: text,
        new: replacement,
      }),
    onSuccess: () =>
      queryClient.invalidateQueries({
        queryKey: [...promptWorkspaceKeys.listing(devUserId, benchmarkId)],
      }),
  });
  const names = new Map(tasks.map((task) => [task.taskId, task.name]));
  return (
    <section aria-label="Bulk instruction edit" className={PANEL}>
      <h3>
        <button
          type="button"
          className="text-faint hover:text-text"
          aria-expanded={expanded}
          onClick={/** Opens or folds the bulk edit form; typed text is kept. */ () => setExpanded(!expanded)}
        >
          <span aria-hidden className="mr-1.5">
            {expanded ? "▾" : "▸"}
          </span>
          Edit selected instructions · {tasks.length}
        </button>
      </h3>
      {expanded ? (
        <div className="paper mt-2 rounded-xl border p-3">
          <fieldset className="flex flex-wrap items-end gap-3" disabled={apply.isPending}>
            <label className="flex min-w-64 flex-1 flex-col gap-1">
              Replace this text
              <textarea
                className={BULK_FIELD}
                value={text}
                onChange={/** Keeps the text to replace. */ (event) => setText(event.target.value)}
              />
            </label>
            <label className="flex min-w-64 flex-1 flex-col gap-1">
              With
              <textarea
                className={BULK_FIELD}
                value={replacement}
                onChange={/** Keeps the replacement text. */ (event) => setReplacement(event.target.value)}
              />
            </label>
            <button
              type="button"
              className={BUTTON}
              disabled={tasks.length === 0 || !text}
              onClick={/** Applies the replace to every selected task. */ () => apply.mutate()}
            >
              Apply to {tasks.length} task{tasks.length === 1 ? "" : "s"}
            </button>
          </fieldset>
          {apply.error ? (
            <p role="alert" className="mt-2 text-err">
              {apply.error.message}
            </p>
          ) : null}
          {apply.data ? <BulkOutcome outcomes={apply.data} names={names} onOpen={onOpen} /> : null}
        </div>
      ) : null}
    </section>
  );
}

/** A bulk edit's text box: white paper, ink text and a visible focus ring, as in the editors. */
const BULK_FIELD =
  "min-h-16 rounded border bg-panel px-3 py-2 font-mono text-[12.5px] leading-[1.6] text-text focus-visible:outline-2 focus-visible:outline-accent";

/** What the last bulk edit did: the tasks edited and those left alone, with why. */
function BulkOutcome({
  outcomes,
  names,
  onOpen,
}: {
  readonly outcomes: readonly InstructionOutcome[];
  readonly names: ReadonlyMap<string, string>;
  readonly onOpen: (path: string) => void;
}) {
  const edited = outcomes.filter((item) => item.reason === null);
  const left = outcomes.filter((item) => item.reason !== null);
  /** One task's line in the outcome. */
  const row = (item: InstructionOutcome) => (
    <li key={item.taskId} className="flex gap-2">
      <button type="button" className="text-accent underline-offset-2 hover:underline" onClick={() => onOpen(item.path)}>
        {names.get(item.taskId) ?? item.path}
      </button>
      {item.reason ? <span className="text-faint">{item.reason}</span> : null}
    </li>
  );
  return (
    <section aria-label="Bulk edit outcome" className="mt-3 grid gap-2 sm:grid-cols-2">
      <div>
        <h4 className="text-ok">Edited {edited.length}</h4>
        <ul>{edited.map(row)}</ul>
      </div>
      <div>
        <h4 className="text-warn">Left as they were {left.length}</h4>
        <ul>{left.map(row)}</ul>
      </div>
    </section>
  );
}

/** Picks the tasks and launches committed against edited prompts as one comparison. */
function RunEdits({
  benchmarkId,
  devUserId,
  listing,
  onLaunched,
}: {
  readonly benchmarkId: string;
  readonly devUserId: string;
  readonly listing: PromptListing;
  readonly onLaunched: (groups: readonly RunGroup[]) => void;
}) {
  const [excluded, setExcluded] = useState<ReadonlySet<string>>(new Set());
  const included = listing.tasks.filter((task) => !excluded.has(task.taskId));
  const drafted = included.filter((task) => task.draftId && task.revisionId);
  const skillsEdited = listing.skills.some((skill) => skill.files.some((file) => file.edited));
  const ready = included.length > 0 && (drafted.length > 0 || skillsEdited);
  // What the built arms ran from: an edit made after building makes them stale.
  const editsKey = JSON.stringify([
    // A newer import changes the committed bytes even when no edit changed.
    listing.commit,
    listing.skills.flatMap((skill) => skill.files.map((file) => [file.path, file.digest])),
    drafted.map((task) => [task.taskId, task.revisionId]),
  ]);
  const [builtKey, setBuiltKey] = useState<string | null>(null);
  const overlays = useMutation({
    mutationFn: () => buildPromptOverlays(benchmarkId),
    onSuccess: () => setBuiltKey(editsKey),
  });
  const stale = overlays.data !== undefined && builtKey !== editsKey;
  const arms: PromptArms | null = overlays.data && !stale
    ? {
        committedOverlayId: overlays.data.committedOverlayId,
        editedOverlayId: overlays.data.editedOverlayId,
        taskDrafts: Object.fromEntries(
          drafted.map((task) => [
            task.taskId,
            { draftId: task.draftId!, expectedRevisionId: task.revisionId! },
          ]),
        ),
      }
    : null;
  const widened = drafted.map((task) => ({
    ...task,
    otherChanges: task.otherChanges.filter((path) => !task.instructionPaths.includes(`${task.folder}/${path}`)),
  })).filter((task) => task.otherChanges.length > 0);
  return (
    <section aria-label="Run the edits" className={PANEL}>
      <div className="flex flex-wrap items-center gap-3">
        <button
          type="button"
          className={BUTTON}
          disabled={!ready || overlays.isPending}
          onClick={() => overlays.mutate()}
        >
          Run edited against committed
        </button>
        <span className="text-faint">
          {ready
            ? `Edited prompts: ${drafted.length} instruction${drafted.length === 1 ? "" : "s"}${skillsEdited ? " and skill files" : ""}. Committed prompts: the repository as imported.`
            : included.length === 0
              ? "Include at least one task."
              : "Edit a skill file or an instruction first."}
        </span>
      </div>
      <fieldset className="mt-2 flex flex-wrap gap-x-4 gap-y-1" disabled={overlays.isPending}>
        <legend className="text-faint">
          Tasks in this run · {included.length} of {listing.tasks.length}
        </legend>
        {listing.tasks.map((task) => (
          <label key={task.taskId} className="flex items-center gap-1">
            <input
              type="checkbox"
              aria-label={`Run ${task.name}`}
              checked={!excluded.has(task.taskId)}
              onChange={() =>
                setExcluded((ids) => {
                  const next = new Set(ids);
                  if (!next.delete(task.taskId)) next.add(task.taskId);
                  return next;
                })
              }
            />
            {task.name}
          </label>
        ))}
      </fieldset>
      {overlays.error ? (
        <p role="alert" className="mt-2 text-err">
          {overlays.error.message}
        </p>
      ) : null}
      {widened.length > 0 ? (
        <ul className="mt-2 text-warn">
          {widened.map((task) => (
            <li key={task.taskId}>
              {task.name} also changes {task.otherChanges.join(", ")}
            </li>
          ))}
        </ul>
      ) : null}
      {stale ? (
        <p role="status" className="mt-2 text-warn">
          Edits changed since the arms were built; press Run again to launch them.
        </p>
      ) : null}
      {arms ? (
        <div className="mt-3">
          <BenchmarkRunLauncher
            source={customBenchmarkSource(benchmarkId)}
            devUserId={devUserId}
            taskSelection={
              excluded.size === 0
                ? { mode: "all" }
                : { mode: "subset", taskIds: included.map((task) => task.taskId) }
            }
            selectedTaskCount={included.length}
            totalTaskCount={listing.tasks.length}
            promptArms={arms}
            onLaunched={onLaunched}
          />
        </div>
      ) : null}
    </section>
  );
}

/** A path's parent folder, "" at the top. */
function parentOf(path: string): string {
  const slash = path.lastIndexOf("/");
  return slash < 0 ? "" : path.slice(0, slash);
}

/** Every ancestor folder of *path*, nearest last. */
function ancestorsOf(path: string): string[] {
  const parts = path.split("/");
  return parts.slice(1).map((_, index) => parts.slice(0, index + 1).join("/"));
}

/** Edits whose file the listing no longer shows; each still reaches a pull until discarded. */
function UnlistedEdits({
  benchmarkId,
  devUserId,
  files,
  readOnly,
  onOpen,
  openable,
}: {
  readonly benchmarkId: string;
  readonly devUserId: string;
  readonly files: readonly PromptFile[];
  readonly readOnly: boolean;
  readonly onOpen: (path: string) => void;
  readonly openable: ReadonlySet<string>;
}) {
  const queryClient = useQueryClient();
  const discard = useMutation({
    mutationFn: (path: string) => discardPromptFile(benchmarkId, path),
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: promptWorkspaceKeys.listing(devUserId, benchmarkId) }),
  });
  return (
    <section
      aria-label="Edits not in this listing"
      className="border-t border-border-soft px-4 py-3 text-[13px]"
    >
      <p className="text-faint">
        These edits are for files this listing no longer shows. They still go into a pull
        request until you discard them.
      </p>
      <ul className="mt-2 grid gap-1">
        {files.map((file) => (
          <li key={file.path} className="flex items-center gap-2">
            <span className="min-w-0 flex-1 truncate" title={file.path}>
              {file.path}
            </span>
            <span className={file.changedUpstream ? "text-warn" : "text-faint"}>
              {file.changedUpstream ? "gone or changed in the repository" : "not picked"}
            </span>
            {openable.has(file.path) ? (
              <button
                type="button"
                className={BUTTON}
                aria-label={`Open ${file.path}`}
                onClick={() => onOpen(file.path)}
              >
                Open
              </button>
            ) : null}
            {readOnly ? null : (
              <button
                type="button"
                className={BUTTON}
                aria-label={`Discard ${file.path}`}
                disabled={discard.isPending}
                onClick={() => discard.mutate(file.path)}
              >
                Discard
              </button>
            )}
          </li>
        ))}
      </ul>
      {discard.error ? (
        <p role="alert" className="mt-2 text-err">
          {discard.error.message}
        </p>
      ) : null}
    </section>
  );
}

/** The repository tree, to pick the skill folders and files this benchmark edits. */
function PromptPicker({
  benchmarkId,
  devUserId,
  listing,
  onClose,
}: {
  readonly benchmarkId: string;
  readonly devUserId: string;
  readonly listing: PromptListing;
  readonly onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const tree = usePromptTree(devUserId, benchmarkId);
  // The configured roots, not their expansion, so a parent folder or glob stays one pick.
  const current = [...listing.roots.skills, ...listing.roots.files];
  const [checked, setChecked] = useState<ReadonlySet<string>>(() => new Set(current));
  const [open, setOpen] = useState<ReadonlySet<string>>(() => new Set(current.flatMap(ancestorsOf)));
  const [filter, setFilter] = useState("");
  /** Refetches prompt listings and any open refinement view after picks change. */
  const refresh = () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: promptWorkspaceKeys.listing(devUserId, benchmarkId) }),
      queryClient.invalidateQueries({ queryKey: ["refinement-targets", benchmarkId] }),
    ]);
  const kinds = new Map((tree.data?.entries ?? []).map((entry) => [entry.path, entry.kind]));
  const save = useMutation({
    mutationFn: () => {
      const paths = [...checked].sort();
      return savePromptPicks(benchmarkId, {
        skills: paths.filter((path) => kinds.get(path) === "folder"),
        files: paths.filter((path) => kinds.get(path) !== "folder"),
      });
    },
    onSuccess: async () => {
      await refresh();
      onClose();
    },
  });
  const reset = useMutation({
    mutationFn: () => clearPromptPicks(benchmarkId),
    onSuccess: async () => {
      await refresh();
      onClose();
    },
  });
  // Either request in flight holds both, so the last one sent is the one kept.
  const busy = save.isPending || reset.isPending;
  const entries = tree.data?.entries ?? [];
  const needle = filter.trim().toLowerCase();
  const shown = needle
    ? entries.filter((entry) => entry.path.toLowerCase().includes(needle)).slice(0, 300)
    : entries.filter((entry) => ancestorsOf(entry.path).every((folder) => open.has(folder)));
  /** *set* with *path* added, or removed when present. */
  const toggle = (set: ReadonlySet<string>, path: string) => {
    const next = new Set(set);
    if (!next.delete(path)) next.add(path);
    return next;
  };
  // Configured globs have no row in the tree, so they are listed to be unticked.
  const patterns = tree.data ? current.filter((path) => !kinds.has(path)) : [];
  return (
    <section aria-label="Pick prompts" className={PANEL}>
      <p className="mb-2 text-faint">
        Tick a skill folder (one holding SKILL.md, or a folder of them) or a file. Your picks
        replace ge.toml for this benchmark.
      </p>
      <div className="mb-2 flex flex-wrap items-center gap-2">
        <input
          type="search"
          aria-label="Filter paths"
          placeholder="filter paths"
          className="min-w-64 flex-1 rounded border border-border-soft bg-bg px-2 py-1"
          value={filter}
          onChange={(event) => setFilter(event.target.value)}
        />
        <button
          type="button"
          className={BUTTON}
          disabled={busy || !tree.data}
          onClick={() => save.mutate()}
        >
          Save picks
        </button>
        {listing.picked ? (
          <button type="button" className={BUTTON} disabled={busy} onClick={() => reset.mutate()}>
            Use ge.toml
          </button>
        ) : null}
        <button type="button" className={BUTTON} onClick={onClose}>
          Cancel
        </button>
      </div>
      {tree.isPending ? <p className="text-faint">loading…</p> : null}
      {tree.error ?? save.error ?? reset.error ? (
        <p role="alert" className="text-err">
          {(tree.error ?? save.error ?? reset.error)?.message}
        </p>
      ) : null}
      {patterns.length > 0 ? (
        <ul aria-label="Configured patterns" className="mb-2">
          {patterns.map((pattern) => (
            <li key={pattern} className="flex items-center gap-2 py-0.5">
              <span className="w-4" />
              <input
                type="checkbox"
                aria-label={pattern}
                checked={checked.has(pattern)}
                onChange={() => setChecked((paths) => toggle(paths, pattern))}
              />
              <span>{pattern}</span>
              <span className="text-faint">pattern</span>
            </li>
          ))}
        </ul>
      ) : null}
      <ul className="max-h-96 overflow-auto">
        {shown.map((entry) => (
          <li
            key={entry.path}
            className="flex items-center gap-2 py-0.5"
            style={needle ? undefined : { paddingLeft: `${ancestorsOf(entry.path).length}rem` }}
          >
            {entry.kind === "folder" && !needle ? (
              <button
                type="button"
                className="w-4 text-faint"
                aria-label={`${open.has(entry.path) ? "Close" : "Open"} ${entry.path}`}
                onClick={() => setOpen((folders) => toggle(folders, entry.path))}
              >
                {open.has(entry.path) ? "▾" : "▸"}
              </button>
            ) : (
              <span className="w-4" />
            )}
            <input
              type="checkbox"
              aria-label={entry.path}
              checked={checked.has(entry.path)}
              onChange={() => setChecked((paths) => toggle(paths, entry.path))}
            />
            <span className="truncate" title={entry.path}>
              {needle ? entry.path : entry.path.slice(parentOf(entry.path).length + (parentOf(entry.path) ? 1 : 0))}
              {entry.kind === "folder" ? "/" : ""}
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
}

/** Sends the owner to GitHub's sign-in; the callback pushes the edits as one commit. */
function PullRequestButton({
  benchmarkId,
  listing,
  unsaved,
}: {
  readonly benchmarkId: string;
  readonly listing: PromptListing;
  /** An open editor holds text the push would leave behind (and the redirect would drop). */
  readonly unsaved: boolean;
}) {
  const start = useMutation({
    mutationFn: () => startPullRequest(benchmarkId),
    onSuccess: (url) => window.location.assign(url),
  });
  const pull = listing.pullRequest;
  return (
    <span className="flex items-center gap-2">
      {pull ? (
        <a href={pull.url} target="_blank" rel="noreferrer" className="underline">
          #{pull.number}
        </a>
      ) : null}
      <button
        type="button"
        className={BUTTON}
        disabled={start.isPending || unsaved}
        title="Commits every edited skill, template and instruction under your GitHub account: to the open pull request, or a new one"
        onClick={() => start.mutate()}
      >
        {/* A merged or closed pull gets a new one on the next push, so no number here. */}
        {pull ? "Push edits to GitHub" : "Open pull request"}
      </button>
      {unsaved ? <span className="text-warn">Save or discard unsaved edits first.</span> : null}
      {start.error ? (
        <span role="alert" className="text-err">
          {start.error.message}
        </span>
      ) : null}
    </span>
  );
}
