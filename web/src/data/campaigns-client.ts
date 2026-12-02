import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";

import { ApiRequestError, launchRequestError } from "./client";
import type { RoundTarget } from "./dataset-client";
import { runBody, sourceField, type BenchmarkSource, type SubmitRunGroupInput } from "./run-groups-client";

/** A Library round, or a Community Standard row's or model group's round, which a start
 *  may convert; a Library model group's round is not converted. */
export type ConvertedRound =
  | Exclude<RoundTarget, { kind: "modelGroup" }>
  | (Extract<RoundTarget, { kind: "modelGroup" }> & { readonly ownerKind: "custom" });

/** Whether a start may convert `target`'s round. */
export function isConvertedRound(target: RoundTarget): target is ConvertedRound {
  return target.kind !== "modelGroup" || target.ownerKind === "custom";
}

/** The start request's `round`: the identity the round's panel names it by. */
function roundField(round: ConvertedRound): Record<string, unknown> {
  if (round.kind === "dataset") {
    return {
      kind: "dataset",
      config_digest: round.configDigest,
      incomplete_offset: round.incompleteOffset,
      ...(round.roundKey ? { round_key: round.roundKey } : {}),
    };
  }
  if (round.kind === "modelGroup") {
    return { kind: "model_group", model_group_id: round.modelGroupId, round_number: round.roundNumber };
  }
  return {
    kind: "standard",
    configuration_id: round.configurationId,
    round_number: round.roundNumber,
    group_id: round.groupId,
    partition_id: round.partitionId,
  };
}

/** The most tasks one launch takes; a longer range goes up in pieces. */
export const CAMPAIGN_LAUNCH_TASKS = 500;
/** The most cards one read returns, which is also what the replica keeps live. */
export const CAMPAIGN_PAGE_SIZE = 100;
/** The most tiles one read returns; a benchmark with more is read a page at a time. */
const CAMPAIGN_TASK_PAGE = 1000;

/** A stored time as the replica carries it, so one tile type serves both reads. */
const timeSchema = z.string().datetime({ offset: true }).transform((value) => Date.parse(value));

const setupWireSchema = z.object({
  harness: z.string(),
  harness_version: z.string().nullable(),
  provider: z.string(),
  model: z.string(),
  reasoning_effort: z.string().nullable(),
  options: z.record(z.string(), z.string()),
  n_attempts: z.number().int().positive(),
  judge: z.record(z.string(), z.string()),
  lane: z.string(),
});

export const campaignWireSchema = z.object({
  campaign_id: z.string().uuid(),
  dataset_id: z.string().uuid().nullable(),
  custom_benchmark_id: z.string().uuid().nullable().optional().default(null),
  benchmark: z.string(),
  benchmark_org: z.string().nullable(),
  // Review finding shown invalid: the server owns this value and hides `starting`. A strict
  // enum would fail the whole list on a new value, where a string lands it in Finished.
  status: z.string(),
  harness: z.string(),
  harness_version: z.string(),
  provider: z.string(),
  model: z.string(),
  reasoning_effort: z.string().nullable(),
  task_total: z.number().int(),
  finished_count: z.number().int(),
  running_count: z.number().int(),
  claimed_count: z.number().int(),
  contributor_count: z.number().int(),
  score_so_far: z.number().nullable(),
  publish_error: z.string().nullable(),
  created_at: timeSchema,
  updated_at: timeSchema,
  fired_at: timeSchema.nullable().optional().default(null),
  completed_at: timeSchema.nullable(),
  ended_at: timeSchema.nullable(),
  published_at: timeSchema.nullable(),
  setup: setupWireSchema.nullable().optional().default(null),
  viewer_ref: z.string().nullable().optional().default(null),
  viewer_group_ids: z.array(z.string().uuid()).optional().default([]),
  viewer_can_end: z.boolean().optional().default(false),
});

