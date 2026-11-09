import { expect, it } from "vitest";
import { rowCandidates } from "./benchmark-analyze";

/** A leaderboard row as the page client parses it, ran at `medium` whatever it requested. */
function row(id: string, modelProvider: string, reasoningEffort: string) {
  return { configuration_id: id, evidence: [], original_configurations: [], covered_tasks: 0, task_count: 1,
    configuration: { modelName: "claude-haiku-5-5", modelProvider, reasoningEffort, effectiveReasoningEffort: "medium", harness: "claude-code", harnessVersion: "2.1.319" } };
}

/** The labels Analyze gives these rows on one page. */
function labels(...items: ReturnType<typeof row>[]): string[] {
  const page = { items, incomplete: [], offset: 0, total: items.length };
  return rowCandidates({ grouping: "standard", page: page as never }).map((candidate) => candidate.label);
}

/** A default that ran at medium and an explicit medium stay two rows, so their names must differ. */
it("tells a default row from an explicit one at the same level", () => {
  const [ran, asked] = labels(row("a", "anthropic", "provider_default"), row("b", "anthropic", "medium"));
  expect(ran).toMatch(/ · not requested$/);
  expect(asked).toMatch(/ · requested$/);
});

/** Providers still tell apart rows that differ only by provider. */
it("names the provider when that is the only difference", () => {
  const [one, two] = labels(row("a", "anthropic", "medium"), row("b", "bedrock", "medium"));
  expect(one).toMatch(/ · anthropic$/);
  expect(two).toMatch(/ · bedrock$/);
});

/** A name no other row shares gains nothing. */
it("leaves a unique name alone", () => {
  const [only] = labels(row("a", "anthropic", "provider_default"));
  expect(only).not.toMatch(/requested|anthropic$/);
});
