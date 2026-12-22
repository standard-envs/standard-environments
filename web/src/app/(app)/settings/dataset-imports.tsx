"use client";

import { queryView, useMarkContent } from "@/lib/page-reads";
import Link from "next/link";
import { useMemo, useState } from "react";

import { PersonName } from "@/components/person-name";
import { Button } from "@/components/ui/button";
import { Chip, type ChipProps } from "@/components/ui/chip";
import type { PersonName as PersonNameData } from "@/data/person-names-client";
import { usePersonNames } from "@/data/person-names-hooks";
import {
  DatasetPipelineRequestError,
  type DatasetPipelineDefinition,
  type DatasetPipelineRun,
} from "@/data/dataset-pipeline-client";
import {
  useCancelDatasetPipelineRun,
  useDatasetPipelineDefinitions,
  useDatasetPipelineRuns,
  useStartDatasetPipelineRun,
  useSyncDatasetCatalog,
} from "@/data/dataset-pipeline-hooks";
import { useIdentity } from "@/lib/identity";
import { formatSeconds, formatViewerTimestamp } from "@/lib/utils";

const DEFINITION_PAGE_SIZE = 50;
const RUN_PAGE_SIZE = 25;

function short(value: string): string {
  return value.length <= 10 ? value : value.slice(0, 8);
}

function metric(value: number | null, suffix = ""): string {
  return value === null ? "—" : `${value}${suffix}`;
}

function statusTone(status: DatasetPipelineRun["status"]): ChipProps["tone"] {
  if (status === "succeeded") return "ok";
  if (status === "failed") return "err";
  if (status === "cancelled" || status === "cancel_requested") return "warn";
  return "accent";
}

function cancelLabel(run: DatasetPipelineRun): string | null {
  if (run.retryAt) return "Cancel retry";
  if (["dispatching", "queued", "running"].includes(run.status)) return "Cancel";
  if (
    run.status === "cancel_requested" &&
    run.errorCode === "cancellation_dispatch_failed"
  ) {
    return "Retry cancel";
  }
  if (run.status === "cancel_requested") return "Cancel requested";
  return null;
}

