import { hashKey } from "@tanstack/react-query";
import { z } from "zod";
import { BOARD_PART, laterParts, type BoardPart } from "./board-parts";
import { CustomBenchmarkRequestError, fetchCustomBenchmarkJson } from "./custom-benchmarks-client";
import { DatasetRequestError, datasetJson } from "./dataset-client";

const num = z.number().nullable();
const spread = { n: z.number(), median: num, q1: num, q3: num, lo: num, hi: num };

const configurationSchema = z.object({
  key: z.string(), id: z.string(), model: z.string(), provider: z.string().nullable(), harness: z.string(),
  // A model group's saved name and id, on a model setup's board only; boards stored before the id hold the name alone.
  name: z.string().optional(), group_id: z.string().optional(),
  harness_version: z.string().nullable(), effort: z.string().nullable(),
  // What the board prints for `effort`, the level the run group ran at; boards stored before it hold the request alone.
  effort_label: z.string().nullish(),
  complete: z.boolean(), compared: z.boolean().optional(), rank: z.number().nullable(), tasks: z.number(), task_count: z.number(),
  // What Export writes for the run group: the trials the board counts, and on a custom board each one's run and job.
  trial_ids: z.array(z.string()).optional(), trial_runs: z.record(z.string(), z.tuple([z.string(), z.string()])).optional(),
  // Those of `trial_ids` a retry replaced: Export's statistics leave them out. Boards stored before it counted none.
  replaced: z.array(z.string()).optional(),
  // Those of `trial_ids` that failed and were launched again: Export treats them as retried. Older boards name none.
  relaunched: z.array(z.string()).optional(),
});
const metricSchema = z.object({
  key: z.string(), label: z.string(), unit: z.string(), direction: z.enum(["higher", "lower", "neutral"]), group: z.string(), method: z.string(),
  // How a run group's task values combine into its `value`, from the metric registry.
  config_aggregate: z.enum(["mean", "median"]),
});
const passSchema = z.object({
  pass1: num, ci_low: num.optional(), ci_high: num.optional(), ci_method: z.string().optional(),
  k: z.number().optional(), pass_at_k: z.record(z.string(), num).optional(), pass_hat_k: z.record(z.string(), num).optional(),
});
const configStatsSchema = z.object({
  n: z.number(), mean: num, se: num, k_min: z.number(), k_max: z.number(), boot_low: num.optional(), boot_high: num.optional(),
  pass: z.record(z.string(), passSchema), cover: z.record(z.string(), num),
});
const statPairSchema = z.object({
  a: z.string(), b: z.string(), n: z.number(), delta: z.number(), ci_low: num, ci_high: num, p_t: num, p_holm: num.optional(),
  p_sign: num, mde: num,
});
const omnibusSchema = z.object({
  configs: z.number(), tasks: z.number(), friedman_chi2: num, friedman_df: z.number(), friedman_p: num, kendall_w: num,
  anova_f: num, anova_df: z.tuple([z.number(), z.number()]), anova_p: num, holm_family: z.number(),
});
/** A board's sector section: the gate's counts, then per taxonomy axis its terms and per-run-group figures. */
const sectorsSchema = z.object({
  gate: z.object({ ok: z.boolean(), tasks: z.number(), labelled: z.number(), sectors: z.number(), min_tasks: z.number(), min_sectors: z.number(), thin: z.number() }),
  axes: z.array(z.object({
    axis: z.string(), primaries: z.boolean(), unlabelled: z.number(), overall_order: z.array(z.string()),
    terms: z.array(z.object({ key: z.string(), label: z.string(), tasks: z.number(), thin: z.boolean(), task_keys: z.array(z.string()) })),
    // `value` is the registry's aggregate; a board stored before 2026-12-22 has only the mean until its rebuild.
    cells: z.array(z.object({ config: z.string(), term: z.string(), key: z.string(), value: z.number().optional(), mean: z.number(), n_tasks: z.number(), sd: num, lo: num.optional(), hi: num.optional() })),
    marks: z.array(z.object({ config: z.string(), term: z.string(), diff: z.number(), p: z.number(), q: z.number(), mark: z.enum(["strong", "weak"]).nullable(), contrasts: z.number() })),
    // `reversal`: `leaders`, the groups sharing the top reward, are each really ahead of every overall leader; untested on a board stored without them.
    ranks: z.array(z.object({ term: z.string(), order: z.array(z.string()), shared: z.number(), tau: num, leaders: z.array(z.string()).optional(), reversal: z.boolean() })),
    balanced: z.array(z.object({ config: z.string(), micro: num, macro: z.number(), sectors: z.number() })),
  })),
  cross: z.array(z.object({ domain: z.string(), capability: z.string(), tasks: z.number(), cells: z.array(z.object({ config: z.string(), mean: z.number(), n_tasks: z.number().optional() })) })),
});
/** One named reference judge and every other named judge's agreement with it at `threshold`. */
const referenceAgreementSchema = z.object({
  reference: z.string(),
  threshold: z.number(),
  candidates: z.array(z.object({
    judge: z.string(),
    runs: z.number(),
    reference_positive: z.number(),
    reference_negative: z.number(),
    roc_auc: num,
    precision: num,
    recall: num,
  })),
});
/** Every grade of a board's runs its viewer may read, by judge, as `analyze_judging` summarizes it. */
const judgingSchema = z.object({
  judges: z.array(z.object({ judge: z.string(), grades: z.number(), runs: z.number() })),
  pairs: z.array(z.object({ a: z.string(), b: z.string(), runs: z.number(), mean_diff: z.number(), mae: z.number(), r: num, rho: num })),
  retest: z.array(z.object({ judge: z.string(), runs: z.number(), grades: z.number(), sd: z.number(), same: z.number(), r: num, rho: num })),
  fleiss: z.object({ runs: z.number(), judges: z.number(), kappa: num, line: z.number() }).nullable(),
  groups: z.array(z.object({ config: z.string(), runs: z.number() })),
  reference_agreement: z.array(referenceAgreementSchema).optional(),
});
export type ReferenceAgreement = z.infer<typeof referenceAgreementSchema>;

