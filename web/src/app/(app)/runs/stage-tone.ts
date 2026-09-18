import type { ChipProps } from "@/components/ui/chip";
import type { SandboxStage } from "@/data/run-groups-client";

/** One tone per sandbox stage, tiered from waiting (grey, amber) to working (blue, purple). */
export const STAGE_TONE: Readonly<Record<SandboxStage, ChipProps["tone"]>> = {
  checking_images: "neutral",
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
