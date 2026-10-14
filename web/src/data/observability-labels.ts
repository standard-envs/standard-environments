import { configurationKey, configurationName, type MetricsReport } from "./observability";

export interface RunIdentity { id: string; label: string; date: string; report: MetricsReport }
const PALETTE = ["#65c7f7", "#d6ad3c", "#b39aee", "#75c4a5", "#e38fb0", "#eea86d", "#a4bc67", "#86a6ed"];

/** Assign distinct colors within a selection, independent of its render order or previously viewed runs. */
export function runColors(ids: readonly string[]): Map<string, string> {
  return new Map([...new Set(ids)].sort().map((id, index) => [id, PALETTE[index] ?? `hsl(${index * 137.508 % 360} 60% 65%)`]));
}

/** Full configuration names retain meaningful differences instead of anonymous ordinals. */
export function configurationLabels(report: Pick<MetricsReport, "executions">): Map<string, string> {
  const keys = [...new Set(report.executions.map(configurationKey))];
  const configs = keys.map((key) => JSON.parse(key) as Record<string, unknown>);
  const names = configs.map(configurationName);
  return new Map(keys.map((key, index) => {
    const peers = configs.filter((_, i) => names[i] === names[index]);
    const fields = [...new Set(peers.flatMap(Object.keys))].sort().filter((field) => new Set(peers.map((c) => JSON.stringify(c[field]))).size > 1);
    const differences = fields.map((field) => `${field.replaceAll("_", " ")}: ${configs[index][field] == null ? "not recorded" : typeof configs[index][field] === "object" ? JSON.stringify(configs[index][field]) : String(configs[index][field])}`);
    return [key, [names[index], ...differences].join(" · ")];
  }));
}

/** Model, harness and reasoning lead; submission time distinguishes repeated runs. */
export function runLabel(run: RunIdentity): string {
  const labels = [...new Set(configurationLabels(run.report).values())];
  const parts = labels.map((label) => label.split(" · "));
  let shared = 0;
  while (parts.length > 1 && parts[0][shared] != null && parts.every((part) => part[shared] === parts[0][shared])) shared++;
  const name = shared ? [...parts[0].slice(0, shared), parts.map((part) => part.slice(shared).join(" · ")).join("; ")].join(" · ") : labels.join("; ");
  return `${name || run.label} · ${new Date(run.date).toLocaleString()}`;
}