/** One scope's model-judged invented-claim counts, as `analyze_invented_claims` reads them for the viewer. */
const claimCountsSchema = z.object({ invented: z.number(), assessed: z.number(), unknown: z.number(), rate: num });
/** Each run group's invented-claim rate over its scored runs, and the board's, from reports the viewer may read. */
const inventedClaimsSchema = z.object({ configs: z.array(claimCountsSchema.extend({ config: z.string() })), total: claimCountsSchema });

/** What a frontier card draws for a run group: its mean reward against its cost or time, over *tasks* tasks, which are the
    ones every ranked run group has both for when *shared*. */
const frontierPointSchema = z.object({ value: z.number(), reward: z.number(), ci_low: num, ci_high: num, tasks: z.number(), shared: z.boolean() });

/** What the board-wide part holds for a page that opens without the cells (`analyze_parts.FIRST_VIEW`, ADR-0089): each measure's cell
    count and range, each run group's frontier task counts, and one digest over every part loaded later. */
const firstViewSchema = z.object({
  cell_range: z.record(z.string(), z.object({ n: z.number(), low: z.number(), high: z.number() })),
  frontier_tasks: z.record(z.string(), z.object({ reward: z.number(), cost: z.number(), wall: z.number() })),
  later: z.string(),
});
const taskFieldSchema = z.array(z.object({ key: z.string(), task: z.string(), mean: num, ...spread }));
// Per run group, each tool name and MCP server its read traces called; a board built before it has none.
const toolNamesSchema = z.array(z.object({ config: z.string(), kind: z.enum(["tool", "server"]), name: z.string(), class: z.string().optional(),
  calls: z.number(), trials: z.number(), traced: z.number(), per_trial: z.number() })).optional();
