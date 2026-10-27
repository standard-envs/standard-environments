import { configurationKey, configurationName, type MetricsReport } from "./observability";

export interface RunIdentity { id: string; label: string; date: string; report: MetricsReport }
/** Chart series colours, in DESIGN.md order: on paper they resolve to the pastel palette. */
export const CHART_COLORS = Array.from({ length: 7 }, (_, i) => `var(--chart-${i + 1})`);

/** Full configuration names retain meaningful differences instead of anonymous ordinals. */
export function configurationLabels(report: Pick<MetricsReport, "executions">): Map<string, string> {
  const keys = [...new Set(report.executions.map(configurationKey))];
  const labels = new Map(keys.map((key) => [key, ""]));
  const buckets = new Map<string, Array<{ key: string; config: Record<string, unknown> }>>();
  for (const key of keys) {
    const config = JSON.parse(key) as Record<string, unknown>;
    const name = configurationName(config);
    const bucket = buckets.get(name) ?? [];
    bucket.push({ key, config });
    buckets.set(name, bucket);
  }
  for (const [name, bucket] of buckets) {
    const fields = [...new Set(bucket.flatMap(({ config }) => Object.keys(config)))].sort()
      .filter((field) => new Set(bucket.map(({ config }) => JSON.stringify(config[field]))).size > 1);
    for (const { key, config } of bucket) {
      const differences = fields.map((field) => `${field.replaceAll("_", " ")}: ${config[field] == null ? "not recorded" : typeof config[field] === "object" ? JSON.stringify(config[field]) : String(config[field])}`);
      labels.set(key, [name, ...differences].join(" · "));
    }
  }
  return labels;
}

/** A run's submission time; a model row pools several runs and has none. */
export function submittedAt(date: string, format: "full" | "date" | "time" = "full"): string | null {
  const parsed = new Date(date);
  if (!date || Number.isNaN(parsed.getTime())) return null;
  return format === "date" ? parsed.toLocaleDateString() : format === "time" ? parsed.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : parsed.toLocaleString();
}
