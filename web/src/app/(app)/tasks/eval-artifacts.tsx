"use client";

import { skipToken, useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useId, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { EvalArtifactPackOverview } from "@/app/(app)/tasks/eval-artifact-pack-overview";
import { Failure, UNAVAILABLE } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  ARTIFACT_SECTIONS,
  deleteEvalArtifact,
  type DeleteEvalArtifactRequest,
  type EvalArtifactCounts,
  type EvalArtifactFileEntry,
  type EvalArtifactFilters,
  type EvalArtifactManifest,
  type EvalArtifactSection,
  type EvalArtifactSummary,
  evalArtifactPullCommand,
  fetchEvalArtifact,
  fetchEvalArtifactFile,
  fetchEvalArtifacts,
  refinementKeys,
} from "@/data/refinement-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { cn, formatBytes, formatViewerDate, formatViewerTimestamp } from "@/lib/utils";

import { artifactWriteFailure } from "./eval-artifact-write";
import { EvalStateItemsUpload } from "./eval-state-items-upload";
import { EvalStatePackUpload } from "./eval-state-pack-upload";

const SECTION_LABELS: Readonly<Record<EvalArtifactSection, string>> = {
  "eval-plans": "Eval plans",
  edd: "EDD",
  "state-packs": "State packs",
  "eval-builds": "Eval builds",
  "state-items": "State items",
};

const ALL_ARTIFACT_FILTERS: EvalArtifactFilters = { includeSections: ["state-items"] };

/** Selected saved artifact identity from the list or URL. */
export interface SelectedArtifact {
  readonly section: EvalArtifactSection;
  readonly id: string;
}

const NOT_ACCEPTED = "Refinement could not do this. Reload the page and try again.";

/** Human-readable conflict copy for a 409 response from the artifact API proxy. */
function conflictMessage(error: DatasetRequestError): string {
  if (!error.message || error.message === NOT_ACCEPTED) {
    return "This artifact changed or is unavailable. Reload the manifest to view the latest version.";
  }
  return error.message;
}

/** Keep only non-empty filters accepted by the artifact list endpoint. */
function artifactFiltersOf(section: EvalArtifactSection | undefined, q: string): EvalArtifactFilters {
  return {
    ...(section ? { section } : { includeSections: ["state-items"] }),
    ...(q ? { q } : {}),
  };
}

