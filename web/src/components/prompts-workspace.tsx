"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState } from "react";

import { BenchmarkRunLauncher, type PromptArms } from "@/app/(app)/runs/benchmark-run-launcher";
import {
  buildPromptOverlays,
  clearPromptPicks,
  discardPromptFile,
  editInstructions,
  PromptFileNotText,
  savePromptFile,
  savePromptPicks,
  savePromptView,
  startPullRequest,
  type InstructionOutcome,
  type PromptFile,
  type PromptListing,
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

const PANEL = "border-b border-border-soft p-4 text-[13px]";

/** A view as one comparable string, to tell a change from the saved state. */
const viewKey = (view: PromptView) => JSON.stringify([view.openPaths, view.selectedTaskIds]);

/** Saves the caller's ticks in order: one PUT in flight, then only the latest state, so
 * quick clicks cannot land out of order. Reports the last failure until a save succeeds. */
function useViewSaver(benchmarkId: string, devUserId: string) {
  const queryClient = useQueryClient();
  const pending = useRef<PromptView | null>(null);
  const inFlight = useRef(false);
  const mounted = useRef(true);
  const saved = useRef<PromptView | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [acknowledged, setAcknowledged] = useState<string | null>(null);
  /** Retain the last reconciled view when the workspace later unmounts. */
  const rebase = useCallback((view: PromptView) => {
    if (!inFlight.current) saved.current = view;
  }, []);
  /** Puts *view* in the cached listing, which the next visit seeds from before its fetch. */
  const cache = useCallback(
    (view: PromptView) =>
      queryClient.setQueryData<PromptListing>(
        promptWorkspaceKeys.listing(devUserId, benchmarkId),
        (listing) => listing && { ...listing, view: { ...view, saved: true } },
      ),
    [benchmarkId, devUserId, queryClient],
  );
  useEffect(() => {
    mounted.current = true;
    // Written on leaving, not per save: a cache write mid-visit counts as this visit's
    // fetch and would prune against the cached listing.
    return () => {
      mounted.current = false;
      if (saved.current) cache(saved.current);
    };
  }, [cache]);
  const save = useCallback(
    (view: PromptView) => {
      pending.current = view;
      if (inFlight.current) return;
      inFlight.current = true;
      setSaving(true);
      void (async () => {
        try {
          for (let next = pending.current; next !== null; next = pending.current) {
            pending.current = null;
            try {
              await savePromptView(benchmarkId, next);
              setFailure(null);
              saved.current = next;
              setAcknowledged(viewKey(next));
              if (!mounted.current) cache(next);
              void queryClient.invalidateQueries({ queryKey: ["refinement-targets", benchmarkId] });
              void queryClient.invalidateQueries({ queryKey: ["task-qa", devUserId] });
            } catch (error) {
              setFailure(error instanceof Error ? error.message : String(error));
            }
          }
        } finally {
          inFlight.current = false;
          setSaving(false);
        }
      })();
    },
    [benchmarkId, cache, devUserId, queryClient],
  );
  return { save, failure, saving, acknowledged, rebase };
}

/** Every path the listing lets an editor open: skill files, templates and instructions. */
function openablePaths(listing: PromptListing): Set<string> {
  return new Set([
    ...listing.skills.flatMap((skill) => skill.files.map((file) => file.path)),
    ...listing.files.map((file) => file.path),
    ...listing.tasks.flatMap((task) => task.instructionPaths),
  ]);
}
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
  // The caller's ticks, kept in the database per benchmark, so they come back on any
  // browser or port. Seeded from the first listing on screen (cached or fresh).
  const [open, setOpen] = useState<readonly string[]>([]);
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  /** The server's copy as last seen, so seeding alone never sends a save. */
  const [baseline, setBaseline] = useState<string | null>(null);
  /** The user ticked something this visit, so a later listing must not replace it. */
  const [touched, setTouched] = useState(false);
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
  const locallySaved = currentKey === baseline || currentKey === viewSaver.acknowledged;
  const [fetching, setFetching] = useState(listing.isFetching);
  const [protectFetch, setProtectFetch] = useState(false);
  if (listing.isFetching !== fetching) {
    setFetching(listing.isFetching);
    // Protection ends with this response, since a later fast fetch can finish before
    // React renders its fetching state and would otherwise inherit the old protection.
    if (listing.isFetching) setProtectFetch(!locallySaved || viewSaver.saving);
    else setProtectFetch(false);
  }
  if (baseline !== null && currentKey === viewSaver.acknowledged && baseline !== currentKey) setBaseline(currentKey);
  if (listing.data && baseline === null) {
    setBaseline(viewKey(listing.data.view));
    setOpen(listing.data.view.openPaths);
    setSelected(new Set(listing.data.view.selectedTaskIds));
  }
  // Each fetched listing reconciles saved ticks; local changes made during its fetch win.
  const [reconciled, setReconciled] = useState<PromptListing | null>(null);
  // Not while fetching: the last visit's saver can write the cache first, which already
  // counts as fetched after mount.
  if (baseline !== null && listing.isSuccess && listing.isFetchedAfterMount && !listing.isFetching && reconciled !== listing.data) {
    const fresh = listing.data;
    const listed = openablePaths(fresh);
    const tasks = new Set(fresh.tasks.map((task) => task.taskId));
    const reseed = !protectFetch && !viewSaver.saving && locallySaved && (reconciled !== null || !touched) ? fresh.view : null;
    setReconciled(fresh);
    if (reseed) setBaseline(viewKey(fresh.view));
    setOpen(
      /** Keep only listed permission ticks; dirty editors remain mounted independently. */
      (paths) => {
        const base = reseed ? reseed.openPaths : paths;
        return base.filter((path) => listed.has(path));
      },
    );
    setSelected((ids) => new Set([...(reseed ? reseed.selectedTaskIds : ids)].filter((id) => tasks.has(id))));
  }
  const lastSent = useRef<string | null>(null);
  useEffect(() => {
    if (currentKey === baseline) rebaseView({ openPaths: open, selectedTaskIds: [...selected] });
  }, [baseline, currentKey, open, rebaseView, selected]);
  useEffect(
    /** Saves the ticks whenever they differ from what the server last had. */
    () => {
      if (baseline === null) return;
      const view: PromptView = { openPaths: open, selectedTaskIds: [...selected] };
      const key = viewKey(view);
      if (key === baseline && !viewSaver.saving) { lastSent.current = key; return; }
      if (key === (lastSent.current ?? baseline)) return;
      lastSent.current = key;
      saveView(view);
    },
    [baseline, open, saveView, selected, viewSaver.saving],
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
  const editorPaths = [...new Set([...open, ...dirty])];
  /** Protect checkbox intent from a listing request already in flight. */
  function touchView() {
    setTouched(true);
    if (listing.isFetching) setProtectFetch(true);
  }
  /** Opens or closes an editor for *path*; one holding unsaved text stays open. */
  const toggleOpen = (path: string) => {
    if (dirty.has(path)) return;
    touchView();
    setOpen((paths) => (paths.includes(path) ? paths.filter((p) => p !== path) : [...paths, path]));
  };
  /** Adds or removes a task from the bulk edit's selection. */
  const toggleSelected = (taskId: string) => {
    touchView();
    setSelected((ids) => {
      const next = new Set(ids);
      if (!next.delete(taskId)) next.add(taskId);
      return next;
    });
  };
  /** Ticks every listed task for the bulk edit, or clears them all. */
  const selectAllTasks = (ticked: boolean) => {
    touchView();
    setSelected(new Set(ticked ? (listing.data?.tasks ?? []).map(/** The task's id. */ (task) => task.taskId) : []));
  };

  return (
    <div>
      <AnalysisRecommendations />
      {failed}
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
      {picking && !readOnly ? (
        <PromptPicker
          benchmarkId={benchmarkId}
          devUserId={devUserId}
          listing={data}
          onClose={() => setPicking(false)}
        />
      ) : null}
      <div className="grid gap-0 lg:grid-cols-[minmax(16rem,22rem)_1fr]">
        <PromptTree
          listing={data}
          open={open}
          selected={selected}
          onToggleOpen={toggleOpen}
          onToggleSelected={toggleSelected}
          onSelectAll={selectAllTasks}
        />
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
                readOnly={readOnly}
                onClose={() => toggleOpen(path)}
                onDirtyChange={markDirty}
              />
            ))
          )}
        </div>
      </div>
      {data.unlisted.length > 0 ? (
        <UnlistedEdits
          benchmarkId={benchmarkId}
          devUserId={devUserId}
          files={data.unlisted}
          readOnly={readOnly}
        />
      ) : null}
      {readOnly ? null : (
        <>
          <BulkInstructionBar
            benchmarkId={benchmarkId}
            devUserId={devUserId}
            tasks={data.tasks.filter((task) => selected.has(task.taskId))}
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

/** Whether the workspace holds an edit of *path*. */
function isEdited(listing: PromptListing, path: string): boolean {
  const files = [...listing.skills.flatMap((skill) => skill.files), ...listing.files];
  return (
    files.some((file) => file.path === path && file.edited) ||
    listing.tasks.some((task) =>
      (task.path === path && task.edited) ||
      (task.instructionPaths.includes(path) && task.otherChanges.includes(path.slice(task.folder.length + 1))),
    )
  );
}

/** The skill, template and instruction files, each ticked to open its editor. */
function PromptTree({
  listing,
  open,
  selected,
  onToggleOpen,
  onToggleSelected,
  onSelectAll,
}: {
  readonly listing: PromptListing;
  readonly open: readonly string[];
  readonly selected: ReadonlySet<string>;
  readonly onToggleOpen: (path: string) => void;
  readonly onToggleSelected: (taskId: string) => void;
  readonly onSelectAll: (ticked: boolean) => void;
}) {
  const total = listing.tasks.length;
  const ticked = listing.tasks.filter(/** Ticked for the bulk edit. */ (task) => selected.has(task.taskId)).length;
  const some = ticked > 0 && ticked < total;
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
            aria-label={`Select all ${total} task instructions`}
            aria-checked={some ? "mixed" : total > 0 && ticked === total}
            ref={/** Shows the half-tick, which only the DOM property can set. */ (node) => {
              if (node) node.indeterminate = some;
            }}
            checked={total > 0 && ticked === total}
            disabled={total === 0}
            onChange={/** Ticks every listed task, or clears them all. */ (event) => onSelectAll(event.target.checked)}
          />
          <h3 className={cn(RAIL_HEADING, "mb-0 px-0")}>Task instructions · {total}</h3>
        </div>
        {listing.tasks.map((task) => (
          <div key={task.taskId}>
            <div className={railRow(selected.has(task.taskId) || open.includes(task.path))}>
              <input
                type="checkbox"
                className="accent-accent"
                aria-label={`Select ${task.name}`}
                checked={selected.has(task.taskId)}
                onChange={() => onToggleSelected(task.taskId)}
              />
              <span className="min-w-0 flex-1 truncate" title={task.path}>
                {task.name}
              </span>
              {task.edited ? <span className="text-accent">edited</span> : null}
              <button
                type="button"
                className="text-accent underline-offset-2 hover:underline"
                aria-pressed={open.includes(task.path)}
                onClick={() => onToggleOpen(task.path)}
              >
                Open
              </button>
            </div>
            {task.instructionPaths.filter((path) => path !== task.path).map((path) => (
              <div key={path} className={cn(railRow(open.includes(path)), "ml-5")}>
                <span className="min-w-0 flex-1 truncate" title={path}>
                  {path.slice(task.folder.length + 1)}
                </span>
                {isEdited(listing, path) ? <span className="text-accent">edited</span> : null}
                <button
                  type="button"
                  className="text-accent underline-offset-2 hover:underline"
                  aria-label={`Open ${path.slice(task.folder.length + 1)}`}
                  aria-pressed={open.includes(path)}
                  onClick={() => onToggleOpen(path)}
                >
                  Open
                </button>
              </div>
            ))}
          </div>
        ))}
      </section>
    </nav>
  );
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
  onClose,
  onDirtyChange,
}: {
  readonly benchmarkId: string;
  readonly devUserId: string;
  readonly path: string;
  readonly edited: boolean;
  readonly readOnly: boolean;
  readonly onClose: () => void;
  /** Told whether this editor holds unsaved text, so the page can hold a GitHub push. */
  readonly onDirtyChange: (path: string, dirty: boolean) => void;
}) {
  const queryClient = useQueryClient();
  const file = usePromptFile(devUserId, benchmarkId, path);
  const [draft, setDraft] = useState<string | null>(null);
  // The text the draft started from, to tell when the file changed under it.
  const [draftBase, setDraftBase] = useState<string | null>(null);
  /** Refetches the listing and this file after a save or discard. */
  const refresh = () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: promptWorkspaceKeys.listing(devUserId, benchmarkId) }),
      queryClient.invalidateQueries({ queryKey: promptWorkspaceKeys.file(devUserId, benchmarkId, path) }),
    ]);
  const save = useMutation({
    mutationFn: (text: string) => savePromptFile(benchmarkId, path, text),
    onSuccess: async () => {
      await refresh();
      setDraft(null);
    },
  });
  const discard = useMutation({
    mutationFn: () => discardPromptFile(benchmarkId, path),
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
  const notText = file.error instanceof PromptFileNotText;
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
              className={draft !== null && !busy ? PRIMARY_BUTTON : BUTTON}
              aria-label={`Save ${path}`}
              disabled={draft === null || busy}
              onClick={() => save.mutate(text)}
            >
              Save
            </button>
            <button
              type="button"
              className={BUTTON}
              aria-label={`Discard ${path}`}
              disabled={(!edited && draft === null) || busy}
              onClick={() => (edited ? discard.mutate() : setDraft(null))}
            >
              Discard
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
      {changedUnderDraft ? (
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
          readOnly={readOnly}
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
  const widened = drafted.filter((task) => task.otherChanges.length > 0);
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
}: {
  readonly benchmarkId: string;
  readonly devUserId: string;
  readonly files: readonly PromptFile[];
  readonly readOnly: boolean;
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
