import { Chip } from "@/components/ui/chip";
import type { TaskProvenance, TaskState } from "@/contracts";

/**
 * The review pipeline is fixed (SPEC §7): draft → validated → submitted →
 * in_review → changes_requested → accepted | rejected. Arbitrary FlowConfig
 * state machines are dropped, so this mapping is exhaustive and total.
 */
const TONE: Record<TaskState, "neutral" | "accent" | "ok" | "warn" | "err"> = {
  draft: "warn",
  validated: "accent",
  submitted: "accent",
  in_review: "accent",
  changes_requested: "warn",
  accepted: "ok",
  rejected: "err",
};

export function StateChip({
  state,
  provenance,
}: {
  state: TaskState;
  /**
   * Review status is a fact about user-authored work moving through the
   * pipeline. An imported benchmark task (`provenance: "benchmark_reference"`)
   * never enters that pipeline — its wire `state` is a leftover ingest default,
   * not a meaningful status a viewer should read — so this renders nothing for
   * it rather than a misleading chip (principal ruling, fix/benchmarks-hierarchy).
   * Omitted entirely by call sites that have no provenance to check, which
   * keeps every existing "contributed" render unchanged.
   */
  provenance?: TaskProvenance;
}) {
  if (provenance === "benchmark_reference") return null;
  return <Chip tone={TONE[state]}>{state.replace(/_/g, " ")}</Chip>;
}
