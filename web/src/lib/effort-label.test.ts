import { readFileSync } from "node:fs";
import { expect, it } from "vitest";
import { leaderboardConfigurationFromWire, leaderboardConfigurationWireSchema } from "@/data/dataset-client";
import { DEFAULT_EFFORT_LABEL, effortLabel, levelNotRequested, PROVIDER_DEFAULT } from "./effort-label";

/** A configuration as a model-group page stored before the label existed holds it (`store_model_setup`). */
const stored = {
  digest: `sha256:${"3".repeat(64)}`, model_provider: "anthropic", model_name: "claude-haiku-5-5",
  model_quantization: null, model_parameters: null, model_load_settings: null,
  harness: "claude-code", harness_version: "2.1.309", reasoning_effort: PROVIDER_DEFAULT, agent_options: {},
  judges: [{ backend: "claude-code", model: "claude-haiku-5-5", effort: PROVIDER_DEFAULT, model_quantization: null, trial_count: 50 }],
};

it.each([
  ["a level the run group ran at", { reasoningEffort: PROVIDER_DEFAULT, effectiveReasoningEffort: "medium" }, "medium"],
  ["a mix the API named", { reasoningEffort: PROVIDER_DEFAULT, effectiveReasoningEffort: "Mixed (low, medium)" }, "Mixed (low, medium)"],
  ["a default with no level, from an older page", { reasoningEffort: PROVIDER_DEFAULT }, DEFAULT_EFFORT_LABEL],
  ["an explicit request", { reasoningEffort: "high", effectiveReasoningEffort: "high" }, "high"],
  ["an explicit request on an older page", { reasoningEffort: "high" }, "high"],
  ["no request", { reasoningEffort: null }, ""],
])("prints %s", (_name, configuration, expected) => {
  expect(effortLabel(configuration)).toBe(expected);
});

it("marks only a default that ran at a level", () => {
  expect(levelNotRequested({ reasoningEffort: PROVIDER_DEFAULT, effectiveReasoningEffort: "medium" })).toBe(true);
  expect(levelNotRequested({ reasoningEffort: PROVIDER_DEFAULT })).toBe(false);
  expect(levelNotRequested({ reasoningEffort: "high", effectiveReasoningEffort: "high" })).toBe(false);
});

it("parses a stored row from before the label and never shows the raw request", () => {
  const configuration = leaderboardConfigurationFromWire(leaderboardConfigurationWireSchema.parse(stored));
  expect(configuration.reasoningEffort).toBe(PROVIDER_DEFAULT);
  expect(effortLabel(configuration)).toBe(DEFAULT_EFFORT_LABEL);
  const fresh = leaderboardConfigurationFromWire(leaderboardConfigurationWireSchema.parse({ ...stored, effective_reasoning_effort: "medium" }));
  expect(effortLabel(fresh)).toBe("medium");
});

it("keeps the API's shared label in step with this one", () => {
  const source = readFileSync("../services/api/src/ge_api/services/effective_effort.py", "utf8");
  expect(source).toContain(`DEFAULT_EFFORT_LABEL = "${DEFAULT_EFFORT_LABEL}"`);
  expect(readFileSync("../services/api/src/ge_api/services/evaluation_config.py", "utf8")).toContain(`PROVIDER_DEFAULT = "${PROVIDER_DEFAULT}"`);
});