export const campaignTaskWireSchema = z.object({
  campaign_id: z.string().uuid(),
  task_id: z.string().uuid(),
  ordinal: z.number().int(),
  task_name: z.string(),
  state: z.string(),
  contributor_ref: z.string().nullable(),
  contributor_label: z.string().nullable(),
  job_id: z.string().uuid().nullable(),
  trial_id: z.string().uuid().nullable(),
  reward: z.number().nullable(),
  return_count: z.number().int(),
  last_failure: z.string().nullable(),
  finished_at: timeSchema.nullable(),
  updated_at: timeSchema,
});

/** A page of *item*, as every campaign list route answers. */
const pageSchema = <Item extends z.ZodType>(item: Item) =>
  z.object({ items: z.array(item), total: z.number().int(), limit: z.number().int(), offset: z.number().int() });

const joinWireSchema = z.object({
  campaign_id: z.string().uuid(),
  group_id: z.string().uuid(),
  claimed: z.number().int(),
  last_ordinal: z.number().int(),
});

const comparisonWireSchema = z.object({
  rows: z.array(
    z.object({
      config_digest: z.string(),
      harness: z.string(),
      harness_version: z.string(),
      model_provider: z.string(),
      model_name: z.string(),
      reasoning_effort: z.string(),
      // What to show for the request: the level the run group ran at.
      effective_reasoning_effort: z.string().optional(),
      task_means: z.record(z.string(), z.number()),
    }),
  ),
  outside_trials: z.number().int(),
});

const duplicateWireSchema = z.object({
  detail: z.object({
    message: z.string(),
    campaign_id: z.string().uuid(),
    differences: z.array(z.string()),
  }),
});

/** A refusal naming its reason, and the campaign that holds the round when one does. */
const heldWireSchema = z.object({
  detail: z.object({ reason: z.string(), campaign_id: z.string().uuid().optional() }),
});

/** What a campaign locked: every join must resolve to the same. */
export interface CampaignSetup {
  readonly harness: string;
  readonly harnessVersion: string | null;
  readonly provider: string;
  readonly model: string;
  readonly reasoningEffort: string | null;
  readonly options: Readonly<Record<string, string>>;
  readonly nAttempts: number;
  readonly judge: Readonly<Record<string, string>>;
  readonly lane: string;
}

/** A campaign as a card reads it; the `viewer` fields come only from a single read. */
export interface Campaign {
  readonly campaignId: string;
  /** Exactly one is set: the Library dataset or the Community benchmark it runs on. */
  readonly datasetId: string | null;
  readonly customBenchmarkId: string | null;
  readonly benchmark: string;
  /** A Library dataset's org; a Community benchmark has none. */
  readonly benchmarkOrg: string | null;
  readonly status: string;
  readonly harness: string;
  readonly harnessVersion: string;
  readonly provider: string;
  readonly model: string;
  readonly reasoningEffort: string | null;
  readonly taskTotal: number;
  readonly finishedCount: number;
  readonly runningCount: number;
  readonly claimedCount: number;
  readonly contributorCount: number;
  readonly scoreSoFar: number | null;
  readonly publishError: string | null;
  readonly createdAt: number;
  readonly updatedAt: number;
  /** When it began running (its last pledge, or a Run immediately start); null while it
   *  fills, and for one ended before it did. */
  readonly firedAt: number | null;
  readonly completedAt: number | null;
  readonly endedAt: number | null;
  readonly publishedAt: number | null;
  readonly setup: CampaignSetup | null;
  readonly viewerRef: string | null;
  readonly viewerGroupIds: readonly string[];
  readonly viewerCanEnd: boolean;
}

/** One tile of a board: a task someone has claimed, in either read's shape. */
export interface CampaignTask {
  readonly campaignId: string;
  readonly taskId: string;
  readonly ordinal: number;
  readonly taskName: string;
  readonly state: string;
  readonly contributorRef: string | null;
  readonly contributorLabel: string | null;
  readonly jobId: string | null;
  readonly trialId: string | null;
  readonly reward: number | null;
  readonly returnCount: number;
  readonly lastFailure: string | null;
  readonly finishedAt: number | null;
  readonly updatedAt: number;
}

