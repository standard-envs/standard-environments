import { z } from "zod";
import {
  datasetLeaderboardFromWire,
  type DatasetLeaderboardPage,
  type DatasetLeaderboardQuery,
} from "@/data/dataset-client";

const publicRowSchema = z.object({
  contributor_shares: z.array(z.object({
    user_id: z.string().nullable(), attributed: z.boolean(), task_count: z.number(),
  })),
  round_key: z.object({
    config_digest: z.string(), round_pool: z.string(), round_number: z.number(),
  }).optional(),
}).passthrough();

type Row = {
  readonly publicRow?: unknown;
  readonly roundId?: string | null;
  readonly completedRound?: { readonly latestAnalysisId?: string | null } | null;
  readonly missingOrdinals?: readonly number[] | null;
};
type Header = {
  readonly taskCount?: number | null;
  readonly completeRoundCount: number;
  readonly scoresUpdating: boolean;
  readonly scoresStale: boolean;
  readonly completedRows: readonly Row[];
  readonly incompleteRows: readonly Row[];
};
type Member = {
  readonly ordinal: number;
  readonly taskId: string;
  readonly org: string;
  readonly name: string;
  readonly version: number;
};
type Options = {
  readonly names: ReadonlyMap<string, string | null>;
  readonly members: readonly Member[];
  readonly query?: DatasetLeaderboardQuery;
};

/** Fill the contributor labels that REST resolves when it reads a stored row. */
function publicRow(row: Row, names: Options["names"]) {
  const { contributor_shares, ...value } = publicRowSchema.parse(row.publicRow);
  return {
    ...value,
    contributors: contributor_shares.map((share) => ({
      name: share.attributed ? (share.user_id && names.get(share.user_id)?.trim()) || "Contributor" : "Imported",
      task_count: share.task_count,
    })),
  };
}

/** Compare a held public key with the key already serialized in an incomplete row. */
function matchesHeld(row: ReturnType<typeof publicRow>, held: DatasetLeaderboardQuery["heldRound"]): boolean {
  return !!held && !!row.round_key && row.round_key.config_digest === held.config_digest
    && row.round_key.round_pool === held.round_pool && row.round_key.round_number === held.round_number;
}

// Review: M1 supplies only this pure mapper; X1 owns the subscription and X2 the page wiring.
// REST remains the reader until those slices are integrated (STA-1020).
/** Map a published Zero board and its current missing-task window to the REST client shape. */
export function zeroDatasetRoundsToPage(header: Header, { names, members, query = {} }: Options): DatasetLeaderboardPage | undefined {
  if (header.taskCount == null) return undefined;
  const showCompleted = query.section !== "progress";
  const showProgress = query.section !== "completed";
  const incomplete = showProgress ? header.incompleteRows.map((row) => publicRow(row, names)) : [];
  const heldIndex = incomplete.findIndex((row) => matchesHeld(row, query.heldRound));
  const requestedOffset = query.incompleteOffset ?? 0;
  const index = heldIndex >= 0 ? heldIndex : requestedOffset;
  const selected = incomplete[index];
  const source = header.incompleteRows[index];
  const missingLimit = query.missingLimit ?? 20;
  const missingOffset = query.missingOffset ?? 0;
  let progress = null;
  if (selected && source) {
    if (!source.missingOrdinals) return undefined;
    const wanted = source.missingOrdinals.slice(missingOffset, missingOffset + missingLimit);
    const byOrdinal = new Map(members.map((member) => [member.ordinal, member]));
    if (byOrdinal.size !== members.length || members.length !== wanted.length || wanted.some((ordinal) => !byOrdinal.has(ordinal))) return undefined;
    progress = {
      ...selected,
      missing_task_total: source.missingOrdinals.length,
      missing_task_limit: missingLimit,
      missing_task_offset: missingOffset,
      missing_tasks: wanted.map((ordinal) => {
        const member = byOrdinal.get(ordinal)!;
        return { task_id: member.taskId, name: `${member.org}/${member.name}`, task_version: member.version };
      }),
    };
  }
  const offset = query.offset ?? 0;
  const completedRows = query.limit == null ? header.completedRows.slice(offset) : header.completedRows.slice(offset, offset + query.limit);
  return datasetLeaderboardFromWire({
    items: showCompleted ? completedRows.map((row) => ({
      ...publicRow(row, names), round_id: row.roundId ?? null, latest_analysis_id: row.completedRound?.latestAnalysisId ?? null,
    })) : [],
    total: showCompleted ? header.completeRoundCount : 0,
    limit: query.limit ?? Math.max(1, header.completedRows.length),
    offset,
    task_count: header.taskCount,
    incomplete_round_total: incomplete.length,
    incomplete_round_offset: selected ? index : requestedOffset,
    nearest_incomplete_round: progress,
    scores_updating: header.scoresUpdating,
    scores_stale: header.scoresStale,
    // Review: definition mark insert/update queues the board (withdrawal migration:203-218),
    // settlement unpublishes it (:360-385), and datasets.rounds filters published headers
    // (queries.ts:762-770), so a marked board is not supplied to this mapper.
    building: false,
  });
}
