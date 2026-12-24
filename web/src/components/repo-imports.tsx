"use client";

import {
  type QueryClient,
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { FourRowScroll } from "@/components/four-row-scroll";
import { StartSheet } from "@/components/start-sheet";
import { Button } from "@/components/ui/button";
import {
  fetchRepoImports,
  fetchRepoManifest,
  fetchRepoSources,
  makeImportCurrent,
  startRepoImport,
  type RepoImport,
  type RepoSetBenchmark,
  type RepoSource,
} from "@/data/repo-sources-client";
import { useIdentity } from "@/lib/identity";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { addPendingWrite, applyPending, onPendingWritesCleared, usePendingWrites, useWriteExpired } from "@/lib/pending-writes";
import { zeroQueryStatus } from "@/lib/zero-query";
import {
  REPO_IMPORTS_WINDOW,
  useZeroRepoImports,
  useZeroRepoSources,
  type ZeroRepoImport,
  type ZeroRepoSource,
} from "@/lib/zero-reads";
import { formatRelative } from "@/lib/utils";

export const repoImportKeys = {
  sources: (userId: string) => ["repo-sources", userId] as const,
  imports: (userId: string, sourceId: string) =>
    ["repo-sources", userId, sourceId, "imports"] as const,
  /** One eval set's imports, under the source's `imports` key so it rereads them all. */
  setImports: (userId: string, sourceId: string, manifestPath: string | null) =>
    [...repoImportKeys.imports(userId, sourceId), manifestPath] as const,
};

/** The pending-write key for one account's repository list. */
export const repoSourcesWriteKey = (userId: string) => `repo-sources:${userId}`;

/** The pending-write key for one repository eval set's import list. */
export const repoImportsWriteKey = (
  userId: string,
  sourceId: string,
  manifestPath: string | null,
) => JSON.stringify(["repo-imports", userId, sourceId, manifestPath]);

/** Hold a newly started import over every affected eval-set and all-sets replica key. */
export function markRepoImportWrite(
  userId: string,
  sourceId: string,
  manifestPath: string | null,
  item: RepoImport,
): void {
  const keys = new Set<string | null>([manifestPath, item.manifest_path, null]);
  for (const path of keys) {
    addPendingWrite<RepoImport[] | undefined>(
      repoImportsWriteKey(userId, sourceId, path),
      {
        subject: `import:${item.import_id}`,
        apply: /** Prepend the started import only while absent so fresher REST or replica progress is never overwritten. */ (rows) =>
          (rows ?? []).some(/** Keep the server's newer copy once present. */ (each) => each.import_id === item.import_id)
            ? rows
            : [item, ...(rows ?? [])].slice(0, REPO_IMPORTS_WINDOW),
        matches: /** Match by import id alone so replica progress is never overwritten. */ (replica) =>
          Array.isArray(replica)
          && replica.some(
            /** Match this started import row. */ (row) =>
              !!row && typeof row === "object" && (row as { importId?: string }).importId === item.import_id,
          ),
      },
    );
  }
}

/** The latest kind marked for each repository subject, per account. */
const writeKinds = new Map<string, Map<string, "add" | "remove">>();
/** The repository subjects the replica showed since their latest connect, per account. */
const confirmedSubjects = new Map<string, Set<string>>();

/** The kind of the latest marked write for a subject. */
function lastWriteKind(key: string, subject: string): "add" | "remove" | undefined {
  return writeKinds.get(key)?.get(subject);
}

/** Whether the replica already showed this subject since its latest connect. */
function writeConfirmed(key: string, subject: string): boolean {
  return confirmedSubjects.get(key)?.has(subject) === true;
}

// The store's reset forgets the repository policy state for the key it clears.
onPendingWritesCleared(/** Forget the repository write state the reset names. */ (key) => {
  if (key === undefined) { writeKinds.clear(); confirmedSubjects.clear(); return; }
  writeKinds.delete(key);
  confirmedSubjects.delete(key);
});

/** The fields of a replica repository row, for telling two versions of one source apart. */
function repoSourceFields(row: unknown): string {
  if (!row || typeof row !== "object") return "";
  const held = row as Partial<Pick<ZeroRepoSource, "installationId" | "fullName" | "defaultBranch" | "manifestPath">>;
  return JSON.stringify([held.installationId, held.fullName, held.defaultBranch, held.manifestPath]);
}

/** Register a repository write: an add matches the returned fields, a remove confirms
 * after a connect's row was seen, or at once when no connect preceded it. */
export function markRepoWrite(
  userId: string,
  source: RepoSource,
  kind: "add" | "remove",
  sequence?: number,
): void {
  const key = repoSourcesWriteKey(userId);
  const subject = `source:${source.source_id}`;
  const afterAdd = kind === "remove" && lastWriteKind(key, subject) === "add" && !writeConfirmed(key, subject);
  const seen = { value: false };
  const accepted = addPendingWrite<RepoSource[] | undefined>(key, {
    subject,
    sequence,
    onMatched: /** A connect the replica showed, so its later remove can trust absence. */ kind === "add"
      ? () => {
        const held = confirmedSubjects.get(key) ?? new Set<string>();
        held.add(subject);
        confirmedSubjects.set(key, held);
      }
      : undefined,
    apply: /** Put or drop this source in the rows shown. */ (rows) => kind === "add"
      ? [source, ...(rows ?? []).filter(/** Every row but this source. */ (each) => each.source_id !== source.source_id)]
      : (rows ?? []).filter(/** Every row but this source. */ (each) => each.source_id !== source.source_id),
    matches: /** Whether the replica lists the add, or no longer lists the remove after a connect. */ (replica) => {
      if (!Array.isArray(replica)) return false;
      const present = kind === "add"
        ? replica.some(/** A row carrying this source's fields. */ (row) => repoSourceMatches(row, source))
        : replica.some(/** A row with this source's id, even if its fields changed. */ (row) => !!row && typeof row === "object"
          && (row as { sourceId?: string }).sourceId === source.source_id);
      if (kind === "add") return present;
      if (present) { seen.value = true; return false; }
      return afterAdd ? seen.value : true;
    },
    supersedes: /** An add whose same source row changed after the expiry snapshot; a remove has its own matcher. */ kind === "add"
      ? (previous, replica) => {
        if (!Array.isArray(previous) || !Array.isArray(replica)) return false;
        const same = /** The row with this source id, if any. */ (rows: unknown[]) => rows.find(/** This source's row. */ (row) => !!row && typeof row === "object"
          && (row as { sourceId?: string }).sourceId === source.source_id);
        const before = same(previous);
        const after = same(replica);
        if (!after) return false;
        // No row at expiry: the source's first appearance is the add, even at changed fields.
        if (!before) return true;
        return repoSourceFields(before) !== repoSourceFields(after);
      }
      : undefined,
  });
  if (!accepted) return;
  const heldKind = writeKinds.get(key) ?? new Map<string, "add" | "remove">();
  heldKind.set(subject, kind);
  writeKinds.set(key, heldKind);
  if (kind === "add") confirmedSubjects.get(key)?.delete(subject);
}

/** Whether a replica row carries the fields this repository write returned; a reinstall
 * keeps the source id but changes the installation, so the id alone is not the write. */
export function repoSourceMatches(row: unknown, source: RepoSource): boolean {
  if (!row || typeof row !== "object") return false;
  const replica = row as Partial<Pick<ZeroRepoSource, "sourceId" | "installationId" | "fullName"
    | "defaultBranch" | "manifestPath">>;
  return replica.sourceId === source.source_id
    && replica.installationId === source.installation_id
    && replica.fullName === source.full_name
    && replica.defaultBranch === source.default_branch
    && replica.manifestPath === source.manifest_path;
}

/** "12 of 16 read", then the import's own reason when it gives one: why it failed, or
 *  that a finished import could not move its benchmark. */
export function importSummary(item: RepoImport): string {
  const read = item.tasks.filter((task) => task.state === "done").length;
  const counts = `${read} of ${item.tasks.length} read`;
  const review = item.human_review_task_count ? ` · Human review supported: ${item.human_review_task_count} tasks` : "";
  return (item.reason ? `${counts} · ${item.reason}` : counts) + review;
}

/** One source's eval sets, the query Settings and the benchmark picker share. The read
 *  names the set of links and imports from before eval sets, so cached ones reread. */
export function repoManifestQuery(
  userId: string,
  source: RepoSource,
  queryClient: QueryClient,
  version: string | number = 0,
  settled?: (failed: boolean) => void,
) {
  return {
    // A new stale marker is a new key, so a cached pre-marker answer cannot skip the read.
    queryKey: [
      "repo-manifest",
      userId,
      source.source_id,
      source.snapshot_stale_at,
      version,
    ] as const,
    // A new key for the same source keeps the last successful manifest while it reads.
    queryFn: async ({ signal }: { signal: AbortSignal }) => {
      try {
        const read = await fetchRepoManifest(source.source_id, signal);
        const imports = queryClient
          .getQueriesData<RepoImport[]>({
            queryKey: repoImportKeys.imports(userId, source.source_id),
          })
          .flatMap(([, data]) => data ?? []);
        const unnamed =
          source.benchmarks.some((link) => link.manifest_path === null) ||
          imports.some((item) => item.manifest_path === null);
        if (unnamed) {
          void queryClient.invalidateQueries({ queryKey: repoImportKeys.sources(userId) });
          void queryClient.invalidateQueries({
            queryKey: repoImportKeys.imports(userId, source.source_id),
          });
        }
        settled?.(false);
        return read;
      } catch (error) {
        settled?.(true);
        throw error;
      }
    },
  };
}

/** Every eval set no benchmark keeps yet, across the caller's repositories, for a new
 *  benchmark to follow; a set with no benchmark is listed once its snapshot or manifest is read. */
export function useFreeRepoSets(enabled: boolean) {
  const queryClient = useQueryClient();
  const { identity } = useIdentity();
  const sources = useRepoSources(enabled);
  const all = sources.data ?? [];
  const needsRead = all.filter(
    (source) => source.snapshot === null || source.snapshot_stale_at !== null,
  );
  const manifests = useQueries({
    queries: needsRead.map((source) => ({
      ...repoManifestQuery(identity.userId, source, queryClient),
      enabled,
    })),
  });
  const setsFor = (source: RepoSource) => {
    if (source.snapshot !== null && source.snapshot_stale_at === null) {
      return source.snapshot.sets;
    }
    return manifests[needsRead.indexOf(source)]?.data?.sets ?? [];
  };
  const free = all.flatMap((source) => {
    const sets = setsFor(source);
    // A link from before eval sets keeps a repository's only set.
    const taken = new Set(
      source.benchmarks.map((link) => link.manifest_path ?? (sets.length === 1 ? sets[0]?.path : null)),
    );
    return sets
      .filter((set) => !taken.has(set.path))
      .map((set) => ({ source, set }));
  });
  // A repository whose sets could not be read is named, so it is not mistaken for full.
  const unread = needsRead.filter((_, index) => manifests[index]?.isError);
  const retry = () => {
    // One click retries each failed set once; nothing repeats, so it is not a poll (Code rule 10).
    // eslint-disable-next-line no-restricted-syntax
    for (const query of manifests) if (query.isError) void query.refetch();
  };
  return { sources, free, unread, retry, reading: manifests.some((query) => query.isPending) };
}

/** One replica repository row as the page's shape, its eval-set links included. */
function repoSourceFromZero(row: ZeroRepoSource): RepoSource {
  return {
    source_id: row.sourceId,
    installation_id: row.installationId,
    github_repo_id: row.githubRepoId,
    full_name: row.fullName,
    default_branch: row.defaultBranch,
    manifest_path: row.manifestPath,
    created_at: new Date(row.createdAt).toISOString(),
    snapshot: row.snapshot ?? null,
    snapshot_stale_at:
      row.snapshotStaleAt === null || row.snapshotStaleAt === undefined
        ? null
        : new Date(row.snapshotStaleAt).toISOString(),
    benchmarks: (row.benchmarks ?? []).map(/** One eval-set link in the page's shape. */ (link) => ({
      manifest_path: link.manifestPath,
      benchmark_id: link.benchmarkId,
      current_import_id: link.importId,
    })),
  };
}

/** The caller's connected repositories, one query for every page that lists them;
 *  the replica answers, REST only when it cannot. */
export function useRepoSources(enabled = true) {
  const { identity } = useIdentity();
  const zero = useZeroRepoSources(enabled);
  const rows = Array.isArray(zero) ? zero : undefined;
  const expired = useWriteExpired(repoSourcesWriteKey(identity.userId), rows);
  const rest = useQuery({
    queryKey: repoImportKeys.sources(identity.userId),
    queryFn: /** REST answers when no replica rows are held. */ ({ signal }) => fetchRepoSources(signal),
    enabled: enabled && (rows === undefined || expired) && zero !== ZERO_PENDING,
  });
  const fromZero = rows !== undefined;
  const base = rows ? rows.map(repoSourceFromZero) : rest.data;
  // A connect or remove answer stays shown until its commit reaches the replica or its one shot ends.
  const writes = usePendingWrites<RepoSource[] | undefined>(repoSourcesWriteKey(identity.userId), rows);
  const data = expired ? applyPending(rest.data ?? base, writes) : applyPending(base, writes);
  return { ...rest, ...(expired ? rest : zeroQueryStatus(fromZero, rest, zero === ZERO_PENDING)), data };
}

/** One replica import row in the page's shape, with its review-supported folder count. */
function repoImportFromZero(row: ZeroRepoImport): RepoImport {
  return {
    import_id: row.importId,
    source_id: row.sourceId,
    manifest_path: row.manifestPath ?? null,
    commit_sha: row.commitSha,
    state: row.state as RepoImport["state"],
    reason: row.reason ?? null,
    created_at: new Date(row.createdAt).toISOString(),
    finished_at:
      row.finishedAt === null || row.finishedAt === undefined
        ? null
        : new Date(row.finishedAt).toISOString(),
    tasks: row.tasks.map(/** One replica folder row in the page's shape. */ (task) => ({
      path: task.path,
      state: task.state as RepoImport["tasks"][number]["state"],
      task_id: task.taskId ?? null,
      trusted: task.trusted,
      reason: task.reason ?? null,
    })),
    human_review_task_count: row.tasks.filter(
      /** Count folders carrying a human-review snapshot. */ (task) => task.hasReviewSnapshot,
    ).length,
  };
}

/** One eval set's imports (every set's for a null one); Zero answers live, REST + SSE on fallback. */
export function useRepoImports(sourceId: string, manifestPath: string | null) {
  const { identity } = useIdentity();
  const queryKey = repoImportKeys.setImports(identity.userId, sourceId, manifestPath);
  const writeKey = repoImportsWriteKey(identity.userId, sourceId, manifestPath);
  const zero = useZeroRepoImports(sourceId, manifestPath, true);
  const rows = Array.isArray(zero) ? zero : undefined;
  const expired = useWriteExpired(writeKey, rows);
  const rest = useQuery({
    queryKey,
    queryFn: /** REST answers when no replica rows are held or a started import expired. */ ({ signal }) =>
      fetchRepoImports(sourceId, manifestPath, signal),
    enabled: (rows === undefined || expired) && zero !== ZERO_PENDING,
  });
  const fromZero = rows !== undefined;
  const base = rows ? rows.map(repoImportFromZero) : rest.data;
  const writes = usePendingWrites<RepoImport[] | undefined>(writeKey, rows);
  // Review (CodeRabbit, PR 3683), by design: pending-writes ends the overlay at 10 s so an
  // unconfirmed write cannot stay pinned, matching api-keys-hooks.ts and useRepoSources; any
  // change belongs in the shared pending-writes store.
  const data = expired ? applyPending(rest.data ?? base, writes) : applyPending(base, writes);
  const running = data?.some(/** Whether any shown import is still running. */ (item) => item.state === "running") ?? false;
  useLiveSubjects([(!fromZero || expired) && running && liveSubject.repoImports(identity.userId)], queryKey);
  return { ...rest, ...(expired ? rest : zeroQueryStatus(fromZero, rest, zero === ZERO_PENDING)), data };
}

/** Starts an import of one eval set's newest commit; the list rereads so its progress
 *  shows, and *onStarted* gets the import the server began. */
export function useStartImport(
  sourceId: string,
  manifestPath: string | null,
  onStarted?: (item: RepoImport) => void,
) {
  const queryClient = useQueryClient();
  const { identity } = useIdentity();
  return useMutation({
    mutationFn: () => startRepoImport(sourceId, manifestPath),
    onSuccess: /** Hold the started import until Zero delivers it, then notify the caller. */ (item) => {
      markRepoImportWrite(identity.userId, sourceId, manifestPath, item);
      onStarted?.(item);
    },
    onSettled: async () => {
      // A start names a link from before eval sets; the sources reread so it follows.
      await queryClient.invalidateQueries({ queryKey: repoImportKeys.sources(identity.userId) });
      await queryClient.invalidateQueries({
        queryKey: repoImportKeys.imports(identity.userId, sourceId),
      });
    },
  });
}

/** One eval set's imports (a null set: a link from before eval sets) and a start; when
 *  the import it began or saw running finishes, tasks and sources reread, then *onFinished*. */
function useWatchedImports(
  sourceId: string,
  manifestPath: string | null,
  onFinished?: () => void,
) {
  const queryClient = useQueryClient();
  const { identity } = useIdentity();
  const all = useRepoImports(sourceId, manifestPath);
  const data = all.data?.filter((item) => item.manifest_path === manifestPath);
  const imports = { ...all, data };
  // Set on start too: a fully reused import is done before any read sees it running.
  const watched = useRef<string | undefined>(undefined);
  const start = useStartImport(sourceId, manifestPath, (item) => {
    watched.current = item.import_id;
  });
  const newest = data?.[0];
  const running = newest?.state === "running";
  useEffect(() => {
    if (running) watched.current = newest?.import_id;
    else if (newest && watched.current === newest.import_id) {
      watched.current = undefined;
      void queryClient.invalidateQueries({ queryKey: ["tasks", identity.userId] });
      void queryClient.invalidateQueries({ queryKey: repoImportKeys.sources(identity.userId) });
      onFinished?.();
    }
  }, [running, newest, queryClient, identity.userId, onFinished]);
  return { imports, start, newest, running };
}

/** Error alert with a visibly styled Retry button when a repository or import read fails. */
function ReadRetryAlert({
  message = "The import history could not be read.",
  className = "text-err",
  onRetry,
}: {
  readonly message?: string;
  readonly className?: string;
  readonly onRetry: () => void;
}) {
  return (
    <p role="alert" className={className}>
      {message}{" "}
      <Button type="button" size="sm" onClick={onRetry}>
        Retry
      </Button>
    </p>
  );
}

/** One eval set's newest import in one line, with Import evals for a contributor: the
 *  path to one-off tasks. */
export function RepoImportCell({
  source,
  manifestPath,
  canWrite,
}: {
  readonly source: RepoSource;
  readonly manifestPath: string;
  readonly canWrite: boolean;
}) {
  // Review note (PR 804): one imports read per row, like the manifest read beside it;
  // a user's sources are the handful they connected, and the list stops at 200.
  const { imports, start, newest, running } = useWatchedImports(
    source.source_id,
    manifestPath,
  );
  return (
    <div className="grid gap-1 text-[11.5px]">
      {newest ? (
        <span title={`commit ${newest.commit_sha}`}>
          <span className="font-mono">{newest.commit_sha.slice(0, 7)}</span>{" "}
          <span className={newest.state === "failed" ? "text-warn" : "text-muted"}>
            {newest.state === "running" ? "importing · " : ""}
            {importSummary(newest)}
          </span>
          <ImportFolders item={newest} />
          <ImportStartSheets item={newest} />
        </span>
      ) : imports.data ? (
        <span className="text-faint">not imported yet</span>
      ) : null}
      {imports.error ? <ReadRetryAlert onRetry={() => void imports.refetch()} /> : null}
      {canWrite ? (
        <div>
          <Button
            variant="default"
            size="sm"
            disabled={start.isPending || running}
            onClick={() => start.mutate()}
          >
            {running ? "Importing…" : "Import evals"}
          </Button>
        </div>
      ) : null}
      {start.error ? (
        <p role="alert" className="text-[11px] text-err">
          {start.error.message}
        </p>
      ) : null}
    </div>
  );
}

/** A repository benchmark's source: its current commit, Import, and every import with
 *  Make current; nothing for a benchmark without a source, an alert when unreadable. */
export function RepoBenchmarkPanel({
  benchmarkId,
  canWrite,
  onMembersMoved,
}: {
  readonly benchmarkId: string;
  readonly canWrite: boolean;
  readonly onMembersMoved: () => void;
}) {
  const sources = useRepoSources();
  const kept = repoSetOf(sources.data, benchmarkId);
  const readError = sources.error ? (
    <ReadRetryAlert
      message="Could not check whether a repository keeps this benchmark."
      className="border-b border-border-soft px-4 py-3 text-[11.5px] text-err"
      onRetry={() => void sources.refetch()}
    />
  ) : null;
  if (!kept) return readError;
  return (
    <>
      {readError}
      <RepoBenchmarkSource
        source={kept.source}
        link={kept.link}
        canWrite={canWrite}
        onMembersMoved={onMembersMoved}
      />
    </>
  );
}

/** The repository and eval set that keep *benchmarkId*, if any. */
function repoSetOf(
  sources: readonly RepoSource[] | undefined,
  benchmarkId: string,
): { source: RepoSource; link: RepoSetBenchmark } | undefined {
  for (const source of sources ?? []) {
    const link = source.benchmarks.find((item) => item.benchmark_id === benchmarkId);
    if (link) return { source, link };
  }
  return undefined;
}

/** The panel for a benchmark an eval set holds. */
function RepoBenchmarkSource({
  source,
  link,
  canWrite,
  onMembersMoved,
}: {
  readonly source: RepoSource;
  readonly link: RepoSetBenchmark;
  readonly canWrite: boolean;
  readonly onMembersMoved: () => void;
}) {
  const queryClient = useQueryClient();
  const { identity } = useIdentity();
  // A finished import moved the members on the server; they reread once it lands.
  const { imports, start, running } = useWatchedImports(
    source.source_id,
    link.manifest_path,
    onMembersMoved,
  );
  const current = useMutation({
    mutationFn: (importId: string) => makeImportCurrent(source.source_id, importId),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: repoImportKeys.sources(identity.userId) });
      onMembersMoved();
    },
  });

  return (
    <section
      aria-label="Repository source"
      className="grid gap-2 border-b border-border-soft px-4 py-3 text-[11.5px]"
    >
      <div className="flex flex-wrap items-center gap-2">
        <span className="section-label">Repository</span>
        <span className="font-mono">{source.full_name}</span>
        <span className="font-mono text-faint">{source.default_branch}</span>
        {link.manifest_path ? (
          <span className="font-mono text-faint">{link.manifest_path}</span>
        ) : null}
        {canWrite ? (
          <Button
            size="sm"
            variant="default"
            disabled={start.isPending || running}
            onClick={() => start.mutate()}
          >
            {running ? "Importing…" : "Import newest commit"}
          </Button>
        ) : null}
      </div>
      {start.error ? (
        <p role="alert" className="text-[11px] text-err">
          {start.error.message}
        </p>
      ) : null}
      {current.error ? (
        <p role="alert" className="text-[11px] text-err">
          {current.error.message}
        </p>
      ) : null}
      {imports.data && imports.data.length > 0 ? (
        <div className="max-w-3xl">
          <FourRowScroll label="Import history">
            <table aria-label="Imports" className="w-full text-left">
              <thead className="sticky top-0 z-10 bg-panel text-[10.5px] text-faint">
                <tr>
                  <th className="py-1 pr-3 font-medium">Commit</th>
                  <th className="py-1 pr-3 font-medium">Imported</th>
                  <th className="py-1 pr-3 font-medium">Tasks</th>
                  <th className="py-1" />
                </tr>
              </thead>
              <tbody>
                {imports.data.map((item) => {
                  const isCurrent = item.import_id === link.current_import_id;
                  return (
                    <tr key={item.import_id} className="border-t border-border-soft align-top">
                      <td className="py-1 pr-3 font-mono" title={item.commit_sha}>
                        {item.commit_sha.slice(0, 7)}
                        {isCurrent ? <span className="ml-2 text-accent">current</span> : null}
                      </td>
                      <td className="py-1 pr-3 text-muted">{formatRelative(item.created_at)}</td>
                      <td
                        className={
                          item.state === "failed" ? "py-1 pr-3 text-warn" : "py-1 pr-3 text-muted"
                        }
                      >
                        {item.state === "running" ? "importing · " : ""}
                        {importSummary(item)}
                        <ImportFolders item={item} />
                        <ImportStartSheets item={item} />
                      </td>
                      <td className="py-1 text-right">
                        {canWrite && item.state === "done" && !isCurrent ? (
                          <Button
                            size="sm"
                            variant="ghost"
                            disabled={current.isPending}
                            onClick={() => current.mutate(item.import_id)}
                          >
                            Make current
                          </Button>
                        ) : null}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </FourRowScroll>
        </div>
      ) : imports.data ? (
        <p className="text-faint">Not imported yet.</p>
      ) : null}
      {imports.error ? <ReadRetryAlert onRetry={() => void imports.refetch()} /> : null}
    </section>
  );
}

/** The folders that failed or whose gate file was refused, each with its reason. */
function ImportFolders({ item }: { readonly item: RepoImport }) {
  const notable = item.tasks.filter(
    (task) => task.state === "failed" || (!task.trusted && task.reason !== null),
  );
  if (item.state === "running" || notable.length === 0) return null;
  return (
    <details className="mt-1">
      <summary className="cursor-pointer text-faint">
        {notable.length} folder{notable.length === 1 ? "" : "s"} to look at
      </summary>
      <ul className="mt-1 grid gap-0.5 font-mono text-[10.5px]">
        {notable.map((task) => (
          <li key={task.path}>
            {task.path}: {task.reason ?? "failed"}
          </li>
        ))}
      </ul>
    </details>
  );
}

/** The start sheet of each task an import brought in, one opened at a time by its folder. */
function ImportStartSheets({ item }: { readonly item: RepoImport }) {
  const tasks = item.tasks.flatMap((task) => (task.task_id ? [{ path: task.path, taskId: task.task_id }] : []));
  if (tasks.length === 0) return null;
  return (
    <details className="mt-1 text-left">
      <summary className="cursor-pointer text-faint">
        {tasks.length === 1 ? "Start sheet" : `Start sheets of ${tasks.length} tasks`}
      </summary>
      <ul className="mt-1 grid gap-0.5">
        {tasks.map((task) => <li key={task.path}><ImportStartSheet path={task.path} taskId={task.taskId} /></li>)}
      </ul>
    </details>
  );
}

/** One imported task's start sheet, read only once its folder is opened. */
function ImportStartSheet({ path, taskId }: { readonly path: string; readonly taskId: string }) {
  const { identity } = useIdentity();
  const [open, setOpen] = useState(false);
  return (
    <details onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary className="cursor-pointer font-mono text-[10.5px]">{path}</summary>
      {open ? <StartSheet taskId={taskId} devUserId={identity.userId} /> : null}
    </details>
  );
}
