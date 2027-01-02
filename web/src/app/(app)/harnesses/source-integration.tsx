import Link from "next/link";
import type { AgentCatalogEntry } from "@/data/agent-catalog-client";

const STATUS = {
  discovered: ["Discovered", "Harbor integration has not been validated."],
  adapting: ["Adapting", "Harbor integration evidence is still in progress."],
  validated: ["Validated", "Integration evidence is recorded. Availability depends on your credentials, model route, and task."],
  blocked: ["Blocked", "Integration is blocked. See the blockers below."],
} satisfies Record<AgentCatalogEntry["status"], [string, string]>;

/** Catalog provenance links navigate only to HTTP or HTTPS destinations. */
function evidenceHref(value: string): string | null {
  try {
    const url = new URL(value);
    return ["http:", "https:"].includes(url.protocol) && !url.username && !url.password
      ? url.href : null;
  } catch {
    return null;
  }
}

/** Preserve runtime and provenance metadata behind a closed source-page disclosure. */
export function SourceIntegration({ harness, onSelectRevision }: { harness?: AgentCatalogEntry; onSelectRevision: (revision: string) => void }) {
  const status = harness ? STATUS[harness.status] : null;
  const fields = harness ? [
    ["Catalog identifier", harness.id],
    ["Family", harness.family],
    ["Origin", harness.origin === "harbor_native" ? "Harbor built-in" : "Benchmark-native"],
    ["Description", harness.description],
    ["License", harness.license],
    ["Reviewed revision", harness.upstreamRevision ?? "Not recorded"],
    ["Maintained documentation", harness.docsPath],
  ] : [];
  const lists: [string, string[]][] = harness ? [
    ["Blockers", harness.blockers],
    ["Source entrypoints", harness.sourcePaths],
    ["Harness variants", harness.variants],
    ["Runtime requirements", harness.runtimeRequirements],
  ] : [];
  const upstream = harness?.upstreamUrl ? evidenceHref(harness.upstreamUrl) : null;
  const reviewed = harness?.origin === "benchmark_native" && harness.upstreamRevision && upstream
    && new URL(upstream).hostname === "github.com" ? harness.upstreamRevision : null;
  return (
    <details data-docs-target="harnesses-integration" tabIndex={-1} className="text-sm">
      <summary className="cursor-pointer text-muted">Integration details</summary>
      <div className="mt-3 space-y-4 text-muted">
        {harness && <dl className="grid gap-3 break-words">
          {status && <div>
            <dt className="font-medium text-text">Integration status</dt>
            <dd>{status[0]}</dd>
            <dd>{harness.origin === "harbor_native" && harness.status === "discovered"
              ? "Included with the pinned Harbor runtime. Check task launch for availability with your credentials and model route."
              : status[1]}</dd>
          </div>}
          {fields.map(/** Render recorded scalar catalog metadata without adding empty rows. */ ([label, value]) => value ? (
            <div key={label}>
              <dt className="font-medium text-text">{label}</dt>
              <dd className="break-all">{label === "Reviewed revision" && reviewed
                ? <Link href={`?${new URLSearchParams({ view: "original", revision: reviewed })}`} onClick={/** Reset the source view for an ordinary in-page navigation. */ (event) => {
                  if (!event.defaultPrevented && event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) onSelectRevision(reviewed);
                }} className="text-accent underline">{value}</Link>
                : value}</dd>
            </div>
          ) : null)}
          {harness.upstreamUrl && <div>
            <dt className="font-medium text-text">Catalog upstream</dt>
            <dd className="break-all">{upstream
              ? <a href={upstream} target="_blank" rel="noreferrer" className="text-accent underline">{harness.upstreamUrl}</a>
              : harness.upstreamUrl}</dd>
          </div>}
          {lists.map(/** Render each nonempty list of integration requirements or provenance. */ ([label, values]) => values.length > 0 ? (
            <div key={label}>
              <dt className="font-medium text-text">{label}</dt>
              <dd><ul className="list-disc space-y-1 pl-5">
                {values.map(/** Keep each recorded list value readable as text. */ (value) => <li key={value}>{value}</li>)}
              </ul></dd>
            </div>
          ) : null)}
          <div>
            <dt className="font-medium text-text">Associated benchmarks</dt>
            <dd>{harness.benchmarkIds.length > 0 ? <ul className="flex flex-wrap gap-3">
              {harness.benchmarkIds.map(/** Link each recorded benchmark to the existing catalog search. */ (benchmark) => (
                <li key={benchmark}><Link href={`/benchmarks?q=${encodeURIComponent(benchmark)}`} className="text-accent underline">{benchmark}</Link></li>
              ))}
            </ul> : "No benchmark-specific association recorded"}</dd>
          </div>
          <div>
            <dt className="font-medium text-text">Source and validation evidence</dt>
            <dd>{harness.evidence.length > 0 ? <ul className="list-disc space-y-1 pl-5">
              {harness.evidence.map(/** Link web evidence while keeping local paths and unsafe URLs literal. */ (evidence) => {
                const href = evidenceHref(evidence);
                return <li key={evidence} className="break-all">{href
                  ? <a href={href} target="_blank" rel="noreferrer" className="text-accent underline">{evidence}</a>
                  : evidence}</li>;
              })}
            </ul> : "No evidence recorded"}</dd>
          </div>
        </dl>}
        <p>
          Edit your clone locally, then use <code>se harness init</code> and{" "}
          <code>se harness push .</code> to save a private version.
        </p>
      </div>
    </details>
  );
}