function InlineError({ error }: { error: Error }) {
  const reasons =
    error instanceof DatasetPipelineRequestError ? error.reasons : [];
  return (
    <div
      role="alert"
      className="rounded-[var(--radius)] border border-err bg-err-dim p-2 font-mono text-[11px] text-err"
    >
      <p>{error.message}</p>
      {reasons.length > 0 ? (
        <ul className="mt-1 list-disc pl-4">
          {reasons.map((reason) => (
            <li key={reason}>{reason}</li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}

function Pager({
  offset,
  limit,
  total,
  onOffset,
}: {
  offset: number;
  limit: number;
  total: number;
  onOffset: (offset: number) => void;
}) {
  return (
    <div className="flex items-center justify-end gap-2 border-t border-border-soft px-3 py-2">
      <span className="font-mono text-[10.5px] text-faint">
        {total === 0 ? "0" : `${offset + 1}–${Math.min(offset + limit, total)}`} of {total}
      </span>
      <Button
        size="sm"
        disabled={offset === 0}
        onClick={() => onOffset(Math.max(0, offset - limit))}
      >
        Previous
      </Button>
      <Button
        size="sm"
        disabled={offset + limit >= total}
        onClick={() => onOffset(offset + limit)}
      >
        Next
      </Button>
    </div>
  );
}

export function DatasetImports() {
  const { identity } = useIdentity();
  const [definitionOffset, setDefinitionOffset] = useState(0);
  const [runOffset, setRunOffset] = useState(0);
  const definitions = useDatasetPipelineDefinitions(
    identity.userId,
    { limit: DEFINITION_PAGE_SIZE, offset: definitionOffset },
    true,
  );
  const runs = useDatasetPipelineRuns(
    identity.userId,
    { limit: RUN_PAGE_SIZE, offset: runOffset },
    true,
  );
  useMarkContent(queryView(definitions) === "content" && queryView(runs) === "content");
  // Who requested each run, by name; an account id is never printed.
  const requesters = usePersonNames((runs.data?.items ?? []).map((run) => run.requestedBy));
  const sync = useSyncDatasetCatalog(identity.userId);
  const start = useStartDatasetPipelineRun(identity.userId);
  const cancel = useCancelDatasetPipelineRun(identity.userId);
  const definitionById = useMemo(
    () =>
      new Map(
        definitions.data?.items.map((definition) => [
          definition.definitionId,
          definition,
        ]) ?? [],
      ),
    [definitions.data],
  );

  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4">
      <p className="max-w-3xl text-[13px] leading-relaxed text-muted">
        Publish one server-side catalog dataset through the durable Temporal
        pipeline. Source bytes remain on beast; this page controls and observes
        the canonical publication record.
      </p>

      <section className="surface-card p-4">
        <div className="flex flex-wrap items-center gap-3">
          <div className="min-w-0 flex-1">
            <h2 className="text-[12.5px] font-medium">Catalog snapshot</h2>
            <p className="mt-0.5 text-[11.5px] text-faint">
              Sync is explicit and reads the configured local catalog file.
            </p>
          </div>
          <Button
            variant="primary"
            disabled={sync.isPending}
            onClick={() => sync.mutate()}
          >
            {sync.isPending ? "Syncing catalog…" : "Sync catalog"}
          </Button>
        </div>
        {sync.data ? (
          <p role="status" className="mt-2 font-mono text-[11px] text-ok">
            {sync.data.active} active · {sync.data.blocked} blocked · catalog digest{" "}
            {short(sync.data.catalogDigest)}
          </p>
        ) : null}
        {sync.error ? (
          <div className="mt-2">
            <InlineError error={sync.error} />
          </div>
        ) : null}
      </section>

      <section className="surface-card overflow-hidden">
        <header className="flex items-center gap-2 border-b border-border-soft bg-elev px-3 py-2">
          <h2 className="text-[12.5px] font-medium">Catalog definitions</h2>
          <div className="flex-1" />
          <span className="font-mono text-[10.5px] text-faint">
            {definitions.data?.total ?? "—"} definitions
          </span>
        </header>

        <div className="space-y-2 px-3 pt-3">
          {start.data ? (
            <p role="status" className="font-mono text-[11px] text-ok">
              Run queued: {start.data.runId}
            </p>
          ) : null}
          {start.error ? <InlineError error={start.error} /> : null}
          {cancel.error ? <InlineError error={cancel.error} /> : null}
        </div>

        {definitions.error ? (
          <div className="p-3">
            <InlineError error={definitions.error} />
          </div>
        ) : definitions.isLoading || !definitions.data ? (
          <p className="p-3 font-mono text-[11px] text-faint">loading catalog…</p>
        ) : definitions.data.items.length === 0 ? (
          <p className="p-3 font-mono text-[11px] text-faint">
            No active definitions. Sync the catalog to load its current snapshot.
          </p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[820px] text-left">
              <thead className="border-y border-border-soft bg-elev text-[10.5px] text-faint">
                <tr>
                  <th className="px-3 py-2 font-medium">Dataset</th>
                  <th className="px-3 py-2 font-medium">Readiness</th>
                  <th className="px-3 py-2 font-medium">Source</th>
                  <th className="px-3 py-2 font-medium">Blockers</th>
                  <th className="px-3 py-2 text-right font-medium">Action</th>
                </tr>
              </thead>
              <tbody>
                {definitions.data.items.map((definition) => (
                  <DefinitionRow
                    key={definition.definitionId}
                    definition={definition}
                    pending={
                      start.isPending && start.variables === definition.definitionId
                    }
                    onStart={() => start.mutate(definition.definitionId)}
                  />
                ))}
              </tbody>
            </table>
          </div>
        )}
        <Pager
          offset={definitionOffset}
          limit={DEFINITION_PAGE_SIZE}
          total={definitions.data?.total ?? 0}
          onOffset={setDefinitionOffset}
        />
      </section>

      <section className="surface-card overflow-hidden">
        <header className="flex items-center gap-2 border-b border-border-soft bg-elev px-3 py-2">
          <h2 className="text-[12.5px] font-medium">Recent runs</h2>
          <div className="flex-1" />
          <span className="font-mono text-[10.5px] text-faint">
            {runs.data?.total ?? "—"} runs
          </span>
        </header>
        {runs.error ? (
          <div className="p-3">
            <InlineError error={runs.error} />
          </div>
        ) : runs.isLoading || !runs.data ? (
          <p className="p-3 font-mono text-[11px] text-faint">loading runs…</p>
        ) : runs.data.items.length === 0 ? (
          <p className="p-3 font-mono text-[11px] text-faint">
            No dataset publication runs yet.
          </p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[980px] text-left">
              <thead className="border-b border-border-soft bg-elev text-[10.5px] text-faint">
                <tr>
                  <th className="px-3 py-2 font-medium">Dataset</th>
                  <th className="px-3 py-2 font-medium">State</th>
                  <th className="px-3 py-2 font-medium">Request</th>
                  <th className="px-3 py-2 font-medium">Evidence</th>
                  <th className="px-3 py-2 text-right font-medium">Action</th>
                </tr>
              </thead>
              <tbody>
                {runs.data.items.map((run) => (
                  <RunRow
                    key={run.runId}
                    run={run}
                    definition={definitionById.get(run.definitionId)}
                    requester={requesters.data?.get(run.requestedBy)}
                    requestersSettled={requesters.isSuccess}
                    cancelPending={cancel.isPending && cancel.variables === run.runId}
                    onCancel={() => cancel.mutate(run.runId)}
                  />
                ))}
              </tbody>
            </table>
          </div>
        )}
        <Pager
          offset={runOffset}
          limit={RUN_PAGE_SIZE}
          total={runs.data?.total ?? 0}
          onOffset={setRunOffset}
        />
      </section>
    </div>
  );
}

function DefinitionRow({
  definition,
  pending,
  onStart,
}: {
  definition: DatasetPipelineDefinition;
  pending: boolean;
  onStart: () => void;
}) {
  const blocked =
    definition.readiness === "blocked" || definition.blockedReasons.length > 0;
  return (
    <tr className="border-b border-border-soft last:border-b-0">
      <td className="px-3 py-2.5 align-top">
        <span className="block font-mono text-[12px] font-medium">
          {definition.catalogDatasetId}
        </span>
        <span className="block text-[10.5px] text-faint">
          {definition.family} · {definition.taskCount} tasks
        </span>
        <span className="block font-mono text-[10px] text-faint">
          {definition.manifestPath}
        </span>
      </td>
      <td className="px-3 py-2.5 align-top">
        <Chip tone={blocked ? "warn" : "ok"}>{definition.readiness}</Chip>
      </td>
      <td className="px-3 py-2.5 align-top font-mono text-[10.5px] text-muted">
        <span className="block">rev {short(definition.sourceRevision)}</span>
        <span className="block">{definition.adapterName}</span>
        <span className="block text-faint">{short(definition.adapterVersion)}</span>
      </td>
      <td className="px-3 py-2.5 align-top font-mono text-[10.5px] text-warn">
        {definition.blockedReasons.length > 0
          ? definition.blockedReasons.map((reason) => (
              <span key={reason} className="block">
                {reason}
              </span>
            ))
          : "—"}
      </td>
      <td className="px-3 py-2.5 text-right align-top">
        <Button size="sm" disabled={blocked || pending} onClick={onStart}>
          {pending ? "Importing…" : "Import dataset"}
        </Button>
      </td>
    </tr>
  );
}

function RunRow({
  run,
  definition,
  requester,
  requestersSettled,
  cancelPending,
  onCancel,
}: {
  run: DatasetPipelineRun;
  definition: DatasetPipelineDefinition | undefined;
  requester: PersonNameData | undefined;
  requestersSettled: boolean;
  cancelPending: boolean;
  onCancel: () => void;
}) {
  const label = cancelLabel(run);
  const hasCounts = run.taskTotal !== null || run.failureTotal !== null;
  const hasBytes =
    run.logicalBytes !== null || run.uniqueBytes !== null || run.dedupRatio !== null;
  const hasTiming = run.walkSeconds !== null || run.uploadSeconds !== null;
  return (
    <tr className="border-b border-border-soft last:border-b-0">
      <td className="px-3 py-2.5 align-top">
        <span className="block font-mono text-[11.5px] font-medium">
          {definition?.catalogDatasetId ?? run.definitionId}
        </span>
        <span className="block font-mono text-[9.5px] text-faint">{run.runId}</span>
      </td>
      <td className="px-3 py-2.5 align-top">
        <div className="flex flex-wrap gap-1">
          <Chip tone={statusTone(run.status)}>{run.status}</Chip>
          <Chip>{run.stage}</Chip>
        </div>
        {run.errorCode ? (
          <span className="mt-1 block font-mono text-[10.5px] text-err">
            {run.errorCode}
          </span>
        ) : null}
        {run.errorDetail ? (
          <span className="block text-[10.5px] text-muted">{run.errorDetail}</span>
        ) : null}
      </td>
      <td className="px-3 py-2.5 align-top text-[10.5px] text-muted">
        <span className="block">
          <PersonName person={requester} settled={requestersSettled} />
        </span>
        <time dateTime={run.createdAt} className="block text-faint">
          {formatViewerTimestamp(run.createdAt)}
        </time>
      </td>
      <td className="px-3 py-2.5 align-top font-mono text-[10.5px] text-muted">
        {hasCounts ? (
          <span className="block">
            {metric(run.taskTotal)} tasks · {metric(run.failureTotal)} failures
          </span>
        ) : null}
        {hasBytes ? (
          <span className="block">
            {metric(run.logicalBytes, " B")} logical · {metric(run.uniqueBytes, " B")} unique ·{" "}
            {metric(run.dedupRatio, "×")} dedup
          </span>
        ) : null}
        {run.uploadProgress ? (
          <span className="block">
            {run.uploadProgress.confirmed} / {run.uploadProgress.declared} uploaded · {run.uploadProgress.pending} pending · {run.uploadProgress.retrying} retrying · {run.uploadProgress.failed} failed
            <span className="block">{metric(run.uploadProgress.verified_bytes, " B")} verified</span>
            {run.uploadProgress.last_progress ? <span className="block">Last progress {new Date(run.uploadProgress.last_progress).toLocaleString()}</span> : null}
            {run.uploadProgress.failed_digest ? <span className="block" title={run.uploadProgress.failed_digest}>{run.uploadProgress.error_class} · {short(run.uploadProgress.failed_digest)}</span> : null}
          </span>
        ) : null}
        {run.retryAt ? <span className="block">Retry scheduled for {new Date(run.retryAt).toLocaleString()}</span> : null}
        {hasTiming ? (
          <span className="block">
            {formatSeconds(run.walkSeconds)} walk · {formatSeconds(run.uploadSeconds)} upload
          </span>
        ) : null}
        {run.manifestDigest ? (
          <span className="block text-faint" title={run.manifestDigest}>
            manifest {short(run.manifestDigest)}
          </span>
        ) : null}
        {run.replayVerified ? (
          <span className="block text-ok">replay verified</span>
        ) : null}
      </td>
      <td className="px-3 py-2.5 text-right align-top">
        <div className="flex justify-end gap-2">
          {run.publicationDatasetId ? (
            <Link
              href={`/benchmarks/${encodeURIComponent(run.publicationDatasetId)}`}
              className="text-[11px] text-accent hover:underline"
            >
              Open benchmark
            </Link>
          ) : null}
          {label ? (
            <Button
              size="sm"
              variant={label === "Cancel" ? "danger" : "default"}
              disabled={cancelPending || label === "Cancel requested"}
              onClick={onCancel}
            >
              {cancelPending ? "Cancelling…" : label}
            </Button>
          ) : null}
        </div>
      </td>
    </tr>
  );
}
