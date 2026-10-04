import type { ChipProps } from "@/components/ui/chip";
import type { SandboxStage } from "@/data/run-groups-client";
import type { RunStatus } from "@/data/runs-client";

/** A job with no stage keeps its status tone. */
export const STATUS_TONE: Readonly<Record<RunStatus, ChipProps["tone"]>> = {
  pending: "neutral",
  running: "accent",
  succeeded: "ok",
  failed: "err",
  cancelled: "warn",
};

/** One tone per sandbox stage, tiered from waiting (grey, amber) to working (blue, purple). */
export const STAGE_TONE: Readonly<Record<SandboxStage, ChipProps["tone"]>> = {
  checking_images: "neutral",
  preparing_runner: "neutral",
  publishing: "neutral",
  placing: "neutral",
  acquiring_capacity: "warn",
  booting: "warn",
  running: "accent",
  grading: "model",
};

export function stageTone(
  stage: SandboxStage | null | undefined,
  fallback: ChipProps["tone"],
): ChipProps["tone"] {
  return stage ? STAGE_TONE[stage] : fallback;
}
