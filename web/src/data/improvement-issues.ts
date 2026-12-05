/** Durable issues on a benchmark or dataset: read them, and set one aside. */
import { queryOptions, type QueryClient } from "@tanstack/react-query";
import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";
import { isQueryAccessRefused, isQueryScopeAccessRefused } from "@/lib/zero-revocation-gate";
import { comparisonVerdictWireSchema, verdictFromWire, type ComparisonVerdict } from "./comparison-verdicts";
import { datasetJson } from "./dataset-client";
import { sourceField, sourceKey, type BenchmarkSource } from "./run-groups-client";

/** `open` until an analyst finds it improved; `dismissed` is a reader's call and stays. */
export const issueStateSchema = z.enum(["open", "resolved", "dismissed"]);
export type IssueState = z.infer<typeof issueStateSchema>;

const verdictWireSchema = z.object({
  analysis_id: z.string(),
  group_id: z.string().nullable(),
  verdict: z.string(),
  evidence: z.string(),
  configuration: z.string().nullable(),
  at: z.string().nullable(),
});

const issueWireSchema = z.object({
  issue_id: z.string(),
  state: issueStateSchema,
  tasks: z.array(z.string()),
  where: z.string().nullable(),
  change: z.string().nullable(),
  expect: z.string().nullable(),
  configuration: z.string().nullable(),
  origin_analysis_id: z.string(),
  group_id: z.string().nullable(),
  first_seen_at: z.string(),
  last_seen_at: z.string(),
  dismissed_reason: z.string().nullable(),
  dismissed_at: z.string().nullable(),
  may_dismiss: z.boolean(),
  verdicts: z.array(verdictWireSchema),
  measured: z.array(comparisonVerdictWireSchema).default([]),
});

/** One verdict in an issue's trail. */
export interface IssueVerdict {
  readonly analysisId: string;
  readonly groupId: string | null;
  readonly verdict: string;
  readonly evidence: string;
  readonly configuration: string | null;
  readonly at: string | null;
}

/** An issue with the verdicts this reader may read, oldest first. */
export interface ImprovementIssue {
  readonly issueId: string;
  readonly state: IssueState;
  /** The task names it applies to; empty means the whole run. */
  readonly tasks: readonly string[];
  readonly where: string | null;
  readonly change: string | null;
  readonly expect: string | null;
  readonly configuration: string | null;
  readonly originAnalysisId: string;
  readonly groupId: string | null;
  readonly firstSeenAt: string;
  readonly lastSeenAt: string;
  readonly dismissedReason: string | null;
  readonly mayDismiss: boolean;
  readonly verdicts: readonly IssueVerdict[];
  /** What comparisons launched to fix it measured, oldest first. */
  readonly measured: readonly ComparisonVerdict[];
}

/** One issue off the wire. */
function issueFromWire(wire: z.infer<typeof issueWireSchema>): ImprovementIssue {
  return {
    issueId: wire.issue_id,
    state: wire.state,
    tasks: wire.tasks,
    where: wire.where,
    change: wire.change,
    expect: wire.expect,
    configuration: wire.configuration,
    originAnalysisId: wire.origin_analysis_id,
    groupId: wire.group_id,
    firstSeenAt: wire.first_seen_at,
    lastSeenAt: wire.last_seen_at,
    dismissedReason: wire.dismissed_reason,
    mayDismiss: wire.may_dismiss,
    verdicts: wire.verdicts.map((found) => ({
      analysisId: found.analysis_id,
      groupId: found.group_id,
      verdict: found.verdict,
      evidence: found.evidence,
      configuration: found.configuration,
      at: found.at,
    })),
    measured: wire.measured.map(verdictFromWire),
  };
}

/** The issues of one source this reader may read. */
export async function fetchIssues(source: BenchmarkSource, signal?: AbortSignal): Promise<ImprovementIssue[]> {
  const query = new URLSearchParams(sourceField(source));
  const wire = z.array(issueWireSchema).parse(await datasetJson(`/improvement-issues?${query}`, signal));
  return wire.map(issueFromWire);
}

/** Set one issue aside with the reason later analyses are shown. */
export async function dismissIssue(issueId: string, reason: string): Promise<void> {
  const response = await fetch(`${API_BASE_URL}/improvement-issues/${encodeURIComponent(issueId)}/dismiss`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ reason }),
  });
  if (response.ok) return;
  const body: unknown = await response.json().catch(() => null);
  const detail = z.object({ detail: z.string() }).safeParse(body);
  throw new Error(detail.success ? detail.data.detail : `The issue could not be dismissed (${response.status}).`);
}

/** A source's issues; *reports* moves when an analysis is filed. A report reads `ready`
 *  before its findings are rows, so its reader waits on the analysis's findings. */
export function issuesQuery(
  userId: string | undefined,
  source: BenchmarkSource,
  reports: string,
  queryClient?: QueryClient,
) {
  const scopeKey = ["improvement-issues", userId, sourceKey(source)] as const;
  return queryOptions({
    queryKey: [...scopeKey, reports] as const,
    queryFn: ({ signal }) => fetchIssues(source, signal),
    // Only this source's non-refused rows stay up, so Dismiss never acts on a left or revoked source.
    placeholderData: /** Retain same-source issues while refetching unless the prior query or scope was refused. */ (previous, last) =>
      last?.queryKey[2] === sourceKey(source) &&
      !isQueryAccessRefused(last) &&
      (!queryClient || !isQueryScopeAccessRefused(queryClient, { queryKey: scopeKey }))
        ? previous
        : undefined,
    staleTime: 5_000,
  });
}
