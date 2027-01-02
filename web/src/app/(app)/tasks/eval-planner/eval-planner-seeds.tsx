"use client";

import Link from "next/link";

import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { Tile, TileGrid } from "@/components/ui/tile-grid";
import type { EvalPlan, EvalPlanDetail } from "@/data/eval-planner-client";

import { useSeedChecks } from "./eval-planner-checks";
import type { DraftWrites } from "./eval-planner-writes";

/** Optional write and generation actions for the selected draft. */
type SeedsProps = {
  plan: EvalPlan;
  onOpenSeedBrief?: () => void;
  planVersion?: number;
  writes?: DraftWrites;
  reread?: (plan: string) => Promise<EvalPlanDetail | undefined>;
  onGenerateGrabber?: (targetNodeId: string) => void;
  onGenerateAllGrabbers?: () => void;
};

/** Keep pending check recovery with the draft it belongs to. */
export function EvalPlannerSeeds(props: SeedsProps) {
  return <SeedsView key={props.plan.id} {...props} />;
}

/** Render the selected draft's seed information and optional check actions. */
function SeedsView({
  plan,
  onOpenSeedBrief,
  planVersion,
  writes,
  reread,
  onGenerateGrabber,
  onGenerateAllGrabbers,
}: SeedsProps) {
  const seed = recordOf(plan, "seed_plan");
  const checks = useSeedChecks(plan.id, planVersion, writes, reread);
  return (
    <section className="grid min-w-0 gap-3" aria-label="Seeds and grabbers">
      {onOpenSeedBrief ? (
        <button type="button" className="button-primary justify-self-start" onClick={onOpenSeedBrief}>
          Open seed brief
        </button>
      ) : null}
      {seed ? <>
        <Link className="text-sm text-accent underline" href="/tasks?section=eval-library&view=artifacts&artifactSection=state-packs">Open State Packs</Link>
        <Checklist seed={seed} plan={plan} checks={checks} onGenerateGrabber={onGenerateGrabber} onGenerateAllGrabbers={onGenerateAllGrabbers} />
        <SeedMatrix seed={seed} />
      </> : <p className="font-mono text-[11px] text-faint">No seed plan on this draft.</p>}
    </section>
  );
}