/** Browse, preview, pull or delete saved Eval library artifacts. */
export function EvalArtifacts({
  userId,
  section,
  selected,
  onSectionChange,
  onSelect,
  onDeleted,
}: {
  userId: string;
  section: EvalArtifactSection | undefined;
  selected: SelectedArtifact | undefined;
  onSectionChange: (next: EvalArtifactSection | undefined) => void;
  onSelect: (next: SelectedArtifact | undefined) => void;
  onDeleted: (artifact: SelectedArtifact) => void;
}) {
  const [searchInput, setSearchInput] = useState("");
  const [q, setQ] = useState("");
  const [deleteNotice, setDeleteNotice] = useState<{ section: EvalArtifactSection | undefined; q: string }>();
  if (deleteNotice && (selected || deleteNotice.section !== section || deleteNotice.q !== q)) {
    setDeleteNotice(undefined);
  }
  const filters = artifactFiltersOf(section, q);
  const filtered = Boolean(section || q);
  const list = useInfiniteQuery({
    queryKey: refinementKeys.evalArtifacts(userId, filters),
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam, signal }) => fetchEvalArtifacts(filters, pageParam, signal),
    getNextPageParam: (page) => page.next ?? undefined,
    placeholderData: (previous) => previous,
  });
  // Share the unfiltered list cache and read it independently while filtering.
  const unfiltered = useInfiniteQuery({
    queryKey: refinementKeys.evalArtifacts(userId, ALL_ARTIFACT_FILTERS),
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam, signal }) => fetchEvalArtifacts(ALL_ARTIFACT_FILTERS, pageParam, signal),
    getNextPageParam: (page) => page.next ?? undefined,
    enabled: filtered,
    staleTime: 30_000,
  });
  useLiveSubjects([liveSubject.refinementEvals(userId)], refinementKeys.evalArtifactsAll(userId));
  useMarkContent(queryView(list, { keepsData: true }) === "content");

  /** Commit trimmed search text when pressing Enter or leaving the search box. */
  const commitQ = () => {
    const next = searchInput.trim();
    setSearchInput(next);
    if (next !== q) setQ(next);
  };
  /** Re-read the artifact list from the top. */
  const retryList = () => void list.refetch();
  /** Load or retry the next cursor without discarding loaded pages. */
  const loadMore = () => void list.fetchNextPage({ cancelRefetch: false });

  const pages = list.data?.pages ?? [];
  const items = pages.flatMap((page) => page.items);
  const counts = unfiltered.data?.pages[0]?.counts;
  const status = list.error instanceof DatasetRequestError ? list.error.status : undefined;

  let listBody: ReactNode = null;
  if (!list.data && list.isError) {
    listBody = (
      <Failure
        text={status === 503 ? UNAVAILABLE : "Could not load your saved artifacts."}
        onRetry={retryList}
      />
    );
  } else if (!list.data) {
    listBody = <p role="status" className="font-mono text-[11px] text-faint">Loading saved artifacts…</p>;
  } else {
    listBody = (
      <div className="grid min-w-0 gap-3" aria-busy={list.isPlaceholderData}>
        {list.isPlaceholderData ? (
          <p role="status" className="font-mono text-[11px] text-faint">Updating saved artifacts…</p>
        ) : null}
        {list.isError && !list.isFetchNextPageError ? (
          <Failure text="Could not refresh your saved artifacts." onRetry={retryList} />
        ) : null}
        {items.length > 0 ? (
          <ul aria-label="Saved artifacts" className="surface-card divide-y divide-border-soft px-4">
            {items.map((item) => (
              <ArtifactRow
                key={`${item.section}/${item.id}`}
                item={item}
                active={selected?.section === item.section && selected?.id === item.id}
                onSelect={() => onSelect({ section: item.section, id: item.id })}
              />
            ))}
          </ul>
        ) : (
          <p className="font-mono text-[11px] text-faint">
            {filtered ? "No saved artifacts match." : "No saved artifacts yet."}
          </p>
        )}
        {list.isFetchNextPageError ? (
          <Failure text="Could not load more saved artifacts." onRetry={loadMore} />
        ) : null}
        {list.hasNextPage ? (
          <button
            type="button"
            className="button-secondary justify-self-start"
            disabled={list.isFetching}
            onClick={loadMore}
          >
            Show more
          </button>
        ) : null}
      </div>
    );
  }

  return (
    <div className="grid min-w-0 gap-4">
      <div className="grid min-w-0 gap-2">
        <div role="search" aria-label="Saved artifact filters" className="grid min-w-0 gap-2 sm:max-w-md">
          <label className="grid min-w-0 gap-1">
            <span className="font-mono text-[10.5px] text-faint">Search</span>
            <input
              type="search"
              aria-label="Search saved artifacts"
              className="input w-full min-w-0 text-[12px]"
              placeholder="Name, description or ID"
              value={searchInput}
              onChange={(event) => setSearchInput(event.target.value)}
              onBlur={commitQ}
              onKeyDown={(event) => {
                if (event.key === "Enter") commitQ();
              }}
            />
          </label>
        </div>
        <SectionPills section={section} counts={counts} onChange={onSectionChange} />
      </div>
      {deleteNotice ? <p role="status" className="text-xs text-ok">Artifact deleted.</p> : null}
      {section === undefined || section === "state-packs" ? (
        <EvalStatePackUpload key={`pack-${userId}`} userId={userId} onSaved={onSelect} />
      ) : null}
      {section === undefined || section === "state-items" ? (
        <EvalStateItemsUpload key={`items-${userId}`} userId={userId} onSaved={onSelect} />
      ) : null}
      {selected ? (
        <ArtifactDetail
          key={`${selected.section}/${selected.id}`}
          userId={userId}
          selected={selected}
          onClose={() => onSelect(undefined)}
          onDeleted={/** Report success at list level so it remains visible after closing the detail. */ () => {
            setDeleteNotice({ section, q });
            onDeleted(selected);
          }}
        />
      ) : null}
      {listBody}
    </div>
  );
}

