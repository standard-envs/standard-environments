import { readFileSync } from "node:fs";

import { describe, expect, it } from "vitest";

import type { GateResult, RealTrialRecord, RewardDetails } from "@/contracts/atif";

import { deriveVerdict, identifyCriteria, mergeRewardDetails, presentGate, rewardDetailsFromCriteria } from "./verifier";
import claudeCodeSample from "@/data/real/sample-claude-code.json";
import codexSample from "@/data/real/sample-codex.json";

const CODEX = codexSample as unknown as RealTrialRecord;
const CLAUDE = claudeCodeSample as unknown as RealTrialRecord;

const GATE: GateResult = {
  taskId: "0ddecafb-c12f-4a5f-bc19-e8b75a43720c",
  digest: "a".repeat(64),
  nopReward: 0,
  oracleReward: 1,
  nopExceptions: 0,
  oracleExceptions: 0,
  canaryPresent: true,
  schemaValid: true,
  qualityCheckPassed: true,
  gateError: null,
  checkedAt: "2026-08-18T12:00:00Z",
  outcome: "passing",
  passed: true,
};

describe("deriveVerdict — real reward artifacts", () => {
  it("reads the passing codex run", () => {
    const verdict = deriveVerdict(CODEX.reward, CODEX.rewardDetails);
    expect(verdict.reward).toBe(1);
    expect(verdict.hasDetails).toBe(true);
    expect(verdict.dimensions.map((d) => d.name)).toEqual(["mean_score"]);
    expect(verdict.passedCount).toBe(verdict.criteriaCount);
  });

  it("reads the partially-scoring claude-code run on the same task", () => {
    const verdict = deriveVerdict(CLAUDE.reward, CLAUDE.rewardDetails);
    // The real contrast worth rendering: the dimension scored fractionally
    // while the aggregate reward is 0. Collapsing them would erase it.
    expect(verdict.dimensions[0].score).toBeGreaterThan(0);
    expect(verdict.dimensions[0].score).toBeLessThan(1);
    expect(verdict.reward).toBe(0);
    expect(verdict.passedCount).toBeGreaterThan(0);
    expect(verdict.passedCount).toBeLessThan(verdict.criteriaCount);
  });

  it("recomputes each dimension from its own criteria and finds agreement", () => {
    for (const record of [CODEX, CLAUDE]) {
      const verdict = deriveVerdict(record.reward, record.rewardDetails);
      for (const dimension of verdict.dimensions) {
        expect(dimension.recomputedScore).not.toBeNull();
        expect(dimension.recomputedScore as number).toBeCloseTo(dimension.score, 3);
        expect(dimension.agrees).toBe(true);
      }
      expect(verdict.hasDisagreement).toBe(false);
    }
  });

  it("keeps the judge's literal answer beside the numeric score", () => {
    const verdict = deriveVerdict(CLAUDE.reward, CLAUDE.rewardDetails);
    const criteria = verdict.dimensions.flatMap((d) => d.criteria);
    expect(criteria.every((c) => c.raw !== null)).toBe(true);
    for (const criterion of criteria) {
      expect(criterion.passed).toBe(criterion.raw === "yes");
    }
  });

  it("carries judge reasoning through, which is the actionable half", () => {
    const verdict = deriveVerdict(CLAUDE.reward, CLAUDE.rewardDetails);
    const failing = verdict.dimensions.flatMap((d) => d.criteria).filter((c) => !c.passed);
    expect(failing.length).toBeGreaterThan(0);
    expect(failing.every((c) => (c.reasoning?.length ?? 0) > 0)).toBe(true);
  });

  it("records the judge's provenance", () => {
    const verdict = deriveVerdict(CODEX.reward, CODEX.rewardDetails);
    expect(verdict.dimensions[0].kind).toBe("agent");
    expect(verdict.dimensions[0].judgeAgent).toBe("codex");
  });
});

