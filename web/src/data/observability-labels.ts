import { configurationKey, configurationName, type MetricsReport } from "./observability";

export interface RunIdentity { id: string; label: string; date: string; report: MetricsReport }
/** Chart series colours, in DESIGN.md order: on paper they resolve to the pastel palette. */
export const CHART_COLORS = Array.from({ length: 7 }, (_, i) => `var(--chart-${i + 1})`);

/** Assign distinct colors within a selection, independent of its render order or previously viewed runs. */
export function runColors(ids: readonly string[]): Map<string, string> {
  return new Map([...new Set(ids)].sort().map((id, index) => [id, CHART_COLORS[index] ?? `hsl(${index * 137.508 % 360} 60% 65%)`]));
}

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

/** Model, harness and reasoning lead; submission time distinguishes repeated runs. */
export function runLabel(run: RunIdentity, sharedLabels: ReadonlyMap<string, string> = configurationLabels(run.report)): string {
  const labels = [...new Set(run.report.executions.map((entry) => sharedLabels.get(configurationKey(entry))).filter((label): label is string => label != null))];
  const parts = labels.map((label) => label.split(" · "));
  let shared = 0;
  while (parts.length > 1 && parts[0][shared] != null && parts.every((part) => part[shared] === parts[0][shared])) shared++;
  const name = shared ? [...parts[0].slice(0, shared), parts.map((part) => part.slice(shared).join(" · ")).join("; ")].join(" · ") : labels.join("; ");
  const when = submittedAt(run.date);
  return when ? `${name || run.label} · ${when}` : name || run.label;
}

/** A run's submission time; a model row pools several runs and has none. */
export function submittedAt(date: string, format: "full" | "date" | "time" = "full"): string | null {
  const parsed = new Date(date);
  if (!date || Number.isNaN(parsed.getTime())) return null;
  return format === "date" ? parsed.toLocaleDateString() : format === "time" ? parsed.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : parsed.toLocaleString();
}
