"use client";

import { Chip } from "@/components/ui/chip";
import { Tile, TileGrid } from "@/components/ui/tile-grid";
import {
  type EvalArtifactManifest,
  type StatePackContent,
  type StatePackOverview,
  statePackOverviewOf,
} from "@/data/refinement-client";
import { formatViewerTimestamp } from "@/lib/utils";

/** Show a timestamp, or an em dash when it is missing or not a real date. */
function shownTime(value: string | undefined): string {
  return value && Number.isFinite(Date.parse(value)) ? formatViewerTimestamp(value) : "—";
}

/** One labeled fact inside a pack overview tile. */
function Fact({ label, value }: { label: string; value: string }) {
  return (
    <div className="grid min-w-0 gap-0.5">
      <dt className="font-mono text-[10.5px] uppercase tracking-[0.06em] text-faint">{label}</dt>
      <dd className="min-w-0 break-all font-mono text-[11.5px] text-text">{value}</dd>
    </div>
  );
}

/** Privacy and readiness chips, including the fixed browse-and-pull eligibility line. */
function PrivacyRow({ overview }: { overview: StatePackOverview }) {
  const { privacy, readiness } = overview;
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-1.5">
      {privacy.sanitized === true ? <Chip tone="ok">Sanitized</Chip> : null}
      {privacy.sanitized === false ? <Chip tone="warn">Unsanitized</Chip> : null}
      {privacy.tier ? <Chip tone="neutral">{privacy.tier}</Chip> : null}
      {privacy.excludedCount !== undefined ? <Chip tone="neutral">Excluded: {privacy.excludedCount}</Chip> : null}
      {privacy.redacted === true ? <Chip tone="ok">Redacted</Chip> : null}
      {privacy.containsDbDump === true ? <Chip tone="warn">Contains database dump</Chip> : null}
      {readiness ? (
        <Chip tone={readiness.ready ? "ok" : "warn"}>{readiness.ready ? "Prod ready" : "Not prod ready"}</Chip>
      ) : null}
      <Chip tone="accent">Browse & pull only</Chip>
    </div>
  );
}

/** Opening metadata the hosted projection stores beside the file tables. */
function OpeningTile({ overview }: { overview: StatePackOverview }) {
  const source = overview.sourceKind
    ? `${overview.sourceKind}${overview.sourceId ? ` ${overview.sourceId}` : ""}`
    : "—";
  return (
    <Tile aria-label="Opening">
      <h3 className="border-b border-border-soft px-3 py-1.5 font-mono text-[10.5px] font-semibold uppercase tracking-[0.06em] text-faint">
        Opening
      </h3>
      <dl className="grid gap-2 p-3">
        <Fact label="Gym" value={overview.gym ?? "—"} />
        <Fact label="Project" value={overview.project ?? "—"} />
        <Fact label="Repository" value={overview.repository ?? "—"} />
        <Fact label="Base ref" value={overview.baseRef ?? "—"} />
        <Fact label="Base SHA" value={overview.baseSha ?? "—"} />
        <Fact label="Captured" value={shownTime(overview.capturedAt)} />
        <Fact label="Created" value={shownTime(overview.createdAt)} />
        <Fact label="Source" value={source} />
      </dl>
    </Tile>
  );
}

/** One present/absent content indicator derived from declared paths. */
function Indicator({ label, present }: { label: string; present: boolean }) {
  return (
    <li className="flex min-w-0 items-center justify-between gap-2">
      <span className="min-w-0 break-words text-[12px] text-text">{label}</span>
      <Chip tone={present ? "ok" : "neutral"}>{present ? "Present" : "Absent"}</Chip>
    </li>
  );
}

/** File counts and path indicators, with an executable count for scenario entries. */
function ContentTile({ content }: { content: StatePackContent }) {
  return (
    <Tile aria-label="Contents">
      <h3 className="border-b border-border-soft px-3 py-1.5 font-mono text-[10.5px] font-semibold uppercase tracking-[0.06em] text-faint">
        Contents
      </h3>
      <dl className="grid gap-2 p-3">
        <Fact label="Initial-state files" value={String(content.initialStateFiles)} />
        <Fact label="Scenario files" value={String(content.scenarioFiles)} />
        <Fact label="Executable scenarios" value={String(content.executableScenarios)} />
        {content.issueCount !== undefined ? <Fact label="Issues" value={String(content.issueCount)} /> : null}
      </dl>
      <ul className="grid gap-1.5 border-t border-border-soft px-3 py-2">
        <Indicator label="Database dump" present={content.hasDump} />
        <Indicator label="Prior job" present={content.hasPriorJob} />
        <Indicator label="Attachments" present={content.attachmentCount > 0} />
      </ul>
    </Tile>
  );
}

/**
 * State Pack inspection overview for one saved artifact.
 * Eligibility stays "Browse & pull only": runnable authorization is a later change.
 */
export function EvalArtifactPackOverview({ manifest }: { manifest: EvalArtifactManifest }) {
  const overview = statePackOverviewOf(manifest);
  const reasons = overview.readiness?.reasons ?? [];
  const method = overview.privacy.sanitizedBy;
  return (
    <section aria-label="State pack overview" className="grid min-w-0 gap-3">
      <PrivacyRow overview={overview} />
      {method ? <p className="min-w-0 break-all font-mono text-[11px] text-muted">Sanitized by {method}</p> : null}
      {reasons.length > 0 ? (
        <ul className="grid min-w-0 gap-1">
          {reasons.map((reason, index) => (
            <li key={`${index}-${reason}`} className="min-w-0 break-words font-mono text-[11px] text-warn">
              {reason}
            </li>
          ))}
        </ul>
      ) : null}
      <TileGrid>
        <OpeningTile overview={overview} />
        <ContentTile content={overview.content} />
      </TileGrid>
    </section>
  );
}