/** Section filter pills displaying counts for All and each saved artifact section. */
function SectionPills({
  section,
  counts,
  onChange,
}: {
  section: EvalArtifactSection | undefined;
  counts: EvalArtifactCounts | undefined;
  onChange: (next: EvalArtifactSection | undefined) => void;
}) {
  const pillClass =
    "flex min-w-0 items-baseline gap-1.5 rounded-full border px-3 py-1 text-[11.5px] font-medium";
  const activeClass = "border-accent bg-accent-dim text-accent";
  const idleClass = "border-border bg-panel text-muted hover:border-accent/50 hover:text-text";
  const legacyListScope = counts !== undefined && counts["state-items"] === undefined;
  return (
    <div role="group" aria-label="Artifact sections" className="flex min-w-0 flex-wrap gap-2">
      <button
        type="button"
        aria-pressed={section === undefined}
        className={cn(pillClass, section === undefined ? activeClass : idleClass)}
        onClick={() => onChange(undefined)}
      >
        <span>{legacyListScope ? "All (legacy)" : "All"}</span>
        {counts !== undefined ? <span className="font-mono text-[10.5px] text-faint">{counts.total}</span> : null}
      </button>
      {ARTIFACT_SECTIONS.map((key) => {
        const count = counts?.[key];
        return (
          <button
            key={key}
            type="button"
            aria-pressed={section === key}
            className={cn(pillClass, section === key ? activeClass : idleClass)}
            onClick={() => onChange(key)}
          >
            <span>{SECTION_LABELS[key]}</span>
            {count !== undefined ? <span className="font-mono text-[10.5px] text-faint">{count}</span> : null}
          </button>
        );
      })}
    </div>
  );
}

/** One row in the saved artifacts list opening its manifest detail. */
function ArtifactRow({
  item,
  active,
  onSelect,
}: {
  item: EvalArtifactSummary;
  active: boolean;
  onSelect: () => void;
}) {
  return (
    <li className="grid min-w-0 gap-1 py-3">
      <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
        <button
          type="button"
          aria-pressed={active}
          className={cn(
            "min-w-0 break-words text-left text-[13px] font-medium hover:text-accent",
            active ? "text-accent" : "text-text",
          )}
          onClick={onSelect}
        >
          {item.name}
        </button>
        <Chip tone={active ? "accent" : "neutral"}>{SECTION_LABELS[item.section]}</Chip>
      </div>
      {item.description ? (
        <p className="min-w-0 break-words text-[12px] text-muted">{item.description}</p>
      ) : null}
      <div className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1 font-mono text-[10.5px] text-faint">
        <span className="break-all">{item.id}</span>
        <span>
          {item.fileCount} {item.fileCount === 1 ? "file" : "files"}
        </span>
        <span>{formatBytes(item.totalBytes)}</span>
        {item.updatedAt ? <span>{formatViewerDate(item.updatedAt)}</span> : null}
      </div>
    </li>
  );
}

/** Fetch and render the selected artifact's validated manifest. */
function ArtifactDetail({
  userId,
  selected,
  onClose,
  onDeleted,
}: {
  userId: string;
  selected: SelectedArtifact;
  onClose: () => void;
  onDeleted: () => void;
}) {
  const manifest = useQuery({
    queryKey: refinementKeys.evalArtifact(userId, selected.section, selected.id),
    queryFn: ({ signal }) => fetchEvalArtifact(selected.section, selected.id, signal),
    retry: false,
  });
  /** Re-read the manifest and return its latest revision when the refetch succeeds. */
  const reload = async (): Promise<string | undefined> => {
    const result = await manifest.refetch();
    return result.isSuccess ? result.data.revision : undefined;
  };

  if (manifest.isPending) {
    return (
      <section aria-label="Artifact detail" className="surface-card min-w-0 p-4">
        <p role="status" className="font-mono text-[11px] text-faint">Loading artifact manifest…</p>
      </section>
    );
  }
  if (!manifest.data && manifest.isError) {
    const error = manifest.error;
    const status = error instanceof DatasetRequestError ? error.status : undefined;
    let message = "Could not load this artifact.";
    if (status === 404) message = "Eval artifact not found.";
    else if (status === 409 && error instanceof DatasetRequestError) message = conflictMessage(error);
    else if (status === 503) message = UNAVAILABLE;
    return (
      <section aria-label="Artifact detail" className="surface-card grid min-w-0 gap-3 p-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="min-w-0 break-all font-mono text-[11.5px] text-muted">
            {selected.section}/{selected.id}
          </p>
          <button type="button" className="button-secondary" onClick={onClose}>
            Close
          </button>
        </div>
        <Failure text={message} onRetry={() => void reload()} />
      </section>
    );
  }
  if (!manifest.data) return null;

  return (
    <ManifestBody
      userId={userId}
      manifest={manifest.data}
      isRefetching={manifest.isFetching}
      refreshFailed={manifest.isError}
      onReload={reload}
      onClose={onClose}
      onDeleted={onDeleted}
    />
  );
}

