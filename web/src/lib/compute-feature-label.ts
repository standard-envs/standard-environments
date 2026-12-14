/** Metering uses job kinds, plugin manifest names and underscore-separated conversation names. */
const FEATURE_LABELS = new Map<string, string>([
  ["harbor_run", "Harbor run"],
  ["validity_gate", "Validity gate"],
  ["trial_analyze", "Trial analysis"],
  ["trace_conversion", "Trace conversion"],
  ["run-analysis", "Run analysis"],
  ["skill-refinement", "Skill refinement"],
  ["alert-triage", "Alert triage"],
  ["task_qa", "Task QA"],
  ["benchmark_builder", "Benchmark builder"],
  ["task_pull", "Task pulls"],
  ["harness_pull", "Harness pulls"],
  ["mcp_pull", "MCP pulls"],
  ["artifact_download", "Artifact downloads"],
  ["vm_transfer", "VM transfer"],
]);

/** The display name of a compute feature, retaining new or historical identifiers. */
export function computeFeatureLabel(feature: string): string {
  return FEATURE_LABELS.get(feature) ?? feature;
}