/** Each run group's cell means and counts: per measure, one of each at its task's place, null where it has no cell. */
const taskValuesSchema = z.record(z.string(), z.object({ tasks: z.array(z.string()),
  mean: z.record(z.string(), z.array(num)), n: z.record(z.string(), z.array(num)) }));

/** One stored board, of a custom group, a public dataset or a model setup (`kind: "model"`), as `analyze_stats` writes it. */
export const boardSchema = z.object({
  group: z.object({ id: z.string(), name: z.string(), partition_id: z.string(), revision: z.string().nullable(), default: z.boolean().optional(), kind: z.enum(["public", "custom", "model"]).optional() }),
  configurations: z.array(configurationSchema),
  metrics: z.array(metricSchema),
  // `task` is the `org/name` key every cell and statistic uses; `name` is what the page shows.
  tasks: z.array(z.object({ task: z.string(), org: z.string().nullable(), name: z.string(), case: z.string().nullable() })),
  cells: z.array(z.object({ config: z.string(), task: z.string(), key: z.string(), mean: z.number(), n: z.number(), lo: num, hi: num, sd: num })),
  // Each run group's one-round usage with its retried attempts' spend beside it; a board stored before
  // it, or with retries inside its totals, has none until its rebuild.
  // Figures by each task's taxonomy sector (`analyze_sectors`); a board built before them has none.
  sectors: sectorsSchema.optional(),
  tool_names: toolNamesSchema,
  usage: z.object({
    rounds: z.array(z.object({ config: z.string(), key: z.string(), total: z.number(), tasks: z.number(),
      retried: z.number().optional(), retried_tasks: z.number().optional() })),
  // Review finding (PR 1418, a round with `retried` but no `retried_tasks`) does not hold: `usage_totals`
  // writes both keys in one dict and no build before it wrote either, so a stored round has both or
  // neither (production, read-only, 2026-11-02: 13 boards with neither, none with one). `retried` alone
  // tells an old round from a current one; the server names both so a later field marks old boards too.
  }).optional().transform((u) => (u?.rounds.every((r) => r.retried !== undefined) ? u : undefined)),
  // The run groups the field statistics compare and how many tasks they all share; a board stored before it has none.
  compared: z.object({ configs: z.array(z.string()), tasks: z.number() }).optional(),
  // Present on the replica's boards that open without their cells; `withLater` adds the values when a card needs them.
  first_view: firstViewSchema.optional(),
  // Present on boards built under complete-rounds-only Analyze eligibility (STA-867).
  full_rounds: z.boolean().optional(),
  // Present on boards whose gap intervals match the Holm p and whose Rasch errors are against the group average (STA-1231).
  matched_intervals: z.boolean().optional(),
  // Present on boards whose strong and weak marks come from the shuffle test (STA-1281).
  shuffled_marks: z.boolean().optional(),
  configs: z.array(z.object({ config: z.string(), key: z.string(), value: num, mean: num, sd: num, ci_low: num, ci_high: num, attempts: num, ...spread })),
  pairs: z.array(z.object({ key: z.string(), a: z.string(), b: z.string(), delta: num, a_wins: z.number(), b_wins: z.number(), ties: z.number() })),
  outcomes: z.array(z.object({ config: z.string(), outcome_class: z.string(), no_answer: z.boolean(), refusal: z.boolean().optional().default(false), fclass: z.string().nullable(), trials: z.number() })),
  task_field: taskFieldSchema,
  frontier: z.array(z.object({ config: z.string(), reward: num, cost: num, wall: num, cost_frontier: z.boolean(), time_frontier: z.boolean(), cost_per_tenth: num,
    // Null for a run group whose measure covers under half of its scored tasks; a board stored before STA-1223 has none.
    points: z.object({ cost: frontierPointSchema.nullable(), wall: frontierPointSchema.nullable() }).optional() })),
  metric_field: z.array(z.object({ key: z.string(), ...spread })),
  stats: z.object({
    config: z.record(z.string(), configStatsSchema),
    pairs: z.array(statPairSchema),
    omnibus: omnibusSchema.nullable(),
    ranks: z.record(z.string(), z.object({ point: z.number(), low: z.number(), high: z.number(), p_first: z.number() })),
    tiers: z.record(z.string(), z.number()),
    tasks: z.array(z.object({ task: z.string(), field_mean: num, spread: num, discrimination: num, discrimination_significant: z.boolean().optional(), snr: num.optional(), saturated: z.boolean() })),
    irt_ability: z.record(z.string(), z.object({ ability: num, se: num, tasks: z.number().optional() })),
    irt_difficulty: z.record(z.string(), z.object({ difficulty: num, se: num })),
    pass_taus: z.array(z.number()),
    regrades: z.object({ regraded: z.number(), graded: z.number() }),
    judging: judgingSchema.nullable().optional(),
    invented_claims: inventedClaimsSchema.nullable().optional(),
  }),
});