/** One other run group on a campaign's benchmark. */
export interface CampaignComparisonRow {
  readonly configDigest: string;
  readonly harness: string;
  readonly harnessVersion: string;
  readonly modelProvider: string;
  readonly modelName: string;
  /** The request; print `effortLabel` of this row instead. */
  readonly reasoningEffort: string;
  readonly effectiveReasoningEffort?: string;
  readonly taskMeans: Readonly<Record<string, number>>;
}

/** What a board's ladder needs beyond its own tiles. */
export interface CampaignComparison {
  readonly rows: readonly CampaignComparisonRow[];
  /** Pool trials of this setup from outside the campaign; they count, and fill no tile. */
  readonly outsideTrials: number;
}

/** One page of cards. */
export interface CampaignPage {
  readonly items: readonly Campaign[];
  readonly total: number;
}

/** A start that landed on a live campaign of the same setup. */
export class CampaignDuplicateError extends ApiRequestError {
  constructor(
    message: string,
    readonly campaignId: string,
    readonly differences: readonly string[],
  ) {
    super(message, 409);
    this.name = "CampaignDuplicateError";
  }
}

/** A refused round to convert, naming the campaign that already holds it when one does. */
export class CampaignHeldError extends ApiRequestError {
  /** Keep the refusal's reason and the holding campaign the panel links to. */
  constructor(
    message: string,
    readonly campaignId: string | null,
  ) {
    super(message, 409);
    this.name = "CampaignHeldError";
  }
}

/** A refusal after earlier pieces of one range already claimed tasks. */
export class CampaignRangeError extends Error {
  constructor(
    message: string,
    readonly campaignId: string,
    readonly claimed: number,
  ) {
    super(message);
    this.name = "CampaignRangeError";
  }
}

/** The reply of a campaign route, or the refusal it answered with. */
async function campaignReply(response: Response): Promise<unknown> {
  const payload: unknown = await response.json().catch(() => null);
  if (response.ok) return payload;
  const duplicate = response.status === 409 ? duplicateWireSchema.safeParse(payload) : null;
  if (duplicate?.success) {
    const { message, campaign_id: id, differences } = duplicate.data.detail;
    throw new CampaignDuplicateError(message, id, differences);
  }
  const held = response.status === 409 ? heldWireSchema.safeParse(payload) : null;
  if (held?.success) {
    throw new CampaignHeldError(held.data.detail.reason, held.data.detail.campaign_id ?? null);
  }
  throw launchRequestError(payload, response.status, "Campaign");
}

/** The stored setup in the app's names, from REST or the replica's same JSON. */
type CampaignSetupWire = {
  harness: string;
  harness_version: string | null;
  provider: string;
  model: string;
  reasoning_effort?: string | null;
  options?: Record<string, string>;
  n_attempts: number;
  judge?: Record<string, string>;
  lane: string;
};

/** Convert a stored setup from either read to the app's names. */
export function campaignSetupFromWire(setup: CampaignSetupWire | null | undefined): Campaign["setup"] {
  if (!setup) return null;
  return {
    harness: setup.harness,
    harnessVersion: setup.harness_version,
    provider: setup.provider,
    model: setup.model,
    reasoningEffort: setup.reasoning_effort ?? null,
    options: setup.options ?? {},
    nAttempts: setup.n_attempts,
    judge: setup.judge ?? {},
    lane: setup.lane,
  };
}

