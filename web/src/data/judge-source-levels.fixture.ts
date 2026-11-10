/** Test fixtures only: each judge row's level selector and levels, as `/judges/models`
 *  serves them from the provider registry (`ModelProvider.judge_effort_env`). */
const MODEL_JUDGE = {
  effortSelector: "REWARDKIT_JUDGE_EFFORT",
  effortValues: ["high", "low", "medium", "minimal", "none", "xhigh"],
} as const;

export const JUDGE_SOURCE_LEVELS = {
  codex: {
    effortSelector: "CODEX_MODEL_EFFORT",
    effortValues: ["high", "low", "max", "medium", "ultra", "xhigh"],
  },
  "claude-code": {
    effortSelector: "CLAUDE_CODE_MODEL_EFFORT",
    effortValues: ["high", "low", "max", "medium", "xhigh"],
  },
  agy: { effortSelector: "AGY_MODEL_EFFORT", effortValues: ["high", "low", "medium"] },
  openrouter: MODEL_JUDGE,
  // A self-hosted endpoint's frozen reasoning is its level: the launch sets none.
  "self-hosted": { effortValues: [] },
  cheaperinference: MODEL_JUDGE,
  deepseek: MODEL_JUDGE,
  openai: MODEL_JUDGE,
  anthropic: MODEL_JUDGE,
} as const;