/** Show the two saved verification checks for each stateful target. */
function Checklist({ seed, plan, checks, onGenerateGrabber, onGenerateAllGrabbers }: {
  seed: Record<string, unknown>; plan: EvalPlan; checks: ReturnType<typeof useSeedChecks>;
  onGenerateGrabber?: (target: string) => void; onGenerateAllGrabbers?: () => void;
}) {
  const entries = objectsOf(seed, "extractor_checklist");
  const saved = new Map(objectsOf(plan, "checks").map((row) => [textOf(row, "id"), textOf(row, "status")]));
  return <section className="grid gap-3" aria-label="State grabber checklist">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h2 className="text-sm font-semibold">State Grabber &amp; Extractor Agent Checkoff List ({entries.length})</h2>
      {onGenerateAllGrabbers && entries.some((entry) => !textOf(entry, "collector_id")) &&
        <Button type="button" variant="secondary" onClick={onGenerateAllGrabbers}>Generate missing grabber cards</Button>}
    </div>
    {checks.failure && <div role="alert" className="flex flex-wrap items-center gap-2 text-sm text-err">
      <span>{checks.failure.message}</span>
      {checks.failure.recovery === "retry" && <Button type="button" onClick={checks.retry}>Retry</Button>}
      {checks.failure.recovery === "reload" && checks.canReload && <Button type="button" disabled={checks.reloading} onClick={() => void checks.reloadLatest()}>Reload latest</Button>}
      {!checks.failure.recovery && <Button type="button" onClick={checks.dismiss}>Dismiss</Button>}
    </div>}
    {entries.length === 0 && <p className="text-sm text-muted">No active stateful components need extraction right now.</p>}
    <TileGrid>
      {entries.map((entry, index) => {
        const grab = textOf(entry, "grab_check_id");
        const extract = textOf(entry, "extract_check_id");
        const target = textOf(entry, "target_node_id");
        return <Tile key={index} className="gap-2 p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <strong>{textOf(entry, "target_label")}</strong>
            {!textOf(entry, "collector_id") && target && onGenerateGrabber &&
              <Button type="button" onClick={() => onGenerateGrabber(target)}>Generate state card</Button>}
          </div>
          <p className="text-sm text-muted">{textOf(entry, "status")} · {textOf(entry, "fidelity")} · {textOf(entry, "timing")}</p>
          {[[grab, textOf(entry, "grab_step"), "Record / grab on each run"], ...(extract !== grab ? [[extract, textOf(entry, "extract_step"), "Extract & sanitize into State Pack"]] : [])].map(([id, step, label], checkIndex) =>
            <label key={checkIndex} className="flex items-start gap-2 text-sm">
              <input type="checkbox" checked={saved.get(id) === "verified"} disabled={checks.busy || !id} onChange={() => checks.toggle(id, saved.get(id) === "verified")} />
              <span><strong>{label}:</strong> {step}</span>
            </label>)}
          <Fact label="Human state notes" values={stringsOf(entry, "expected_state_notes")} />
        </Tile>;
      })}
    </TileGrid>
  </section>;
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
const READY: ReadonlySet<string> = new Set(["ready_detected", "ready_builtin", "synthetic_fixture"]);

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
      <TemporalMatrix seed={seed} />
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
      <Fact label="Detected scripts" values={row.scripts} />
      <Fact label="Command" values={row.command ? [row.command] : []} />
      <Fact label="State pack paths" values={row.paths} />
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
  scripts: string[];
  command: string;
  paths: string[];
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
    scripts: stringsOf(row, "detected_scripts"),
    command: textOf(row, "command_hint"),
    paths: stringsOf(row, "state_pack_paths"),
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
    scripts: [], command: "", paths: [],
  };
}

/** Display stateful components that are not themselves harvesters. */
function TemporalMatrix({ seed }: { seed: Record<string, unknown> }) {
  const collectorIds = new Set(objectsOf(seed, "collectors").map((row) => textOf(row, "node_id")));
  const items = objectsOf(seed, "items").filter((row) => !collectorIds.has(textOf(row, "node_id")) && (row.stateful || textOf(row, "capture_policy") !== "stateless"));
  return <section className="surface-card min-w-0 overflow-x-auto p-4">
    <h2 className="text-sm font-semibold">Stateful Component Seed &amp; Reset Matrix ({items.length})</h2>
    <table className="w-full text-left text-sm">
      <thead><tr><th>Component</th><th>Temporal Policy</th><th>Required Seed Artifacts</th><th>Connector &amp; Capture Strategy</th><th>Reset &amp; Cross-Service Couplings</th></tr></thead>
      <tbody>{items.map((item, index) => <tr key={index}>
        <td><strong>{textOf(item, "label")}</strong><div className="font-mono">{textOf(item, "node_id")}</div><div>{textOf(item, "fidelity")}</div></td>
        <td>{POLICY_COUNTS.get(textOf(item, "capture_policy")) ?? textOf(item, "capture_policy")}<div>Rewindable after fact: {item.rewindable ? "Yes" : "No"}</div></td>
        <td><Fact label="Artifacts" values={stringsOf(item, "artifacts")} /></td>
        <td><strong>{textOf(item, "connector")}</strong><div>{textOf(item, "capture_strategy")}</div>{objectsOf(item, "human_notes").map((note, i) => <p key={i}>{textOf(note, "note_kind")}: {textOf(note, "text")}</p>)}</td>
        <td><div>{textOf(item, "reset_rule")}</div><Fact label="Couplings" values={stringsOf(item, "couplings")} /></td>
      </tr>)}</tbody>
    </table>
  </section>;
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