/** A wire campaign in the app's names. */
export function campaignFromWire(wire: z.infer<typeof campaignWireSchema>): Campaign {
  const { setup } = wire;
  return {
    campaignId: wire.campaign_id,
    datasetId: wire.dataset_id,
    customBenchmarkId: wire.custom_benchmark_id,
    benchmark: wire.benchmark,
    benchmarkOrg: wire.benchmark_org,
    status: wire.status,
    harness: wire.harness,
    harnessVersion: wire.harness_version,
    provider: wire.provider,
    model: wire.model,
    reasoningEffort: wire.reasoning_effort,
    taskTotal: wire.task_total,
    finishedCount: wire.finished_count,
    runningCount: wire.running_count,
    claimedCount: wire.claimed_count,
    contributorCount: wire.contributor_count,
    scoreSoFar: wire.score_so_far,
    publishError: wire.publish_error,
    createdAt: wire.created_at,
    updatedAt: wire.updated_at,
    firedAt: wire.fired_at,
    completedAt: wire.completed_at,
    endedAt: wire.ended_at,
    publishedAt: wire.published_at,
    setup: campaignSetupFromWire(setup),
    viewerRef: wire.viewer_ref,
    viewerGroupIds: wire.viewer_group_ids,
    viewerCanEnd: wire.viewer_can_end,
  };
}

/** A wire tile in the app's names. */
export function taskFromWire(wire: z.infer<typeof campaignTaskWireSchema>): CampaignTask {
  return {
    campaignId: wire.campaign_id,
    taskId: wire.task_id,
    ordinal: wire.ordinal,
    taskName: wire.task_name,
    state: wire.state,
    contributorRef: wire.contributor_ref,
    contributorLabel: wire.contributor_label,
    jobId: wire.job_id,
    trialId: wire.trial_id,
    reward: wire.reward,
    returnCount: wire.return_count,
    lastFailure: wire.last_failure,
    finishedAt: wire.finished_at,
    updatedAt: wire.updated_at,
  };
}

/** One page of campaigns: live ones first, newest first in each. */
export async function fetchCampaigns(offset: number, signal?: AbortSignal): Promise<CampaignPage> {
  const query = new URLSearchParams({ limit: String(CAMPAIGN_PAGE_SIZE), offset: String(offset) });
  const response = await fetch(`${API_BASE_URL}/campaigns?${query}`, { cache: "no-store", signal });
  const page = pageSchema(campaignWireSchema).parse(await campaignReply(response));
  return { items: page.items.map(campaignFromWire), total: page.total };
}

/** One campaign with what this viewer can act on. */
export async function fetchCampaign(campaignId: string, signal?: AbortSignal): Promise<Campaign> {
  const response = await fetch(`${API_BASE_URL}/campaigns/${campaignId}`, { cache: "no-store", signal });
  return campaignFromWire(campaignWireSchema.parse(await campaignReply(response)));
}

/** Every stored tile of a campaign, walked a page at a time. */
export async function fetchCampaignTasks(campaignId: string, signal?: AbortSignal): Promise<readonly CampaignTask[]> {
  const tasks: CampaignTask[] = [];
  // Review finding shown invalid: a claim landing between pages can shift a tile across a
  // page. This read answers only until the replica delivers or while the board says it is
  // paused, Refresh rereads, and a stale tile costs no double run, because a claim skips taken tasks.
  for (let offset = 0; ; offset += CAMPAIGN_TASK_PAGE) {
    const query = new URLSearchParams({ limit: String(CAMPAIGN_TASK_PAGE), offset: String(offset) });
    const response = await fetch(`${API_BASE_URL}/campaigns/${campaignId}/tasks?${query}`, { cache: "no-store", signal });
    const page = pageSchema(campaignTaskWireSchema).parse(await campaignReply(response));
    tasks.push(...page.items.map(taskFromWire));
    if (offset + CAMPAIGN_TASK_PAGE >= page.total) return tasks;
  }
}

/** Decode the stored comparison shared by Zero and the REST endpoint. */
export function campaignComparisonFromWire(payload: unknown): CampaignComparison {
  const body = comparisonWireSchema.parse(payload);
  return {
    outsideTrials: body.outside_trials,
    rows: body.rows.map((row) => ({
      configDigest: row.config_digest,
      harness: row.harness,
      harnessVersion: row.harness_version,
      modelProvider: row.model_provider,
      modelName: row.model_name,
      reasoningEffort: row.reasoning_effort,
      effectiveReasoningEffort: row.effective_reasoning_effort,
      taskMeans: row.task_means,
    })),
  };
}

