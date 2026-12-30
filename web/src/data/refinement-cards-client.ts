import { z } from "zod";

import { datasetJson } from "./dataset-client";
import { launchOf, roundSchema, stagesOf, type BatchLaunch, type RefinementStage } from "./refinement-client";

const cardId = z.string().regex(/^[a-z0-9][a-z0-9_.-]*$/u);
const time = z.string().refine(/** Check that the wire time can be displayed. */ (value) => Number.isFinite(Date.parse(value)));
const cardSchema = z.object({
  workflow: cardId,
  work_run: cardId.nullable(),
  tree: cardId,
  created_at: time.nullable(),
  rounds: z.array(cardId).min(1),
  latest: cardId,
  form_saved_at: time.optional(),
  agent_session: z.object({ id: cardId, cli: cardId }).optional(),
});
const documentSchema = z.object({
  format: z.literal(1),
  cards: z.array(cardSchema),
  card_texts: z.array(z.object({ round: cardId, title: z.string().optional(), goal: z.string().optional() })),
  rounds: z.array(roundSchema.pick({ id: true, workflow: true, status: true, stages: true, failure: true, launch_phase: true, pid: true })),
});

/** The signed card list is scoped to one viewer. */
export const refinementCardsKey = (viewer: string) => ["refinement-cards", viewer] as const;

/** A build named by the card, with its supplied status and stages. */
interface CardRound extends BatchLaunch {
  readonly id: string;
  readonly status: string;
  readonly stages: readonly RefinementStage[];
  readonly failure: string | undefined;
}

/** One signed service card and the builds supplied for its workflow. */
export interface RefinementCard {
  readonly workflowId: string;
  readonly workRun: string | null;
  readonly tree: string;
  readonly createdAt: string | null;
  readonly title: string | undefined;
  readonly goal: string | undefined;
  readonly formSavedAt: string | undefined;
  readonly agentSession: { readonly id: string; readonly cli: string } | undefined;
  readonly selected: CardRound;
  readonly rounds: readonly CardRound[];
}

/** Index rows from one document and refuse an ambiguous identifier. */
function byId<T>(rows: readonly T[], idOf: (row: T) => string): Map<string, T> {
  const index = new Map(rows.map((row) => [idOf(row), row]));
  if (index.size !== rows.length) throw new Error("Duplicate records in refinement card document.");
  return index;
}

/** Decode cards before combining batches, so text and round IDs stay in their own document. */
function cardsOf(document: z.infer<typeof documentSchema>): RefinementCard[] {
  const rounds = byId(document.rounds, (round) => round.id);
  const texts = byId(document.card_texts, (text) => text.round);
  const placed = new Set<string>();
  return document.cards.map((card) => {
    const builds = card.rounds.map((id) => {
      const round = rounds.get(id);
      if (round?.workflow !== card.workflow || placed.has(id)) {
        throw new Error("Refinement card round does not match its workflow and card.");
      }
      placed.add(id);
      return { id, ...launchOf(round), status: round.status, stages: stagesOf(round.stages), failure: round.failure?.summary };
    });
    const selected = builds.find((round) => round.id === card.latest);
    if (!selected) throw new Error("Refinement card has no matching selected round.");
    const text = texts.get(selected.id);
    return {
      workflowId: card.workflow, workRun: card.work_run, tree: card.tree, createdAt: card.created_at,
      title: text?.title, goal: text?.goal, formSavedAt: card.form_saved_at, agentSession: card.agent_session,
      selected, rounds: builds,
    };
  });
}

/** Interleave batches by the hosted service's descending wire timestamp, with null last. */
function newestFirst(left: RefinementCard, right: RefinementCard): number {
  // The service compares these strings, including their offsets and sub-millisecond precision.
  const leftAt = left.createdAt ?? "";
  const rightAt = right.createdAt ?? "";
  if (leftAt === rightAt) return 0;
  return leftAt < rightAt ? 1 : -1;
}

/** Read the viewer's signed list in one app request. */
export async function fetchRefinementCards(signal?: AbortSignal): Promise<RefinementCard[]> {
  const documents = z.array(documentSchema).parse(await datasetJson("/refinement/refinements", signal));
  return documents.flatMap(cardsOf).sort(newestFirst);
}