/** Manifest metadata, revision-pinned pull command, separate file tables, and inline preview. */
function ManifestBody({
  userId,
  manifest,
  isRefetching,
  refreshFailed,
  onReload,
  onClose,
  onDeleted,
}: {
  userId: string;
  manifest: EvalArtifactManifest;
  isRefetching: boolean;
  refreshFailed: boolean;
  onReload: () => Promise<string | undefined>;
  onClose: () => void;
  onDeleted: () => void;
}) {
  const [selectedPath, setSelectedPath] = useState<string | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const allEntries = [...manifest.files, ...manifest.scenarioFiles];
  const activePath = selectedPath && allEntries.some((entry) => entry.path === selectedPath)
    ? selectedPath
    : null;
  const activeEntry = activePath ? allEntries.find((entry) => entry.path === activePath) : undefined;
  const pullCommand = evalArtifactPullCommand(manifest.section, manifest.id, manifest.revision);
  const copyKey = `${manifest.section}/${manifest.id}@${manifest.revision}`;

  /** Copy the pinned pull command; the command remains selectable if clipboard access fails. */
  async function copyCommand() {
    setCopiedKey(null);
    try {
      await navigator.clipboard.writeText(pullCommand);
      setCopiedKey(copyKey);
    } catch {
      // Clipboard may be unavailable; the code element remains selectable.
    }
  }

  return (
    <section aria-label="Artifact detail" className="surface-card grid min-w-0 gap-4 p-4">
      <div className="flex min-w-0 flex-wrap items-start justify-between gap-2">
        <div className="grid min-w-0 gap-1">
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <h2 className="min-w-0 break-words text-[15px] font-semibold text-text">{manifest.name}</h2>
            <Chip tone="accent">{SECTION_LABELS[manifest.section]}</Chip>
          </div>
          {manifest.description ? (
            <p className="min-w-0 break-words text-[12.5px] text-muted">{manifest.description}</p>
          ) : null}
        </div>
        <div className="flex flex-wrap gap-2">
          <DeleteArtifactAction userId={userId} manifest={manifest} onReload={onReload} onDeleted={onDeleted} />
          <button type="button" className="button-secondary shrink-0" onClick={onClose}>
            Close
          </button>
        </div>
      </div>
      {refreshFailed ? (
        <Failure text="Could not refresh this artifact." onRetry={() => void onReload()} />
      ) : null}

      <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-[12px] sm:grid-cols-3 lg:grid-cols-5">
        <MetaField label="Section" value={manifest.section} mono />
        <MetaField label="ID" value={manifest.id} mono />
        <MetaField label="Files" value={String(manifest.fileCount)} mono />
        <MetaField label="Size" value={formatBytes(manifest.totalBytes)} mono />
        <MetaField
          label="Updated"
          value={manifest.updatedAt ? formatViewerTimestamp(manifest.updatedAt) : "—"}
          mono
        />
        <div className="col-span-2 grid min-w-0 gap-0.5 sm:col-span-3 lg:col-span-5">
          <dt className="font-mono text-[10.5px] uppercase tracking-[0.06em] text-faint">Revision</dt>
          <dd className="min-w-0 break-all font-mono text-[11.5px] text-text">{manifest.revision}</dd>
        </div>
      </dl>

      {manifest.section === "state-packs" ? <EvalArtifactPackOverview manifest={manifest} /> : null}
      {manifest.section === "state-items" ? (
        <div className="flex min-w-0 flex-wrap items-center gap-1.5" aria-label="State items summary">
          {manifest.privacy.redacted === true ? <Chip tone="ok">Redacted</Chip> : null}
          {manifest.source.kind === "manual_upload" ? <Chip tone="neutral">Manual upload</Chip> : null}
          <Chip tone="accent">Browse & pull only</Chip>
        </div>
      ) : null}

      <div className="flex min-w-0 flex-wrap items-center gap-2 rounded-lg border border-border-soft bg-elev px-3 py-2">
        <code className="min-w-0 flex-1 break-all font-mono text-[11.5px] text-text">{pullCommand}</code>
        <button type="button" className="button-secondary shrink-0" onClick={() => void copyCommand()}>
          {copiedKey === copyKey ? "Copied" : "Copy command"}
        </button>
      </div>

      <div className="grid min-w-0 gap-4 lg:grid-cols-[minmax(0,320px)_minmax(0,1fr)]">
        <div className="grid min-w-0 content-start gap-3">
          <FileList
            label="Files"
            entries={manifest.files}
            activePath={activePath}
            onSelect={setSelectedPath}
          />
          {manifest.section === "state-packs" ? (
            <FileList
              label="Scenario files"
              entries={manifest.scenarioFiles}
              activePath={activePath}
              onSelect={setSelectedPath}
            />
          ) : null}
        </div>
        <FilePreview
          userId={userId}
          section={manifest.section}
          id={manifest.id}
          revision={manifest.revision}
          entry={activeEntry}
          isReloadingManifest={isRefetching}
          onReloadManifest={onReload}
        />
      </div>
    </section>
  );
}

