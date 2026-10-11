/** Published analyses of completed rounds: the report a plugin wrote about a round. */
import { z } from "zod";

import {
  datasetJson,
  manifestEntryFromWire,
  manifestEntryWireSchema,
  taskFileFromWire,
  taskFileWireSchema,
  type ManifestEntry,
  type TaskFile,
} from "./dataset-client";

export interface RoundAnalysis {
  readonly analysisId: string;
  readonly roundId: string;
  readonly roundRevision: number;
  readonly currentRevision: number;
  /** True once the round's members changed after the revision this read. */
  readonly stale: boolean;
  /** Null while an in-app launch runs; it has no report yet. */
  readonly fileCount: number | null;
  readonly producer: string;
  readonly model: string | null;
  readonly author: string;
  readonly createdAt: string;
}

export interface RoundAnalysisDetail extends RoundAnalysis {
  readonly datasetId: string;
  readonly configDigest: string;
  readonly roundNumber: number;
  /** The file the analysis opens on, at the root of its tree. */
  readonly entryFile: string;
  readonly files: readonly ManifestEntry[];
}

const roundAnalysisWireSchema = z.object({
  analysis_id: z.string().uuid(),
  round_id: z.string().uuid(),
  round_revision: z.number().int().positive(),
  current_revision: z.number().int().positive(),
  stale: z.boolean(),
  file_count: z.number().int().positive().nullable(),
  producer: z.string().min(1),
  model: z.string().nullable(),
  author: z.string(),
  created_at: z.string().datetime({ offset: true }),
});

const roundAnalysisDetailWireSchema = roundAnalysisWireSchema.extend({
  dataset_id: z.string().uuid(),
  config_digest: z.string(),
  round_number: z.number().int().positive(),
  entry_file: z.string().min(1),
  files: z.array(manifestEntryWireSchema),
});

/** One analysis's wire form, mapped to the client's names. */
function roundAnalysisFromWire(wire: z.infer<typeof roundAnalysisWireSchema>): RoundAnalysis {
  return {
    analysisId: wire.analysis_id,
    roundId: wire.round_id,
    roundRevision: wire.round_revision,
    currentRevision: wire.current_revision,
    stale: wire.stale,
    fileCount: wire.file_count,
    producer: wire.producer,
    model: wire.model,
    author: wire.author,
    createdAt: wire.created_at,
  };
}

/** One published analysis of a round, with every file it holds. */
export async function fetchRoundAnalysis(
  analysisId: string,
  signal?: AbortSignal,
): Promise<RoundAnalysisDetail> {
  const wire = roundAnalysisDetailWireSchema.parse(
    await datasetJson(`/round-analyses/${encodeURIComponent(analysisId)}`, signal),
  );
  return {
    ...roundAnalysisFromWire(wire),
    datasetId: wire.dataset_id,
    configDigest: wire.config_digest,
    roundNumber: wire.round_number,
    entryFile: wire.entry_file,
    files: wire.files.map(manifestEntryFromWire),
  };
}

/** Every analysis of a round, newest first. */
export async function fetchRoundAnalyses(
  roundId: string,
  signal?: AbortSignal,
): Promise<RoundAnalysis[]> {
  const wire = z.array(roundAnalysisWireSchema).parse(
    await datasetJson(`/rounds/${encodeURIComponent(roundId)}/analyses`, signal),
  );
  return wire.map(roundAnalysisFromWire);
}

/** One bounded UTF-8 file of a published analysis. */
export async function fetchRoundAnalysisFile(
  analysisId: string,
  path: string,
  signal?: AbortSignal,
): Promise<TaskFile> {
  const query = new URLSearchParams({ path });
  return taskFileFromWire(taskFileWireSchema.parse(
    await datasetJson(`/round-analyses/${encodeURIComponent(analysisId)}/files/content?${query}`, signal),
  ));
}