describe("deriveVerdict — degenerate inputs", () => {
  it("survives a void trial with no artifacts at all", () => {
    const verdict = deriveVerdict(null, null);
    expect(verdict.reward).toBeNull();
    expect(verdict.hasDetails).toBe(false);
    expect(verdict.criteriaCount).toBe(0);
    expect(verdict.hasDisagreement).toBe(false);
  });

  it("reports a score with no details rather than inventing criteria", () => {
    const verdict = deriveVerdict({ reward: 0.5, mean_score: 0.5 }, null);
    expect(verdict.reward).toBe(0.5);
    expect(verdict.hasDetails).toBe(false);
    expect(verdict.dimensions).toEqual([]);
  });

  it("never counts the `reward` aggregate as a dimension", () => {
    const verdict = deriveVerdict(
      { reward: 0.5, mean_score: 0.5 },
      { mean_score: { score: 0.5, criteria: [] } },
    );
    expect(verdict.dimensions.map((d) => d.name)).toEqual(["mean_score"]);
  });

  it("flags a reported score that disagrees with its own criteria", () => {
    const details: RewardDetails = {
      mean_score: {
        score: 1,
        criteria: [
          { id: "a", name: "a", value: 1, weight: 1 },
          { id: "b", name: "b", value: 0, weight: 1 },
        ],
      },
    };
    const verdict = deriveVerdict({ reward: 1 }, details);
    expect(verdict.dimensions[0].recomputedScore).toBeCloseTo(0.5, 6);
    expect(verdict.dimensions[0].agrees).toBe(false);
    expect(verdict.hasDisagreement).toBe(true);
  });

  it("weights criteria rather than averaging them flat", () => {
    const details: RewardDetails = {
      d: {
        score: 0.75,
        criteria: [
          { id: "heavy", name: "heavy", value: 1, weight: 3 },
          { id: "light", name: "light", value: 0, weight: 1 },
        ],
      },
    };
    const verdict = deriveVerdict(null, details);
    expect(verdict.dimensions[0].recomputedScore).toBeCloseTo(0.75, 6);
    expect(verdict.dimensions[0].agrees).toBe(true);
  });

  it("falls back to the slug when a criterion has no description", () => {
    const details: RewardDetails = {
      d: { score: 1, criteria: [{ id: "x", name: "states_the_thing", value: 1, weight: 1 }] },
    };
    expect(deriveVerdict(null, details).dimensions[0].criteria[0].label).toBe("states_the_thing");
  });

  it("does not divide by zero on a dimension with no criteria", () => {
    const verdict = deriveVerdict(null, { d: { score: 0, criteria: [] } });
    expect(verdict.dimensions[0].recomputedScore).toBeNull();
    expect(verdict.dimensions[0].agrees).toBe(true);
  });
});

