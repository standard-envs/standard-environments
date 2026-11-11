/** Test fixtures only: each judge row's level selector, fallback levels and default, as
 *  `/judges/models` serves them from the provider registry (`judge_unlisted_levels`). */
const MODEL_JUDGE = {
  effortSelector: "REWARDKIT_JUDGE_EFFORT",
  effortValues: ["high", "low", "medium", "minimal", "none", "xhigh"],
  defaultEffort: "medium",
} as const;

export const JUDGE_SOURCE_LEVELS = {
  codex: {
    effortSelector: "CODEX_MODEL_EFFORT",
    effortValues: ["high", "low", "max", "medium", "ultra", "xhigh"],
    defaultEffort: "medium",
  },
  "claude-code": {
    effortSelector: "CLAUDE_CODE_MODEL_EFFORT",
    effortValues: ["high", "low", "max", "medium", "xhigh"],
    defaultEffort: "medium",
  },
  // agy's slugs carry their own tier, so a slug listing none (a Claude one) takes none.
  agy: { effortSelector: "AGY_MODEL_EFFORT", effortValues: [], defaultEffort: "medium" },
  openrouter: MODEL_JUDGE,
  // A self-hosted endpoint's frozen reasoning is its level: the launch sets none.
  "self-hosted": { effortValues: [] },
  cheaperinference: MODEL_JUDGE,
  deepseek: MODEL_JUDGE,
  openai: MODEL_JUDGE,
  anthropic: MODEL_JUDGE,
} as const;
