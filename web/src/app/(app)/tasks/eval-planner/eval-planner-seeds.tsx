import { Chip } from "@/components/ui/chip";
import { Tile, TileGrid } from "@/components/ui/tile-grid";
import type { EvalPlan } from "@/data/eval-planner-client";

/**
 * Read-only Seeds & Grabbers matrix for one stored draft.
 * The parent owns fetching and the brief action.
 */
export function EvalPlannerSeeds({
  plan,
  onOpenSeedBrief,
}: {
  plan: EvalPlan;
  onOpenSeedBrief?: () => void;
}) {
  const seed = recordOf(plan, "seed_plan");
  return (
    <section className="grid min-w-0 gap-3" aria-label="Seeds and grabbers">
      {onOpenSeedBrief ? (
        <button type="button" className="button-primary justify-self-start" onClick={onOpenSeedBrief}>
          Open seed brief
        </button>
      ) : null}
      {seed ? <SeedMatrix seed={seed} /> : <p className="font-mono text-[11px] text-faint">No seed plan on this draft.</p>}
    </section>
  );
}

/** Capture-policy counts `build_seed_plan` returns beside the collector totals. */
const POLICY_COUNTS: ReadonlyMap<string, string> = new Map([
  ["reconstructible_at_commit", "Reconstructible at commit"],
  ["non_rewindable_live_capture", "Non-rewindable"],
  ["snapshot_or_migrations", "Snapshot or migrations"],
  ["synthetic_or_scripted", "Synthetic or scripted"],
  ["har_recorded_seed", "HAR recorded"],
  ["stateless", "Stateless"],
]);

/** Statuses `build_seed_plan` marks ready, against `needs_script`. */
export const READY: ReadonlySet<string> = new Set(["ready_detected", "ready_builtin", "synthetic_fixture"]);

/** Schedule, collector counts and warnings from one seed record. */
function SeedMatrix({ seed }: { seed: Record<string, unknown> }) {
  const counts = recordOf(seed, "counts");
  const collectorCounts = countLine(counts);
  const warnings = stringsOf(seed, "warnings");
  return (
    <>
      <TileGrid aria-label="Seed summary">
        <Tile className="gap-1 p-4">
          <p className="font-mono text-[11px] text-faint">Schedule</p>
          <p className="text-sm">{textOf(seed, "recommended_schedule")}</p>
        </Tile>
        {collectorCounts !== null ? (
          <Tile className="gap-1 p-4">
            <p className="font-mono text-[11px] text-faint">Collectors</p>
            <p className="text-sm tabular-nums">{collectorCounts}</p>
          </Tile>
        ) : null}
        <Tile className="gap-2 p-4">
          <p className="font-mono text-[11px] text-faint">Warnings</p>
          {warnings.map((warning, index) => (
            <p key={index} className="text-sm text-warn">
              {warning}
            </p>
          ))}
        </Tile>
      </TileGrid>
      <PolicyCounts counts={counts} />
      <GrabberRows seed={seed} />
    </>
  );
}

/** Show the capture policies with finite counts. */
function PolicyCounts({ counts }: { counts: Record<string, unknown> | null }) {
  const present = [...POLICY_COUNTS]
    .map(([key, label]) => ({ key, label, count: finiteNumberOf(counts, key) }))
    .filter(({ count }) => count !== null);
  if (present.length === 0) return null;
  return (
    <TileGrid aria-label="Capture policies">
      {present.map(({ key, label, count }) => (
        <Tile key={key} className="gap-1 p-4">
          <p className="font-mono text-[11px] text-faint">{label}</p>
          <p className="text-sm tabular-nums">{count}</p>
        </Tile>
      ))}
    </TileGrid>
  );
}

/** Collector rows, then checklist rows for a component no collector covers. */
function GrabberRows({ seed }: { seed: Record<string, unknown> }) {
  const collectors = objectsOf(seed, "collectors");
  const collectorIds = new Set(collectors.map((row) => textOf(row, "node_id")).filter(Boolean));
  const uncovered = objectsOf(seed, "extractor_checklist").filter(
    (row) => !collectorIds.has(textOf(row, "collector_id")),
  );
  if (collectors.length === 0 && uncovered.length === 0) {
    return <p className="font-mono text-[11px] text-faint">No grabbers on this seed plan.</p>;
  }
  return (
    <TileGrid as="ul" aria-label="Grabbers">
      {collectors.map((row, index) => (
        <GrabberTile key={`collector:${index}`} row={collectorRow(row)} />
      ))}
      {uncovered.map((row, index) => (
        <GrabberTile key={`checklist:${index}`} row={checklistRow(row)} />
      ))}
    </TileGrid>
  );
}