describe("presentGate — authoritative server row", () => {
  it("copies the server outcome even when numeric columns suggest otherwise", () => {
    const gate = presentGate({ ...GATE, outcome: "checks_failed", passed: false });
    expect(gate.outcome).toBe("checks_failed");
    expect(gate.rungs.map((r) => r.status)).toEqual(["pass", "pass"]);
    expect(gate.reading).not.toMatch(/solution path exists/);
  });

  it("does not claim an unestablished quality check failed", () => {
    const privateNote = "private/path/reference.txt contains a credential";
    const gate = presentGate({
      ...GATE,
      outcome: "checks_failed",
      passed: false,
      qualityCheckPassed: false,
      qualityCheckNotes: privateNote,
    } as GateResult & { qualityCheckNotes: string });
    expect(gate.outcome).toBe("checks_failed");
    expect(gate.reading).toBe(
      "The server's validity checks did not pass: quality check not established. Rung scores alone cannot establish this task as gradeable.",
    );
  });

  it("never cites a missing oracle score for nop_positive", () => {
    const gate = presentGate({
      ...GATE,
      outcome: "nop_positive",
      passed: false,
      nopReward: 0.5,
      oracleReward: null,
      oracleExceptions: null,
    });
    expect(gate.reading).toMatch(/nop/i);
    expect(gate.reading).not.toMatch(/oracle scores|oracle 1\.0/i);
  });

  it("distinguishes a missing row from an explicit not_run row", () => {
    expect(presentGate(null).availability).toBe("unavailable");
    const notRun = presentGate({
      ...GATE,
      outcome: "not_run",
      passed: false,
      nopReward: null,
      oracleReward: null,
      nopExceptions: null,
      oracleExceptions: null,
      checkedAt: null,
    });
    expect(notRun.availability).toBe("available");
    expect(notRun.outcome).toBe("not_run");
  });

  it("renders a void reward as absent evidence, never zero", () => {
    const gate = presentGate({
      ...GATE,
      outcome: "void",
      passed: false,
      nopReward: 0,
      nopExceptions: 1,
      gateError: "harness_error",
    });
    expect(gate.rungs[0]).toMatchObject({ status: "void", observed: null });
    expect(gate.gateErrors).toEqual(["harness_error"]);
  });

  it("fails closed when a newer server sends an unknown outcome", () => {
    const gate = presentGate({ ...GATE, outcome: "future_state" } as unknown as GateResult);
    expect(gate.availability).toBe("unavailable");
    expect(gate.outcome).toBeNull();
    expect(gate.reading).toMatch(/unsupported/i);
  });
});

describe("deriveVerdict — a verifier that never judged", () => {
  it("names the zero as not judged and keeps the verifier's note", () => {
    const verdict = deriveVerdict(
      { reward: 0, mean_score: 0 },
      {
        mean_score: {
          score: 0,
          kind: "deterministic",
          criteria: [],
          note: "no agent output; judge not invoked",
        },
      },
    );
    const [dimension] = verdict.dimensions;
    expect(dimension?.notJudged).toBe(true);
    expect(dimension?.note).toBe("no agent output; judge not invoked");
  });

  it("trusts the structured score reason over the note text", () => {
    const details: RewardDetails = {
      mean_score: { score: 0, kind: "deterministic", criteria: [], note: "judge not invoked" },
    };
    expect(deriveVerdict({ reward: 0 }, details, "no_answer").dimensions[0]?.notJudged).toBe(
      true,
    );
    // A structured reason that is not no_answer wins even when the note matches.
    expect(deriveVerdict({ reward: 0 }, details, "scored").dimensions[0]?.notJudged).toBe(
      false,
    );
    // Rows ingested before score_reason existed still fall back to the note.
    expect(deriveVerdict({ reward: 0 }, details).dimensions[0]?.notJudged).toBe(true);
  });

  it("does not call a programmatic total not-judged", () => {
    const verdict = deriveVerdict(
      { reward: 1, tests: 1 },
      { tests: { score: 1, kind: "programmatic", criteria: [] } },
    );
    expect(verdict.dimensions[0]?.notJudged).toBe(false);
    expect(verdict.dimensions[0]?.note).toBeNull();
  });

  it("scopes no_answer to the zero, criteria-less dimension it came from", () => {
    const details: RewardDetails = {
      graded: { score: 1, kind: "judge", criteria: [{ id: "c1", name: "ok", value: 1, weight: 1 }] },
      programmatic: { score: 1, kind: "programmatic", criteria: [] },
      empty: { score: 0, kind: "judge", criteria: [], note: "no agent output; judge not invoked" },
    };
    const verdict = deriveVerdict({ reward: 0 }, details, "no_answer");
    const by = Object.fromEntries(verdict.dimensions.map((d) => [d.name, d]));
    // A trial-level no_answer must not paint the judged or scored dimensions.
    expect(by.graded?.notJudged).toBe(false);
    expect(by.programmatic?.notJudged).toBe(false);
    expect(by.empty?.notJudged).toBe(true);
  });
});

