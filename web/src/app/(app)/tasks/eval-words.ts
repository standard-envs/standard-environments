import type { ChipProps } from "@/components/ui/chip";

/** What each eval task status reads as, across the eval page and the Eval library. */
export const EVAL_TASK_WORDS: Readonly<Record<string, readonly [string, ChipProps["tone"]]>> = {
  gated: ["Gated", "ok"],
  held: ["Held for you", "warn"],
  not_gated: ["Not gated", "err"],
  no_gate: ["No gate yet", "neutral"],
  setup_draft: ["Needs setup", "warn"],
};

/** What each eval type reads as, across the eval list and the Eval library. */
export const EVAL_TYPE_WORDS: Readonly<Record<string, string>> = { single: "single agent", mac: "team" };
