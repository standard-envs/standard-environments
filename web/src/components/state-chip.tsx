import { Chip } from "@/components/ui/chip";
import type { TaskState } from "@/contracts";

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

export function StateChip({ state }: { state: TaskState }) {
  return <Chip tone={TONE[state]}>{state.replace(/_/g, " ")}</Chip>;
}