describe("deriveVerdict — task-specific reward-details.json (419)", () => {
  // Verbatim `verifier/reward-details.json` from trial
  // bcf357a9-90a5-472d-acae-66754aeb168f (task yatin-superintelligence/s08-seed42):
  // pi's own report shape, none of it a `{score: number}` dimension.
  const PI_REWARD_DETAILS = {
    session_id: "MSC-1789579200-796098",
    role_id: "S08",
    employee_id: "MSC-ID-SPC-001",
    episode_score: 0.36,
    mcq_score: 0.98,
    clinical_ops_score: 0.17,
    clinical_ops_breakdown: {
      treatment_accuracy: 0.1,
      investigation_quality: 0.54,
      triage_quality: 0.15,
    },
    director_rating: 0.0,
    total_steps: 83,
    summary:
      "Session:      MSC-1789579200-796098\nRole:         Infectious Disease Physician (S08)\nEmployee:     MSC-ID-SPC-001\nTotal steps:  83\n",
    case_outcomes: [
      {
        patient_id: "PT_0079",
        process_label: "EXPEDITED",
        difficulty: "medium",
        score: 0.1,
        steps_used: 20,
        steps_budget: 29,
        mandatory_complete: false,
        tools_used: 13,
      },
    ],
  } as unknown as RewardDetails;

  it("does not throw and reports foreignDetails instead of dimensions", () => {
    expect(() => deriveVerdict({ reward: 0.36 }, PI_REWARD_DETAILS)).not.toThrow();
    const verdict = deriveVerdict({ reward: 0.36 }, PI_REWARD_DETAILS);
    expect(verdict.dimensions).toHaveLength(0);
    expect(verdict.hasDetails).toBe(false);
    expect(verdict.foreignDetails).toBe(true);
    expect(verdict.reward).toBe(0.36);
  });

  it("does not treat a scored entry with non-array criteria or a numeric note as a dimension (Codex P2, PR 415)", () => {
    const details = {
      rubric: { score: 0.5, criteria: { accuracy: 1 } },
      remark: { score: 1, note: 7 },
    } as unknown as RewardDetails;
    expect(() => deriveVerdict({ reward: 0.5 }, details)).not.toThrow();
    const verdict = deriveVerdict({ reward: 0.5 }, details);
    expect(verdict.dimensions).toHaveLength(0);
    expect(verdict.foreignDetails).toBe(true);
  });

  it("does not treat a scored entry whose judge fields are not strings as a dimension (Codex P2, PR 415 r3)", () => {
    const details = { rubric: { score: 1, judge: { agent: {}, model: 3 } } } as unknown as RewardDetails;
    const verdict = deriveVerdict({ reward: 1 }, details);
    expect(verdict.dimensions).toHaveLength(0);
    expect(verdict.foreignDetails).toBe(true);
  });

  it("does not treat a scored entry whose criterion name is not a string as a dimension (Codex P2, PR 415 r4)", () => {
    const details = {
      rubric: { score: 0.5, criteria: [{ value: 1, weight: 1, name: {}, id: 3 }] },
    } as unknown as RewardDetails;
    const verdict = deriveVerdict({ reward: 0.5 }, details);
    expect(verdict.dimensions).toHaveLength(0);
    expect(verdict.foreignDetails).toBe(true);
  });

  it("folds RewardKit's list-form dimension (retries) into one dimension with pooled criteria (Codex P2, PR 415 r5)", () => {
    // Cut from services/worker/tests/data/harbor_criterion_judged_v1/recovery/
    // task-recovery__Lp7bgke/verifier/reward-details.json (reward.json: quality 0.25).
    const details = {
      quality: [
        {
          score: 1.0,
          criteria: [
            { id: "quality-recovered", name: "recovered", value: 1.0, raw: "yes", weight: 2.0, reasoning: "recovered after two rate limits: recovered" },
            { id: "quality-evidence", name: "evidence", value: 1.0, raw: "yes", weight: 1.0, reasoning: "recovered after two rate limits: evidence" },
          ],
          kind: "llm",
          judge: { model: "openai/gpt-5-mini", reasoning_effort: "medium", timeout: 10, files: [], atif_trajectory: null, reference: null, mode: "batched" },
          status: "scored",
          attempts: 3,
        },
        {
          score: 0.0,
          criteria: [
            { id: "quality-empty-agent", name: "empty_agent", value: 0.0, raw: false, weight: 4.0, reasoning: "No agent evidence was produced; judge was not called." },
          ],
          kind: "llm",
          judge: { model: "openai/gpt-5-mini", mode: "individual" },
          status: "scored",
          attempts: 0,
        },
      ],
      real_zero: { score: 0.0, criteria: [{ id: "real-zero", name: "real_zero", value: 0.0, raw: "no", weight: 1.0 }], kind: "llm", judge: { model: "openai/gpt-5-nano" } },
    } as unknown as RewardDetails;
    const verdict = deriveVerdict({ quality: 0.25, real_zero: 0.0 }, details);
    expect(verdict.foreignDetails).toBe(false);
    expect(verdict.hasDetails).toBe(true);
    expect(verdict.dimensions.map((d) => d.name)).toEqual(["quality", "real_zero"]);
    const quality = verdict.dimensions[0]!;
    expect(quality.criteria.map((c) => c.id)).toEqual(["quality-recovered", "quality-evidence", "quality-empty-agent"]);
    expect(quality.score).toBe(0.25);
    expect(quality.judgeModel).toBe("openai/gpt-5-mini");
  });

  it("still treats the platform's own {dim: {score}} shape as dimensions", () => {
    const verdict = deriveVerdict(
      { reward: 1, tests: 1 },
      { tests: { score: 1, kind: "programmatic", criteria: [] } },
    );
    expect(verdict.dimensions).toHaveLength(1);
    expect(verdict.hasDetails).toBe(true);
    expect(verdict.foreignDetails).toBe(false);
  });
});