/** Pin the confirmed manifest and retry an uncertain delete with its original request. */
function DeleteArtifactAction({
  userId,
  manifest,
  onReload,
  onDeleted,
}: {
  userId: string;
  manifest: EvalArtifactManifest;
  onReload: () => Promise<string | undefined>;
  onDeleted: () => void;
}) {
  const queryClient = useQueryClient();
  const dialog = useRef<HTMLDialogElement>(null);
  const submitting = useRef(false);
  const title = useId();
  const description = useId();
  const [confirmation, setConfirmation] = useState<DeleteEvalArtifactRequest>();
  const [reloading, setReloading] = useState(false);
  const [reloadFailed, setReloadFailed] = useState(false);
  const { section, id, revision } = manifest;
  const remove = useMutation({
    mutationFn: /** Delete the revision the owner confirmed. */ (body: DeleteEvalArtifactRequest) =>
      deleteEvalArtifact(section, id, body),
    onSuccess: /** Refresh owner lists even if the selected detail closed while the request was in flight. */ () => {
      queryClient.removeQueries({ queryKey: refinementKeys.evalArtifact(userId, section, id), exact: true });
      // The unfiltered key's empty filter object partially matches every list for this owner.
      void queryClient.invalidateQueries({ queryKey: refinementKeys.evalArtifacts(userId) });
    },
    onSettled: /** Release the submission guard when the request finishes. */ () => { submitting.current = false; },
  });
  const failure = remove.error ? artifactWriteFailure(remove.error) : undefined;
  const busy = remove.isPending || reloading;

  /** Confirm the displayed revision or resume recovery for a prior attempt. */
  function open() {
    setReloadFailed(false);
    if (failure?.recovery) {
      setConfirmation(remove.variables);
    } else {
      remove.reset();
      setConfirmation({ request_id: crypto.randomUUID(), confirm: true, expected_version: revision });
    }
    dialog.current?.showModal();
  }

  /** Close the dialog and clear its active confirmation. */
  function keep() {
    if (submitting.current) return;
    dialog.current?.close();
    setConfirmation(undefined);
  }

  /** Require a fresh confirmation after a successful manifest read. */
  async function reload() {
    setReloading(true);
    setReloadFailed(false);
    const latest = await onReload();
    setReloading(false);
    if (latest) {
      remove.reset();
      keep();
    } else {
      setReloadFailed(true);
    }
  }

  /** Submit or retry the exact revision and request UUID shown in the dialog. */
  function confirm() {
    if (!confirmation || submitting.current) return;
    submitting.current = true;
    remove.mutate(confirmation, {
      onSuccess: /** Close the current detail only while its mutation observer is mounted. */ () => {
        dialog.current?.close();
        onDeleted();
      },
    });
  }

  return (
    <>
      <Button type="button" variant="danger-soft" onClick={/** Open the confirmation for this artifact. */ () => open()}>Delete</Button>
      <dialog
        ref={dialog}
        aria-labelledby={title}
        aria-describedby={description}
        className="m-auto w-[26rem] max-w-[calc(100%_-_2rem)] rounded-2xl border border-border bg-panel p-5 text-text shadow-xl backdrop:bg-scrim"
        onCancel={/** Keep the confirmation in place until its current operation completes. */ (event) => {
          event.preventDefault();
          if (!busy) keep();
        }}
      >
        <h2 id={title} className="text-sm font-semibold">Delete saved artifact?</h2>
        <p id={description} className="my-3 break-all text-xs text-muted">
          <code>{section}/{id}</code>{" · Revision "}
          <code title={confirmation?.expected_version}>{confirmation?.expected_version.slice(0, 12)}…</code>
        </p>
        {failure ? <Failure text={failure.message} /> : null}
        {reloadFailed ? <Failure text="Could not refresh this artifact." /> : null}
        <div className="mt-3 flex flex-wrap justify-end gap-2">
          <Button type="button" variant="ghost" disabled={busy} onClick={keep}>Keep</Button>
          {failure?.recovery === "reload" ? (
            <button type="button" className="button-secondary" disabled={busy} onClick={() => void reload()}>
              {reloading ? "Reloading…" : "Reload manifest"}
            </button>
          ) : null}
          {!failure || failure.recovery === "retry" ? (
            <Button type="button" variant="danger" disabled={busy} onClick={confirm}>
              {remove.isPending ? "Deleting…" : failure ? "Retry delete" : "Delete"}
            </Button>
          ) : null}
        </div>
      </dialog>
    </>
  );
}