/** Read the stored comparison when Zero is unavailable. Null means Building. */
export async function fetchCampaignComparison(campaignId: string, signal?: AbortSignal): Promise<CampaignComparison | null> {
  const response = await fetch(`${API_BASE_URL}/campaigns/${campaignId}/comparison`, { cache: "no-store", signal });
  const payload = await campaignReply(response);
  return response.status === 202 ? null : campaignComparisonFromWire(payload);
}

/** End a campaign: an admin at any time, or a starter still alone in it. */
export async function endCampaign(campaignId: string): Promise<void> {
  const response = await fetch(`${API_BASE_URL}/campaigns/${campaignId}/end`, { method: "POST" });
  await campaignReply(response);
}

/** One piece of a range; a `campaignId` joins, a benchmark source alone starts. */
async function launchPiece(url: string, body: Record<string, unknown>) {
  const response = await fetch(url, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  return joinWireSchema.parse(await campaignReply(response));
}

/** What a whole range took across its pieces. */
export interface CampaignRangeResult {
  readonly campaignId: string;
  readonly claimed: number;
}

/** Launch a range one piece at a time, each with its own key so a repeat replays it; a
 *  refusal after a claim says how far the range got. Ordinals are zero-based and inclusive. */
export async function launchCampaignRange(input: {
  readonly target: { readonly campaignId: string } | { readonly source: BenchmarkSource };
  readonly fromOrdinal: number;
  readonly toOrdinal: number;
  /** A start or join claims at most this many: the count its form showed. */
  readonly maxTasks?: number;
  /** A start that fires at once; later pieces join an open campaign, which runs them. */
  readonly runImmediately?: boolean;
  /** A start that converts this round, sent alone; its scored tasks start finished. */
  readonly round?: ConvertedRound;
  readonly idempotencyKey: string;
  /** The run, or a server-built `run` body posted unchanged (a round's own plan). */
  readonly run: SubmitRunGroupInput["run"] | { readonly wire: Readonly<Record<string, unknown>> };
}): Promise<CampaignRangeResult> {
  let campaignId = "campaignId" in input.target ? input.target.campaignId : null;
  let fromOrdinal = input.fromOrdinal;
  let claimed = 0;
  for (let piece = 0; ; piece += 1) {
    const range = {
      from_ordinal: fromOrdinal,
      to_ordinal: input.toOrdinal,
      idempotency_key: `${input.idempotencyKey}:${piece}`,
      run: "wire" in input.run ? input.run.wire : runBody(input.run),
    };
    try {
      const reply =
        campaignId === null
          ? await launchPiece(`${API_BASE_URL}/campaigns`, {
              ...range,
              ...("source" in input.target ? sourceField(input.target.source) : {}),
              ...(input.runImmediately ? { run_immediately: true } : {}),
              ...(input.round ? { round: roundField(input.round) } : {}),
              ...(input.maxTasks === undefined ? {} : { max_tasks: input.maxTasks }),
            })
          : await launchPiece(`${API_BASE_URL}/campaigns/${campaignId}/joins`, {
              ...range,
              ...(input.maxTasks === undefined ? {} : { max_tasks: input.maxTasks - claimed }),
            });
      campaignId = reply.campaign_id;
      claimed += reply.claimed;
      // A short piece means the count is met or nothing is left: the server replaces rows
      // it loses to a join. A reloaded form's replay can already cover its smaller count.
      if (
        input.round !== undefined ||
        reply.claimed < CAMPAIGN_LAUNCH_TASKS ||
        reply.last_ordinal >= input.toOrdinal ||
        (input.maxTasks !== undefined && claimed >= input.maxTasks)
      ) {
        return { campaignId, claimed };
      }
      fromOrdinal = reply.last_ordinal + 1;
    } catch (cause) {
      if (claimed === 0 || campaignId === null) throw cause;
      const reason = cause instanceof Error ? cause.message : "the next piece was refused";
      throw new CampaignRangeError(`${claimed} tasks claimed, then: ${reason}`, campaignId, claimed);
    }
  }
}
