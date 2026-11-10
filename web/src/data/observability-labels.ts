import { configurationKey, configurationName, type MetricsReport } from "./observability";
import { DEFAULT_EFFORT_LABEL, PROVIDER_DEFAULT } from "@/lib/effort-label";

/** Chart series colours, in DESIGN.md order: on paper they resolve to the pastel palette. */
export const CHART_COLORS = Array.from({ length: 7 }, (_, i) => `var(--chart-${i + 1})`);

/** Full configuration names retain meaningful differences instead of anonymous ordinals. */
export function configurationLabels(report: Pick<MetricsReport, "executions">): Map<string, string> {
  const keyed = report.executions.map((e) => [configurationKey(e), e] as const);
  const keys = [...new Set(keyed.map(([key]) => key))];
  const labels = new Map(keys.map((key) => [key, ""]));
  // A default key names the levels its own trials ran at; the key itself keeps the request it is matched on.
  const ran = new Map<string, Set<string>>();
  for (const [key, e] of keyed) {
    const level = e.configuration?.effective_reasoning_effort;
    if (typeof level === "string" && level !== DEFAULT_EFFORT_LABEL) ran.set(key, (ran.get(key) ?? new Set()).add(level));
  }
  /** What a key's effort reads: its levels, `Mixed` when they differ, else the shared label for a default. */
  const shownEffort = (key: string, config: Record<string, unknown>) => {
    if (config.reasoning_effort !== PROVIDER_DEFAULT) return undefined;
    const levels = [...(ran.get(key) ?? [])].sort();
    return levels.length > 1 ? `Mixed (${levels.join(", ")})` : levels[0] ?? DEFAULT_EFFORT_LABEL;
  };
  const buckets = new Map<string, Array<{ key: string; config: Record<string, unknown> }>>();
  for (const key of keys) {
    const config = JSON.parse(key) as Record<string, unknown>;
    const name = configurationName(config, shownEffort(key, config));
    const bucket = buckets.get(name) ?? [];
    bucket.push({ key, config });
    buckets.set(name, bucket);
  }
  for (const [name, bucket] of buckets) {
    const fields = [...new Set(bucket.flatMap(({ config }) => Object.keys(config)))].sort()
      .filter((field) => new Set(bucket.map(({ config }) => JSON.stringify(config[field]))).size > 1);
    for (const { key, config } of bucket) {
      const differences = fields.map((field) => `${field.replaceAll("_", " ")}: ${config[field] == null ? "not recorded" : field === "reasoning_effort" && config[field] === PROVIDER_DEFAULT ? "not requested" : typeof config[field] === "object" ? JSON.stringify(config[field]) : String(config[field])}`);
      labels.set(key, [name, ...differences].join(" · "));
    }
  }
  return labels;
}