const agreementSchema = z.object({ n: z.number(), pearson: num, spearman: num, kendall: num, kendall_p: num, mean_abs_gap: num });
/** One benchmark's stored judge pairing, as `judge_agreement` writes it: every two graders of a
    case, each run group's mean on the cases both graded (`config` is the row id), and each case. */
export const judgeSchema = z.object({
  pairs: z.array(z.object({
    a: z.string(), b: z.string(),
    configs: z.array(z.object({ config: z.string(), a: num, b: num })),
    cases: z.array(z.tuple([num, num])),
    config_level: agreementSchema.nullable(),
    case_level: agreementSchema.nullable(),
  })),
});

/** A stored board's live state without its document: the ids its parts carry, the score flags and
    the viewer's regrade counts, read again when the replica shows a part or the mark change. */
const statusSchema = z.object({
  board_id: z.string(), judge_board_id: z.string().nullable(), computed_at: z.string(),
  scores_updating: z.boolean(), scores_stale: z.boolean(), regrades: z.object({ regraded: z.number(), graded: z.number() }),
  // The board is held for a run still going; a viewer Zero does not serve reads it here.
  run_in_progress: z.boolean().optional(),
  judging: judgingSchema.nullable().optional(),
  invented_claims: inventedClaimsSchema.nullable().optional(),
  // Whether Zero serves this viewer the board and its pairing; otherwise the page reads REST at once.
  replicated: z.boolean(),
  // A group saved or published whose first board is not built yet: only its mark is stored.
  building: z.boolean().default(false),
});
/** A shared selection's answer still owed: the API checked no status and read no board. */
const pendingSchema = z.strictObject({ kind: z.literal("pending") });
const setupStatusSchema = statusSchema.or(z.strictObject({ kind: z.literal("refused"), detail: z.string() }));
const responseSchema = statusSchema.omit({ regrades: true, judging: true, invented_claims: true, replicated: true, building: true }).extend({ board: boardSchema, judge: judgeSchema.nullable() });

/** A stored board, with the task values `withLater` has added; no document holds them, so its schema drops a stray part. */
export type Board = z.infer<typeof boardSchema> & { task_values?: z.infer<typeof taskValuesSchema> };
export type BoardJudge = z.infer<typeof judgeSchema>;
export type BoardRead = Omit<z.infer<typeof responseSchema>, "board"> & { board: Board };
export type BoardStatus = z.infer<typeof statusSchema>;
export type BoardPending = z.infer<typeof pendingSchema>;
export type BoardMetric = Board["metrics"][number];
export type BoardConfiguration = Board["configurations"][number];

/** Where a stored board lives on a custom benchmark or a public dataset: one leaderboard group partition
    (a dataset's groups each have one), or one saved model setup's board over its groups. */
export type BoardSource = { kind: "custom" | "dataset"; id: string;
  /** A published live custom benchmark, whose selections may have one answer stored for every signed-in reader. */
  shared?: boolean } & ({ groupId: string; partitionId: string | null } | { settingsId: string });

/** The part of a board's query keys that names it within its benchmark or dataset. */
export const boardSourceKey = (source: BoardSource): readonly (string | null)[] =>
  "settingsId" in source ? ["model-setup", source.settingsId] : [source.groupId, source.partitionId];