// 451: the row `_ingest_criterion_results` stores for a grade_details.json grader
// (apex-agents-v1.1, job 55380b97), as `GET /trials/{id}` returns it.
const STORED_APEX = {
  dimension: "reward",
  criterion_id: "ver_76649e1997c84be4859591a617c9627d",
  criterion_name: "verifier 1",
  score: 0,
  weight: 1,
  raw: "fail",
  reasoning: "## Evidence\nA different figure.",
  description: "States the impact is $7.1M",
  error: null,
  kind: "llm",
  judge_agent: null,
  judge_model: "vertex_ai/gemini-2.5-flash",
};

it("draws the verdict from stored criteria when the grader wrote no rewardkit file", () => {
  const reward = { reward: 0, ver_76649e1997c84be4859591a617c9627d: 0 };
  const details = rewardDetailsFromCriteria([STORED_APEX], reward);

  const verdict = deriveVerdict(reward, details);

  expect(verdict.hasDetails).toBe(true);
  expect(verdict.criteriaCount).toBe(1);
  const [criterion] = verdict.dimensions.flatMap((dimension) => dimension.criteria);
  expect(criterion.label).toBe("States the impact is $7.1M");
  expect(criterion.reasoning).toBe("## Evidence\nA different figure.");
  expect(criterion.passed).toBe(false);
});

it("has no details when no stored criterion binds to a scored dimension", () => {
  expect(rewardDetailsFromCriteria([], { reward: 1 })).toBeNull();
  expect(rewardDetailsFromCriteria([STORED_APEX], null)).toBeNull();
  expect(rewardDetailsFromCriteria([STORED_APEX], { mean_score: 1 })).toBeNull();
});

