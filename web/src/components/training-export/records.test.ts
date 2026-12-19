import { expect, it } from "vitest";
import { conversation, jsonl, partition, selectExamples, type Attempt, type Filters } from "./records";

const result = { results: [{ source_call_id: "a", content: '{"quantity":12}' }] };
const step = {
  step_id: 2, source: "agent", message: "", reasoning_content: "private reasoning",
  tool_calls: [{ function_name: "inventory", tool_call_id: "a", arguments: { sku: "mug", password: "private" } }],
  observation: result,
};

/** A stock lookup with the same roles and call references as a retained trace. */
function inventory(action: unknown, final = "12 mugs") {
  return { schema_version: "ATIF-v1.7", steps: [
    { step_id: 1, source: "user", message: "How many mugs?" },
    action, { step_id: 3, source: "agent", message: final },
  ] };
}

const attempt: Attempt = {
  trial: "good", job: "job", task: "item", digest: "version", judge: "count",
  model: "model", harness: "harness", family: "mugs", name: "inventory", reward: 1, solved: true,
  messages: conversation(inventory(step), ["inventory"]),
};
const failed = { ...attempt, trial: "miss", reward: 0, solved: false, messages: conversation(inventory(step, "3 mugs"), ["inventory"]) };
const options: Filters = { format: "DPO", minimum: 0.9, all: false, model: "", harness: "" };

it("retains ordered calls and results but excludes private reasoning and credentials", () => {
  const messages = conversation(inventory({ ...step, observation: JSON.stringify(result) }), ["inventory"]);
  expect(messages.map((m) => m.role)).toEqual(["user","assistant","tool","assistant"]);
  expect(messages[1].tool_calls?.[0].id).toEqual("a");
  expect(messages[2]).toEqual({ role: "tool", tool_call_id: "a", content: '{"quantity":12}' });
  expect(JSON.stringify(messages)).not.toContain("private");
});

it("rejects missing observations, unknown tools and resets", () => {
  expect(() => conversation(inventory({ ...step, observation: null }), ["inventory"])).toThrow(/Incomplete/);
  expect(() => conversation(inventory(step), [])).toThrow(/Tool outside/);
  expect(() => conversation(inventory({ ...step, is_copied_context: true }), ["inventory"])).toThrow(/reset/);
});

it("keeps a zero reward as a rejected completion and stores the exact prefix once", () => {
  const { examples } = selectExamples([failed, attempt], options);
  const record = JSON.parse(jsonl(examples));
  expect(record.prompt).toEqual([{ role: "user", content: "How many mugs?" }]);
  expect(record.chosen[0].role).toBe("assistant");
  expect(record.chosen.at(-1).content).toBe("12 mugs");
  expect(record.rejected.at(-1).content).toBe("3 mugs");
  expect(record).not.toHaveProperty("trial");
});

it("keeps changed judges, versions, ties, repeated answers and mismatched prompts out of DPO", () => {
  for (const delta of [
    { judge: "other" }, { digest: "new" }, { reward: 1 }, { harness: "other" },
    { messages: attempt.messages }, { messages: [{ role: "user" as const, content: "How many cups?" }, ...failed.messages.slice(1)] },
  ]) expect(selectExamples([attempt, { ...failed, ...delta }], options).examples).toHaveLength(0);
});

it("deduplicates SFT across attempts and excludes model mismatches and failures", () => {
  const rows = [attempt, failed, { ...attempt, trial: "retry" }, { ...attempt, trial: "else", model: "b" }];
  const { examples } = selectExamples(rows, { ...options, format: "SFT", all: true, model: "model", minimum: 0 });
  expect(jsonl(examples).trim().split("\n")).toHaveLength(1);
  expect(JSON.parse(jsonl(examples)).messages.at(-1).content).toBe("12 mugs");
});

it("keeps each family intact when splitting training from validation", () => {
  const rows = ["cups", "mugs", "cups"].map((family) => ({ sources: [{ ...attempt, family }], data: { messages: attempt.messages } }));
  expect(partition(rows, true).map((r) => r.split)).toEqual(["validation", "train", "validation"]);
  expect(partition([rows[0]], true)[0].split).toBe("train");
});

it("does not learn from contradictory scores on a single transcript", () => {
  const conflict = { ...failed, messages: attempt.messages };
  const result = selectExamples([attempt, conflict], { ...options, format: "SFT" });
  expect(result.examples).toHaveLength(0);
  expect(result.issues.map((issue) => issue.reason)).toEqual([
    "Conflicting grades for the same conversation", "Conflicting grades for the same conversation",
  ]);
});

it("rejects hidden reasoning mixed into a final answer", () => {
  expect(() => conversation(inventory(step, "<think>secret</think>12"), ["inventory"])).toThrow(/reasoning/);
});

it("never uses the same winning transcript in two pairs", () => {
  const alternative = { ...failed, trial: "alternative", messages: conversation(inventory(step, "7 mugs"), ["inventory"]) };
  const rows = [attempt, { ...attempt, trial: "retry" }, failed, alternative];
  const result = selectExamples(rows, { ...options, all: true });
  expect(result.examples).toHaveLength(1);
  expect(result.issues).toContainEqual({ trial: "retry", task: "inventory", reason: "Duplicate conversation" });
});

it("checks conflicting grades across models and harnesses before filtering", () => {
  const conflict = { ...failed, messages: attempt.messages, model: "second", harness: "other" };
  for (const format of ["SFT", "DPO"] as const) {
    for (const filter of [{ model: "model" }, { harness: "harness" }]) {
      const result = selectExamples([attempt, conflict, failed], { ...options, format, ...filter });
      expect(result.examples).toHaveLength(0);
      expect(result.issues).toContainEqual({
        trial: "good", task: "inventory", reason: "Conflicting grades for the same conversation",
      });
    }
  }
});