/** The query key prefix of every stored board of one benchmark or dataset, for reads and their invalidation. */
export const analyzeBoardKey = (userId: string, sourceId: string) => ["analyze-board", userId, sourceId] as const;

/** One board route of *source* (`""` the board, or a named read of it), through its kind's API client. */
async function boardJson(source: BoardSource, route: "" | "/status" | "/new-trials", signal: AbortSignal): Promise<unknown> {
  const params = new URLSearchParams("settingsId" in source ? { settings_id: source.settingsId } : { group_id: source.groupId });
  if (route === "/status" && "settingsId" in source) params.set("include_refusal", "true");
  if (route === "/status" && source.kind === "custom" && source.shared) params.set("include_pending", "true");
  if ("partitionId" in source && source.partitionId) params.set("partition_id", source.partitionId);
  if (source.kind === "dataset") return datasetJson(`/datasets/${encodeURIComponent(source.id)}/analyze${route}?${params}`, signal);
  return fetchCustomBenchmarkJson(`/custom-benchmarks/${source.id}/analyze${route}?${params}`, { signal });
}

/** A group's stored board (its default partition when none is named) and its judge pairing. */
export async function fetchAnalyzeBoard(source: BoardSource, signal: AbortSignal): Promise<BoardRead> {
  return responseSchema.parse(await boardJson(source, "", signal));
}

/** Read the board's status, keeping the source's refusal error for an unavailable setup; a shared source may read pending. */
export async function fetchAnalyzeBoardStatus(source: BoardSource, signal: AbortSignal): Promise<BoardStatus | BoardPending> {
  const status = ("settingsId" in source ? setupStatusSchema : statusSchema).or(pendingSchema).parse(await boardJson(source, "/status", signal));
  if ("kind" in status && status.kind === "pending") return status;
  if ("kind" in status) {
    const RequestError = source.kind === "dataset" ? DatasetRequestError : CustomBenchmarkRequestError;
    throw new RequestError(status.detail, 404);
  }
  return status;
}

const newTrialsSchema = z.object({
  trial_ids: z.array(z.string()),
  launch_job_ids: z.array(z.string()),
  launch_trial_ids: z.array(z.string()),
});

/** A board's trials no report this viewer reads has read, and which a launch of theirs may name. */
export async function fetchBoardNewTrials(source: BoardSource, signal: AbortSignal): Promise<z.infer<typeof newTrialsSchema>> {
  return newTrialsSchema.parse(await boardJson(source, "/new-trials", signal));
}


/** The reserved part that marks a board stale (the API's `analyze_parts.MARK`); it is no part of the document. */
export const BOARD_MARK = '["stale"]';
/** Whether a board's replicated parts include its stale mark. */
export const isMarked = (parts: readonly Pick<BoardPart, "part">[]): boolean => parts.some((p) => p.part === BOARD_MARK);
// Review (unchecked cast of the replicated value) does not hold: `?.why` reads undefined from any
// value that is no object with that key, so a malformed mark reads as not held, the status read's answer.
/** Whether the mark is a score mark: a run is still going, and the board's statistics wait for its end. */
export const isHeldForRun = (parts: readonly Pick<BoardPart, "part" | "content">[]): boolean =>
  parts.some((p) => p.part === BOARD_MARK && (p.content as { why?: string } | null)?.why === "score");
/** The parts that make up a board's document, the mark left out. */
export const documentParts = <T extends Pick<BoardPart, "part">>(parts: readonly T[]): T[] => parts.filter((p) => p.part !== BOARD_MARK);
/** Whether the parts hold a built document: a group just saved holds only its mark until its first rebuild. */
export const isBuilt = (parts: readonly Pick<BoardPart, "part">[]): boolean => parts.some((p) => p.part === BOARD_PART);

/** Whether a board holds each task's values, or was read whole with its cells. */
export const hasTaskValues = (board: Pick<Board, "first_view" | "task_values">): boolean => !board.first_view || !!board.task_values;