it("keeps every stored criterion of one dimension, in order, each with its own text", () => {
  const second = {
    ...STORED_APEX,
    criterion_id: "ver_06d203e730c947048d5667ab2c6c3c06",
    criterion_name: "verifier 2",
    score: 1,
    raw: "pass",
    description: "Names Rockford, Illinois",
    reasoning: "## Evidence\nThe city is named.",
  };
  const reward = { reward: 0.5 };

  const verdict = deriveVerdict(reward, rewardDetailsFromCriteria([STORED_APEX, second], reward));

  const criteria = verdict.dimensions.flatMap((dimension) => dimension.criteria);
  expect(criteria.map((criterion) => criterion.label)).toEqual([
    "States the impact is $7.1M",
    "Names Rockford, Illinois",
  ]);
  expect(criteria.map((criterion) => criterion.passed)).toEqual([false, true]);
  expect(criteria[1].reasoning).toBe("## Evidence\nThe city is named.");
});

it("reports an errored criterion as a note, never as a failed criterion", () => {
  // PR 445 T3: the row a verifier with `status != ok` stores.
  const errored = { ...STORED_APEX, score: null, raw: null, reasoning: null, error: "judge timed out" };
  const reward = { reward: 0 };

  const details = rewardDetailsFromCriteria([errored], reward);

  expect(details?.reward.criteria).toEqual([]);
  expect(details?.reward.note).toBe("verifier 1 errored: judge timed out");
  expect(deriveVerdict(reward, details).criteriaCount).toBe(0);
});


describe("mergeRewardDetails", () => {
  it("retains indexed reasoning and missing criteria in a partial report", () => {
    const criterion = { id: "city", name: "city", value: 1, weight: 1, reasoning: "Original explanation" };
    const stored = { reward: { score: 1, criteria: [criterion, { ...criterion, id: "other" }] } };
    const report = { reward: { score: 1, criteria: [{ ...criterion, reasoning: null }] } };
    const merged = mergeRewardDetails(report, stored);
    const verdict = deriveVerdict({ reward: 1 }, merged);
    expect(verdict.criteriaCount).toBe(2);
    expect(verdict.dimensions[0].criteria[0].reasoning).toBe("Original explanation");
    expect(deriveVerdict({ reward: 1 }, mergeRewardDetails({}, stored)).criteriaCount).toBe(2);
  });
});


it("retains judged criteria beside a native criterion error", () => {
  const details = { reward: { score: 0.5, criteria: [
    { id: "ok", name: "ok", value: 1, weight: 1, reasoning: "Matched" },
    { id: "error", name: "error", value: null, weight: 1, error: "Judge timed out" },
  ] } } as unknown as RewardDetails;
  const verdict = deriveVerdict({ reward: 0.5 }, details);
  expect(verdict.criteriaCount).toBe(1);
  expect(verdict.dimensions[0].criteria[0].reasoning).toBe("Matched");
  expect(verdict.dimensions[0].note).toContain("Judge timed out");
});

it.each(["", "   ", "\n\t"])("keeps a scored criterion with a blank error %j", (error) => {
  const criterion = { id: "a", name: "a", value: 1, weight: 1, error };
  const verdict = deriveVerdict({ reward: 1 }, {
    reward: { score: 1, criteria: [criterion] },
  });
  expect(verdict.criteriaCount).toBe(1);
  expect(verdict.dimensions[0].note ?? "").not.toContain("errored");
});