/** One labeled metadata value inside the artifact manifest summary grid. */
function MetaField({ label, value, mono = false }: { label: string; value: string; mono?: boolean }) {
  return (
    <div className="grid min-w-0 gap-0.5">
      <dt className="font-mono text-[10.5px] uppercase tracking-[0.06em] text-faint">{label}</dt>
      <dd className={cn("min-w-0 break-all text-text", mono ? "font-mono text-[11.5px]" : "text-[12px]")}>{value}</dd>
    </div>
  );
}

/** A standalone file table for `Files` or a state pack's `Scenario files`. */
function FileList({
  label,
  entries,
  activePath,
  onSelect,
}: {
  label: string;
  entries: readonly EvalArtifactFileEntry[];
  activePath: string | null;
  onSelect: (path: string) => void;
}) {
  return (
    <section aria-label={label} className="min-w-0 overflow-hidden rounded-lg border border-border-soft">
      <h3 className="border-b border-border-soft bg-elev px-3 py-1.5 font-mono text-[10.5px] font-semibold uppercase tracking-[0.06em] text-faint">
        {label}
      </h3>
      {entries.length === 0 ? (
        <p className="px-3 py-2 font-mono text-[11px] text-faint">No files.</p>
      ) : (
        <ul className="divide-y divide-border-soft">
          {entries.map((entry) => {
            const active = entry.path === activePath;
            return (
              <li key={entry.path} className="min-w-0">
                <button
                  type="button"
                  aria-current={active ? "true" : undefined}
                  className={cn(
                    "grid w-full min-w-0 gap-0.5 px-3 py-2 text-left hover:bg-elev",
                    active ? "bg-accent-dim text-accent" : "text-text",
                  )}
                  onClick={() => onSelect(entry.path)}
                >
                  <span className="flex min-w-0 flex-wrap items-center gap-1.5">
                    <span className="min-w-0 break-all font-mono text-[11.5px]">{entry.path}</span>
                    {entry.executable ? <Chip tone="warn">executable</Chip> : null}
                  </span>
                  <span className="font-mono text-[10.5px] text-faint">
                    {formatBytes(entry.bytes)} · {entry.sha256.slice(0, 12)}
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

/** Preview one file from the pinned revision without imposing a frontend character cap. */
function FilePreview({
  userId,
  section,
  id,
  revision,
  entry,
  isReloadingManifest,
  onReloadManifest,
}: {
  userId: string;
  section: EvalArtifactSection;
  id: string;
  revision: string;
  entry: EvalArtifactFileEntry | undefined;
  isReloadingManifest: boolean;
  onReloadManifest: () => Promise<string | undefined>;
}) {
  const preview = useQuery({
    queryKey: refinementKeys.evalArtifactFile(userId, section, id, revision, entry?.path ?? null),
    queryFn: entry ? ({ signal }) => fetchEvalArtifactFile(section, id, revision, entry.path, signal) : skipToken,
    staleTime: Infinity,
    retry: false,
  });

  /** Reload the manifest and re-fetch this preview when the revision stays unchanged. */
  const reloadAndRetry = async () => {
    const nextRevision = await onReloadManifest();
    if (nextRevision === revision) await preview.refetch();
  };

  if (!entry) {
    return (
      <section
        aria-label="Preview"
        className="grid min-w-0 place-items-center rounded-lg border border-border-soft p-6"
      >
        <p className="font-mono text-[11px] text-faint">Select a file to preview.</p>
      </section>
    );
  }

  let body: ReactNode = null;
  if (!preview.data && preview.isError) {
    const error = preview.error;
    const status = error instanceof DatasetRequestError ? error.status : undefined;
    if (status === 409 && error instanceof DatasetRequestError) {
      body = (
        <div role="alert" className="grid min-w-0 justify-items-start gap-2 p-4">
          <p className="text-[12.5px] text-warn">{conflictMessage(error)}</p>
          <button
            type="button"
            className="button-secondary"
            disabled={isReloadingManifest || preview.isFetching}
            onClick={() => void reloadAndRetry()}
          >
            Reload manifest
          </button>
        </div>
      );
    } else if (status === 404) {
      body = (
        <div role="alert" className="grid min-w-0 justify-items-start gap-2 p-4">
          <p className="text-[12.5px] text-err">File not found in this revision.</p>
          <button
            type="button"
            className="button-secondary"
            disabled={isReloadingManifest || preview.isFetching}
            onClick={() => void reloadAndRetry()}
          >
            Reload manifest
          </button>
        </div>
      );
    } else {
      body = (
        <div className="p-4">
          <Failure
            text={status === 503 ? UNAVAILABLE : "Could not load this file preview."}
            onRetry={() => void preview.refetch()}
          />
        </div>
      );
    }
  } else if (!preview.data) {
    body = <p role="status" className="p-4 font-mono text-[11px] text-faint">Loading file…</p>;
  } else if (preview.data.binary) {
    body = (
      <p className="p-4 font-mono text-[11.5px] text-muted">
        Binary file ({formatBytes(preview.data.size)}) — preview not shown.
      </p>
    );
  } else if (preview.data.withheld) {
    body = (
      <p className="p-4 font-mono text-[11.5px] text-warn">
        This file&apos;s text is withheld and cannot be shown.
      </p>
    );
  } else {
    body = (
      <>
        {preview.data.truncated ? (
          <p role="status" className="border-b border-border-soft px-3 py-2 font-mono text-[11px] text-warn">
            Preview truncated. Pull the artifact to inspect the full file.
          </p>
        ) : null}
        <pre className="m-0 max-h-[65vh] overflow-auto p-3 font-mono text-[12px] leading-5 text-text">
          <code>{preview.data.text ?? ""}</code>
        </pre>
      </>
    );
  }

  return (
    <section
      aria-label={`Preview ${entry.path}`}
      className="min-w-0 overflow-hidden rounded-lg border border-border-soft"
    >
      <div className="flex min-w-0 flex-wrap items-center justify-between gap-2 border-b border-border-soft bg-elev px-3 py-1.5">
        <span className="min-w-0 break-all font-mono text-[11.5px] text-text">{entry.path}</span>
        <span className="font-mono text-[10.5px] text-faint">{formatBytes(entry.bytes)}</span>
      </div>
      {preview.data && preview.isError ? (
        <div className="border-b border-border-soft p-3">
          <Failure text="Could not refresh this file preview." onRetry={() => void preview.refetch()} />
        </div>
      ) : null}
      {body}
    </section>
  );
}