/** The document a board's parts assemble to, as the API's `analyze_parts.assemble` builds it: a
    part named with keys is a run of its section's rows, `board` the rest. */
export function assembleBoard(parts: readonly Omit<BoardPart, "digest">[]): Record<string, unknown> {
  const document: Record<string, unknown> = {};
  const runs = new Map<string, [string, unknown[]][]>();
  for (const { part, content } of documentParts(parts)) {
    const [section, ...keys] = JSON.parse(part) as string[];
    if (section === "board") Object.assign(document, content);
    else if (keys.length) {
      let bucket = runs.get(section);
      if (!bucket) {
        bucket = [];
        runs.set(section, bucket);
      }
      bucket.push([part, content as unknown[]]);
    }
    else document[section] = content;
  }
  // Rows join by key, so a split section's order is only made the same as the API's.
  for (const [section, named] of runs) document[section] = named.sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0)).flatMap(([, rows]) => rows);
  return document;
}

/** A replicated grant's stored status as a status read, or undefined when it does not parse; Zero serves its parts. */
export const sharedStatus = (stored: unknown): BoardStatus | undefined => {
  const parsed = statusSchema.safeParse(stored && typeof stored === "object" ? { ...stored, replicated: true } : stored);
  return parsed.success ? parsed.data : undefined;
};

/** The board statistics a status read counts for its viewer, which no stored part holds; a field the
    read left out is left out here too, so it never blanks the board's own. */
export const viewerStats = ({ regrades, judging, invented_claims }: BoardStatus) => ({
  regrades, ...(judging === undefined ? {} : { judging }), ...(invented_claims === undefined ? {} : { invented_claims }) });

/** Whether two reads of a board hold the same statistics; a first view leaves out the parts that load later, and both leave out the viewer's own counts. */
export const sameStatistics = (a: BoardRead, b: BoardRead): boolean => {
  const later = Boolean(a.board.first_view || b.board.first_view);
  const [first, second] = [a, b].map(/** One read's statistics as text, its keys in one order. */ ({ board, judge }) => hashKey([{ ...board,
    first_view: undefined, ...(later ? { cells: undefined, task_field: undefined, tool_names: undefined } : {}), task_values: undefined,
    stats: { ...board.stats, regrades: undefined, judging: undefined, invented_claims: undefined } }, judge]));
  return first === second;
};

/** A board and judge pairing assembled from their replicated parts, with the viewer's regrade
    counts from the status read, checked as the REST read is. */
export function boardFromParts(status: BoardStatus, board: readonly BoardPart[], judge: readonly BoardPart[] | null): BoardRead | undefined {
  if (status.building || !isBuilt(board) || (judge && !isBuilt(judge))) return undefined;
  const document = assembleBoard(board);
  return responseSchema.parse({
    ...status,
    board: { ...document, stats: { ...(document.stats as object), ...viewerStats(status) } },
    judge: judge ? assembleBoard(judge) : null,
  });
}

/** *read*, opened from its first view, with the parts loaded after it: each run group's task values, the field medians and the tool names. */
export function withLater(read: BoardRead, parts: readonly BoardPart[]): BoardRead {
  // Review finding (a build with no tool names throws here), shown invalid: `toolNamesSchema` is optional, and the page
  // reads a missing list as an empty one; "draws the same page for a build that read no tool call" holds it.
  const later = laterParts(parts).map((p) => ({ ...p, keys: JSON.parse(p.part) as string[] }));
  const { task_field = [], tool_names } = assembleBoard(later.filter(({ keys }) => keys[0] !== "task_values"));
  return { ...read, board: { ...read.board, task_field: taskFieldSchema.parse(task_field), tool_names: toolNamesSchema.parse(tool_names),
    task_values: taskValuesSchema.parse(Object.fromEntries(later.flatMap(({ keys, content }) => (keys[0] === "task_values" ? [[keys[1], content]] : [])))) } };
}