describe("identifyCriteria", () => {
  // `test_criterion_ids_match_the_shared_cases_the_web_reads` checks ingest against this file.
  const CASES = JSON.parse(readFileSync("../services/api/tests/fixtures/criterion_ids_cases.json", "utf8"));

  it.each([["codex", "agent"], ["team-harness", "team"]])("names a %s report's criteria as ingest does", (agent, mode) => {
    const named = identifyCriteria(CASES.report, agent, null) as Record<string, unknown>;
    const ids = Object.entries(named).flatMap(([dimension, value]) =>
      [value].flat().flatMap((leaf) => (leaf as { criteria: { id: string }[] }).criteria.map(({ id }) => [dimension, id])));
    expect(ids).toEqual(CASES[mode]);
  });

  it("shows a grouped grader's checks under the group's score and its checks' own kind", () => {
    const verdict = deriveVerdict({ grouped: 0.5 }, identifyCriteria(CASES.report, "team-harness", null));
    const grouped = verdict.dimensions.find(({ name }) => name === "grouped");
    expect(grouped).toMatchObject({ score: 0.5, kind: "programmatic", passedCount: 1, totalWeight: 2, agrees: true });
  });

  it("keeps each group's own score when a report with no stored rows lists several", () => {
    const leaf = (value: number, name: string) => ({ score: value, criteria: [{ name, value, weight: 1 }] });
    const group = (score: number, ...details: object[]) =>
      ({ kind: "group", score, components: details.map((detail) => ({ detail })) });
    const report = { reward: [group(1, leaf(1, "a")), group(0.5, leaf(0, "b"), leaf(1, "c"))] } as unknown as RewardDetails;
    const verdict = deriveVerdict(null, identifyCriteria(report, "codex", null));
    expect(verdict.dimensions[0]).toMatchObject({ score: 0.5, passedCount: 2, totalWeight: 3 });
  });

  const judged = (kind: string, agent: string, model: string) =>
    ({ score: 1, kind, judge: { agent, model }, criteria: [{ name: `${agent}-${model}`, value: 1, weight: 1 }] });
  const groupOf = (...leaves: object[]) =>
    ({ reward: { kind: "group", score: 1, components: leaves.map((detail) => ({ detail })) } }) as unknown as RewardDetails;
  const provenance = (report: RewardDetails) => {
    const { kind, judgeAgent, judgeModel } = deriveVerdict(null, identifyCriteria(report, "codex", null)).dimensions[0];
    return { kind, judgeAgent, judgeModel };
  };

  it.each([
    ["agents", judged("llm", "codex", "m"), judged("llm", "claude-code", "m"), { kind: "llm", judgeAgent: null, judgeModel: null }],
    ["models", judged("llm", "codex", "m"), judged("llm", "codex", "n"), { kind: "llm", judgeAgent: null, judgeModel: null }],
    ["kinds", judged("llm", "codex", "m"), judged("agent", "codex", "m"), { kind: null, judgeAgent: "codex", judgeModel: "m" }],
  ])("names nothing for a group whose leaves have different judge %s", (_, first, second, expected) => {
    expect(provenance(groupOf(first, second))).toEqual(expected);
  });

  it("keeps the kind and judge every checked leaf of a group has", () => {
    const report = groupOf(judged("llm", "codex", "m"), { score: 0 }, judged("llm", "codex", "m"));
    expect(provenance(report)).toEqual({ kind: "llm", judgeAgent: "codex", judgeModel: "m" });
  });

  it.each([["codex", ["a"]], ["team-harness", ["a", "a#2"]]])("merges a %s report with its stored rows without doubling a check", (agent, ids) => {
    const check = { name: "a", value: 1, weight: 1 };
    const report = { reward: { score: 1, criteria: [check, check] } } as unknown as RewardDetails;
    const rows = ids.map((id) => ({
      dimension: "reward", criterion_id: id, criterion_name: "a", score: 1, weight: 1, raw: null,
      reasoning: null, description: null, error: null, kind: null, judge_agent: null, judge_model: null,
    }));
    const stored = rewardDetailsFromCriteria(rows, { reward: 1 });
    const merged = mergeRewardDetails(identifyCriteria(report, agent, stored), stored);
    expect(deriveVerdict({ reward: 1 }, merged).dimensions[0].criteria.map(({ id }) => id)).toEqual(ids);
  });

  it.each(["codex", "team-harness"])("keeps a %s name apart from a later retry's id", (agent) => {
    const retry = (check: object) => ({ score: 1, criteria: [{ value: 1, weight: 1, ...check }] });
    const report = { reward: [retry({ name: "a" }), retry({ id: "a", name: "b" })] } as unknown as RewardDetails;
    const verdict = deriveVerdict({ reward: 1 }, identifyCriteria(report, agent, null));
    expect(verdict.dimensions[0].criteria.map(({ id }) => id)).toEqual(["a#2", "a"]);
  });
});
