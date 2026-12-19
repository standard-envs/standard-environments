import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { QaContext } from "@/data/task-qa-client";
import { AnalyzeSelection } from "./analyze-selection";

afterEach(cleanup);

const configuration = { model_name: "gpt-6-luna", model_provider: "openai", reasoning_effort: "high", harness: "codex", harness_version: "1" };
const base = { group_ids: ["run"], task_ids: [], job_ids: [], analysis_ids: [], editable_paths: [], trial_ids: ["trial"] };

/** A Standard handoff as the server freezes it: no baseline, singular counts. */
it("prints no baseline and counts one run and one attempt in the singular", () => {
  const context: QaContext = { ...base, analyze_selection: { group_id: "group", partition_id: null, revision: "r", candidate_ids: ["row:a"], evidence_digest: "d", analysis_ids: [] },
    analyze_snapshot: { group_name: "Shared comparison", rows: [{ id: "row:a", configuration, run_ids: ["run"], trial_ids: ["trial"] }] } };
  render(<AnalyzeSelection context={context} />);
  expect(screen.getByText(/1 run · 1 graded attempt$/)).toBeInTheDocument();
  expect(screen.getByText(/gpt-6-luna · high · 1 attempt$/)).toBeInTheDocument();
  expect(screen.queryByText(/Baseline/)).not.toBeInTheDocument();
});

/** A Model groups row is named as the page names it, not by its model alone. */
it("names a model group row by its saved group", () => {
  const context: QaContext = { ...base, analyze_selection: { grouping: "models", group_id: null, partition_id: null, revision: "r", candidate_ids: ["group:early"], evidence_digest: "d", analysis_ids: [] },
    analyze_snapshot: { group_name: "Model groups", rows: [{ id: "group:early", model_group: "Early window", configuration, run_ids: ["run"], trial_ids: ["trial"] }] } };
  render(<AnalyzeSelection context={context} />);
  expect(screen.getByText("Model groups", { selector: "strong" })).toBeInTheDocument();
  expect(screen.getByText(/Early window · gpt-6-luna · high · 1 attempt$/)).toBeInTheDocument();
});

/** A default that logged its level prints that level, as the leaderboard row does. */
it("prints the level a default row ran at", () => {
  const ran = { ...configuration, reasoning_effort: "provider_default", effective_reasoning_effort: "medium" };
  const context: QaContext = { ...base, analyze_selection: { group_id: "group", partition_id: null, revision: "r", candidate_ids: ["row:a"], evidence_digest: "d", analysis_ids: [] },
    analyze_snapshot: { group_name: "Shared comparison", rows: [{ id: "row:a", configuration: ran, run_ids: ["run"], trial_ids: ["trial"] }] } };
  render(<AnalyzeSelection context={context} />);
  expect(screen.getByText(/gpt-6-luna · medium · 1 attempt$/)).toBeInTheDocument();
});

/** A snapshot frozen before the level was kept still reads in words. */
it("names a default in a snapshot with no level", () => {
  const old = { ...configuration, reasoning_effort: "provider_default" };
  const context: QaContext = { ...base, analyze_selection: { group_id: "group", partition_id: null, revision: "r", candidate_ids: ["row:a"], evidence_digest: "d", analysis_ids: [] },
    analyze_snapshot: { group_name: "Shared comparison", rows: [{ id: "row:a", configuration: old, run_ids: ["run"], trial_ids: ["trial"] }] } };
  render(<AnalyzeSelection context={context} />);
  expect(screen.getByText(/gpt-6-luna · default effort · 1 attempt$/)).toBeInTheDocument();
});

/** A frozen configuration keeps its model's own vendor namespace, as the leaderboard shows it. */
it("keeps the model's own vendor namespace in a routed configuration", () => {
  const routed = { ...configuration, model_provider: "openrouter", model_name: "anthropic/claude-x" };
  const context: QaContext = { ...base, analyze_selection: { group_id: "group", partition_id: null, revision: "r", candidate_ids: ["row:a"], evidence_digest: "d", analysis_ids: [] },
    analyze_snapshot: { group_name: "Shared comparison", rows: [{ id: "row:a", configuration: routed, run_ids: ["run"], trial_ids: ["trial"] }] } };
  render(<AnalyzeSelection context={context} />);
  expect(screen.getByText(/^anthropic\/claude-x · high · 1 attempt$/)).toBeInTheDocument();
});