/** One grabber: target, timing, status and the capture notes, all as text. */
function GrabberTile({ row }: { row: Grabber }) {
  const tone = READY.has(row.status) ? "ok" : "warn";
  return (
    <Tile as="li" className="gap-2 p-4">
      <div className="flex items-center justify-between gap-2">
        <p className="text-sm font-semibold">{row.target}</p>
        <Chip tone={tone}>{row.status}</Chip>
      </div>
      <p className="font-mono text-[11px] text-muted">{row.timing}</p>
      <Fact label="Artifacts" values={row.artifacts} />
      <Fact label="Sanitization" values={row.sanitization ? [row.sanitization] : []} />
      <Fact label="Files" values={row.files} />
      <Fact label="Env vars" values={row.envVars} />
      <Fact label="Open questions" values={row.questions} />
    </Tile>
  );
}

/** One labelled list of inert text. An empty list renders nothing. */
function Fact({ label, values }: { label: string; values: string[] }) {
  if (values.length === 0) return null;
  return (
    <div>
      <p className="font-mono text-[11px] text-faint">{label}</p>
      <ul>
        {values.map((value, index) => (
          <li key={index} className="text-sm">
            {value}
          </li>
        ))}
      </ul>
    </div>
  );
}

/** The visible fields of one grabber row. */
interface Grabber {
  target: string;
  timing: string;
  status: string;
  artifacts: string[];
  sanitization: string;
  files: string[];
  envVars: string[];
  questions: string[];
}

/** A collector dict from `build_seed_plan`. */
function collectorRow(row: Record<string, unknown>): Grabber {
  const clues = recordOf(row, "fact_finding");
  return {
    target: textOf(row, "target_label") || textOf(row, "label"),
    timing: textOf(row, "timing"),
    status: textOf(row, "status"),
    artifacts: stringsOf(row, "artifacts"),
    sanitization: textOf(row, "sanitization"),
    files: stringsOf(clues, "files"),
    envVars: stringsOf(clues, "env_vars"),
    questions: stringsOf(clues, "questions"),
  };
}

/** A checklist row for a stateful component that has no collector. */
function checklistRow(row: Record<string, unknown>): Grabber {
  const clues = recordOf(row, "fact_finding");
  return {
    target: textOf(row, "target_label"),
    timing: textOf(row, "timing"),
    status: textOf(row, "status"),
    artifacts: [textOf(row, "grab_step"), textOf(row, "extract_step")].filter(Boolean),
    sanitization: "",
    files: stringsOf(clues, "files"),
    envVars: stringsOf(clues, "env_vars"),
    questions: stringsOf(clues, "questions"),
  };
}

/** Format the summary when the service supplied all three finite collector counts. */
function countLine(counts: Record<string, unknown> | null): string | null {
  const total = finiteNumberOf(counts, "collectors_total");
  const ready = finiteNumberOf(counts, "collectors_ready");
  const missing = finiteNumberOf(counts, "collectors_missing");
  if (total === null || ready === null || missing === null) return null;
  return `${total} / ${ready} ready / ${missing} missing`;
}

/** A named object on a record, or null when the key is absent or not an object. */
function recordOf(source: object | null, key: string): Record<string, unknown> | null {
  if (!source || !Object.hasOwn(source, key)) return null;
  const value = (source as Record<string, unknown>)[key];
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  return value as Record<string, unknown>;
}

/** A named string, or empty when the key is absent or not a string. */
function textOf(source: object | null, key: string): string {
  if (!source || !Object.hasOwn(source, key)) return "";
  const value = (source as Record<string, unknown>)[key];
  return typeof value === "string" ? value : "";
}

/** A named list of strings, dropping entries that are not strings. */
function stringsOf(source: object | null, key: string): string[] {
  if (!source || !Object.hasOwn(source, key)) return [];
  const value = (source as Record<string, unknown>)[key];
  if (!Array.isArray(value)) return [];
  return value.filter((item): item is string => typeof item === "string");
}

/** Read a finite count or return null. */
function finiteNumberOf(source: object | null, key: string): number | null {
  if (!source || !Object.hasOwn(source, key)) return null;
  const value = (source as Record<string, unknown>)[key];
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/** The object entries of a named list, dropping entries that are not objects. */
function objectsOf(source: object, key: string): Record<string, unknown>[] {
  if (!Object.hasOwn(source, key)) return [];
  const value = (source as Record<string, unknown>)[key];
  if (!Array.isArray(value)) return [];
  return value.filter(
    (item): item is Record<string, unknown> => Boolean(item) && typeof item === "object" && !Array.isArray(item),
  );
}
