import { describe, expect, it } from "vitest";

import type { RealTrialRecord, RewardDetails } from "@/contracts/atif";

import {
  analyzeFailures,
  classifyHarnessException,
  deriveAgreement,
  type TrialOutcome,
} from "./failure-modes";
import { deriveVerdict } from "./verifier";
import claudeCodeSample from "@/data/real/sample-claude-code.json";
import codexSample from "@/data/real/sample-codex.json";

const CODEX = codexSample as unknown as RealTrialRecord;
const CLAUDE = claudeCodeSample as unknown as RealTrialRecord;

function outcomeOf(record: RealTrialRecord): TrialOutcome {
  return {
    trialId: record.id,
    agent: record.trajectory.agent.name,
    model: record.trajectory.agent.model_name ?? null,
    verdict: deriveVerdict(record.reward, record.rewardDetails),
    exceptionType: record.exceptionType,
  };
}

/** Both real runs of apex-agents/world131-ib-05 — codex 1.0, claude-code 0.857. */
const REAL_PAIR = [outcomeOf(CODEX), outcomeOf(CLAUDE)];

/* ── synthetic outcomes, for shapes the corpus does not contain ────────── */

function synthetic(
  agent: string,
  criteria: readonly { name: string; value: number; weight?: number }[],
  over: Partial<TrialOutcome> = {},
  /** Explicit ids, for staging the name-collision case. */
  ids?: readonly string[],
): TrialOutcome {
  const details: RewardDetails = {
    mean_score: {
      score: 0,
      // The id is the join key and is stable across gradings, so it must NOT
      // vary by agent — that is exactly what real rewardkit output does.
      criteria: criteria.map((c, i) => ({
        id: ids?.[i] ?? `ver_${c.name}`,
        name: c.name,
        value: c.value,
        weight: c.weight ?? 1,
        description: `states ${c.name}`,
        reasoning: "synthetic",
      })),
    },
  };
  return {
    trialId: `trl_${agent}`,
    agent,
    model: `${agent}-model`,
    verdict: deriveVerdict({ reward: 0 }, details),
    exceptionType: null,
    ...over,
  };
}

describe("deriveAgreement — real cross-agent pair", () => {
  it("joins the two gradings on rewardkit's stable criterion id", () => {
    const codexIds = (CODEX.rewardDetails?.mean_score.criteria ?? []).map((c) => c.id);
    const claudeIds = (CLAUDE.rewardDetails?.mean_score.criteria ?? []).map((c) => c.id);
    expect(codexIds.length).toBeGreaterThan(0);
    expect([...codexIds].sort()).toEqual([...claudeIds].sort());

    const agreement = deriveAgreement(REAL_PAIR);
    expect(agreement).toHaveLength(codexIds.length);
    expect(agreement.every((a) => a.total === 2)).toBe(true);
  });

  it("does not join on `name`, which rewardkit truncates to 40 characters", () => {
    // Real names are capped at 40 chars and the corpus already contains
    // dimensions with two criteria sharing one truncated name. Joining on
    // them would merge distinct criteria and report agreement between things
    // that were never compared.
    const names = (CODEX.rewardDetails?.mean_score.criteria ?? []).map((c) => c.name);
    expect(Math.max(...names.map((n) => n.length))).toBeLessThanOrEqual(40);

    const collide = deriveAgreement([
      synthetic("a", [{ name: "same_truncated_name", value: 1 }], {}, ["ver_one"]),
      synthetic("a2", [{ name: "same_truncated_name", value: 0 }], {}, ["ver_two"]),
    ]);
    expect(collide).toHaveLength(2);
    expect(collide.every((c) => c.total === 1)).toBe(true);
  });

  it("finds the criteria that actually separated the two agents", () => {
    const agreement = deriveAgreement(REAL_PAIR);
    const discriminating = agreement.filter((a) => a.discriminating);
    expect(discriminating.length).toBeGreaterThan(0);
    for (const criterion of discriminating) {
      expect(new Set(criterion.outcomes.map((o) => o.passed)).size).toBe(2);
    }
  });

  it("sorts unanimous failures to the top, since they may indict the task", () => {
    const agreement = deriveAgreement([
      synthetic("a", [{ name: "shared_fail", value: 0 }, { name: "split", value: 1 }]),
      synthetic("b", [{ name: "shared_fail", value: 0 }, { name: "split", value: 0 }]),
    ]);
    expect(agreement[0].name).toBe("shared_fail");
    expect(agreement[0].unanimousFailure).toBe(true);
  });

  it("classifies unanimous pass, unanimous fail, and split", () => {
    const agreement = deriveAgreement([
      synthetic("a", [
        { name: "both_pass", value: 1 },
        { name: "both_fail", value: 0 },
        { name: "split", value: 1 },
      ]),
      synthetic("b", [
        { name: "both_pass", value: 1 },
        { name: "both_fail", value: 0 },
        { name: "split", value: 0 },
      ]),
    ]);
    const by = Object.fromEntries(agreement.map((a) => [a.name, a]));
    expect(by.both_pass.unanimousPass).toBe(true);
    expect(by.both_fail.unanimousFailure).toBe(true);
    expect(by.split.discriminating).toBe(true);
    expect(by.split.unanimousFailure).toBe(false);
  });

  it("excludes void trials from agreement entirely", () => {
    const agreement = deriveAgreement([
      synthetic("a", [{ name: "c", value: 1 }]),
      { ...synthetic("b", [{ name: "c", value: 0 }]), exceptionType: "RewardFileNotFoundError", verdict: deriveVerdict(null, null) },
    ]);
    // Only the graded trial contributes an outcome, and the void agent's
    // failure does not appear anywhere in it.
    expect(agreement[0].total).toBe(1);
    expect(agreement[0].outcomes.map((o) => o.agent)).toEqual(["a"]);
    expect(agreement[0].failedBy).toBe(0);

    // …and with one agent left standing, no unanimity is claimed. This
    // assertion previously read `unanimousPass: true`, which was a
    // cross-model verdict drawn from a single model.
    expect(agreement[0].unanimousPass).toBe(false);
  });
});

describe("analyzeFailures — the real pair", () => {
  const analysis = analyzeFailures(
    { taskName: "apex-agents/world131-ib-05", oracleStatus: "not_run" },
    REAL_PAIR,
  );

  it("reports both agents and no voids", () => {
    expect(analysis.agents).toEqual(["claude-code", "codex"]);
    expect(analysis.gradedTrials).toBe(2);
    expect(analysis.voids).toEqual([]);
  });

  it("computes discrimination as the fraction of criteria that split them", () => {
    expect(analysis.discrimination).not.toBeNull();
    expect(analysis.discrimination as number).toBeGreaterThan(0);
    expect(analysis.discrimination as number).toBeLessThanOrEqual(1);

    const expected =
      analysis.agreement.filter((a) => a.discriminating).length / analysis.agreement.length;
    expect(analysis.discrimination).toBeCloseTo(expected, 10);
  });

  it("raises the agent-attributable signal, because the agents differed", () => {
    const codes = analysis.signals.map((s) => s.code);
    expect(codes).toContain("capability_spread");
    const signal = analysis.signals.find((s) => s.code === "capability_spread");
    expect(signal?.bucket).toBe("agent");
    expect(signal?.basis).toBe("derived");
  });

  it("does not claim the task is broken when the agents disagree", () => {
    expect(analysis.signals.filter((s) => s.bucket === "task")).toEqual([]);
  });
});

describe("analyzeFailures — attribution rules", () => {
  it("attributes to the harness and excludes the void from the graded count", () => {
    const analysis = analyzeFailures({ taskName: "t", oracleStatus: "pass" }, [
      synthetic("a", [{ name: "c", value: 1 }]),
      {
        ...synthetic("b", []),
        exceptionType: "RewardFileNotFoundError",
        verdict: deriveVerdict(null, null),
      },
    ]);

    expect(analysis.gradedTrials).toBe(1);
    expect(analysis.voids).toEqual([{ trialId: "trl_b", agent: "b", gateError: "reward_file_missing" }]);
    const harness = analysis.signals.find((s) => s.bucket === "harness");
    expect(harness?.code).toBe("reward_file_missing");
    expect(harness?.title).toMatch(/not a score/);
  });

  it("does not void a trial that raised but still produced a reward", () => {
    // A run can raise after grading. Throwing that score away loses signal.
    const analysis = analyzeFailures({ taskName: "t", oracleStatus: "pass" }, [
      { ...synthetic("a", [{ name: "c", value: 1 }]), exceptionType: "NonZeroAgentExitCodeError" },
    ]);
    expect(analysis.voids).toEqual([]);
    expect(analysis.gradedTrials).toBe(1);
  });

  it("attributes a failing oracle to the task, derived", () => {
    const analysis = analyzeFailures({ taskName: "t", oracleStatus: "fail" }, [
      synthetic("a", [{ name: "c", value: 0 }]),
    ]);
    const signal = analysis.signals.find((s) => s.code === "oracle_below_one");
    expect(signal?.bucket).toBe("task");
    expect(signal?.basis).toBe("derived");
  });

  it("refuses to call unanimous failure task-attributable when the oracle passes", () => {
    // SPEC §8.4e: oracle 1.0 with everything flat at the floor is "genuinely
    // hard, OR the scaffold is the bottleneck" — flag for review, never
    // auto-reject. So the bucket must be `undetermined`, not `task`.
    const analysis = analyzeFailures({ taskName: "t", oracleStatus: "pass" }, [
      synthetic("a", [{ name: "c", value: 0 }]),
      synthetic("b", [{ name: "c", value: 0 }]),
    ]);
    const signal = analysis.signals.find((s) => s.code === "unanimous_criterion_failure");
    expect(signal?.bucket).toBe("undetermined");
    expect(signal?.evidence).toMatch(/never auto-reject/);
  });

  it("calls unanimous failure task-attributable when no oracle vouches for the task", () => {
    const analysis = analyzeFailures({ taskName: "t", oracleStatus: "not_run" }, [
      synthetic("a", [{ name: "c", value: 0 }]),
      synthetic("b", [{ name: "c", value: 0 }]),
    ]);
    expect(analysis.signals.find((s) => s.code === "unanimous_criterion_failure")?.bucket).toBe("task");
  });

  it("flags zero discrimination as an item that ranks nothing", () => {
    const analysis = analyzeFailures({ taskName: "t", oracleStatus: "pass" }, [
      synthetic("a", [{ name: "c", value: 1 }]),
      synthetic("b", [{ name: "c", value: 1 }]),
    ]);
    expect(analysis.discrimination).toBe(0);
    expect(analysis.signals.find((s) => s.code === "zero_discrimination")?.bucket).toBe("task");
  });

  it("withholds a discrimination number for a single agent", () => {
    const analysis = analyzeFailures({ taskName: "t", oracleStatus: "pass" }, [
      synthetic("a", [{ name: "c", value: 0 }]),
    ]);
    expect(analysis.discrimination).toBeNull();
    expect(analysis.signals.find((s) => s.code === "insufficient_spread")?.bucket).toBe("undetermined");
    // …and it must not have raised a cross-model claim off one model.
    expect(analysis.signals.map((s) => s.code)).not.toContain("unanimous_criterion_failure");
  });

  it("marks the mode and remediation as needing the analyzer, with no invented evidence", () => {
    const analysis = analyzeFailures({ taskName: "t", oracleStatus: "fail" }, [
      synthetic("a", [{ name: "c", value: 0 }]),
      synthetic("b", [{ name: "c", value: 0 }]),
    ]);
    const pending = analysis.signals.find((s) => s.basis === "needs-analysis");
    expect(pending?.code).toBe("mode_and_remediation");
    expect(pending?.evidence).toBe("");
  });

  it("every derived signal carries evidence, and only pending ones do not", () => {
    const analysis = analyzeFailures({ taskName: "t", oracleStatus: "fail" }, [
      synthetic("a", [{ name: "c", value: 0 }, { name: "d", value: 1 }]),
      synthetic("b", [{ name: "c", value: 0 }, { name: "d", value: 0 }]),
    ]);
    for (const signal of analysis.signals) {
      if (signal.basis === "derived") expect(signal.evidence.length).toBeGreaterThan(0);
      else expect(signal.evidence).toBe("");
    }
  });

  it("handles a task with no trials at all", () => {
    const analysis = analyzeFailures({ taskName: "t", oracleStatus: "not_run" }, []);
    expect(analysis.gradedTrials).toBe(0);
    expect(analysis.agreement).toEqual([]);
    expect(analysis.discrimination).toBeNull();
    expect(analysis.signals).toEqual([]);
  });
});

describe("classifyHarnessException", () => {
  it("maps the exception types the real corpus contains", () => {
    expect(classifyHarnessException("RewardFileNotFoundError")).toBe("reward_file_missing");
    expect(classifyHarnessException("FileNotFoundError")).toBe("artifact_missing");
    expect(classifyHarnessException("NonZeroAgentExitCodeError")).toBe("harness_error");
  });

  it("uses the honest catch-all rather than the nearest wrong bucket", () => {
    expect(classifyHarnessException("SomeFutureHarborError")).toBe("harness_error");
  });
});

/* ─────────────────────────────────────────────────────────────────────────
   Regressions found by independent review
   ───────────────────────────────────────────────────────────────────────── */

describe("partial coverage cannot produce a cross-model conclusion", () => {
  /** Two agents, but only agent `a` was graded on `solo`. */
  const partial = [
    synthetic("a", [{ name: "shared", value: 1 }, { name: "solo", value: 0 }], {}, [
      "ver_shared",
      "ver_solo",
    ]),
    synthetic("b", [{ name: "shared", value: 0 }], {}, ["ver_shared"]),
  ];

  it("does not call a criterion 'failed by every agent' on one agent's evidence", () => {
    // Rubrics drift between gradings, so a criterion can appear in one
    // agent's reward-details and not another's. It scored total:1,
    // failedBy:1 and came out unanimousFailure — a cross-model verdict from
    // a single model, which is the one inference this module exists to block.
    const agreement = deriveAgreement(partial);
    const solo = agreement.find((c) => c.name === "solo");
    expect(solo?.total).toBe(1);
    expect(solo?.fullyGraded).toBe(false);
    expect(solo?.unanimousFailure).toBe(false);
  });

  it("keeps the fully-graded criterion comparable", () => {
    const shared = deriveAgreement(partial).find((c) => c.name === "shared");
    expect(shared?.fullyGraded).toBe(true);
    expect(shared?.discriminating).toBe(true);
  });

  it("excludes partially-graded criteria from discrimination", () => {
    // Counting `solo` in the denominator halves discrimination on nothing but
    // rubric drift, and can trip the zero_discrimination blocker.
    const analysis = analyzeFailures({ taskName: "t", oracleStatus: "pass" }, partial);
    expect(analysis.discrimination).toBe(1);
    expect(analysis.signals.map((s) => s.code)).not.toContain("zero_discrimination");
    expect(analysis.signals.map((s) => s.code)).not.toContain("unanimous_criterion_failure");
  });

  it("never marks anything unanimous when only one agent was graded", () => {
    const agreement = deriveAgreement([synthetic("a", [{ name: "c", value: 0 }])]);
    expect(agreement[0].unanimousFailure).toBe(false);
    expect(agreement[0].unanimousPass).toBe(false);
  });

  it("still finds a genuine unanimous failure when both agents were graded", () => {
    const analysis = analyzeFailures({ taskName: "t", oracleStatus: "not_run" }, [
      synthetic("a", [{ name: "c", value: 0 }]),
      synthetic("b", [{ name: "c", value: 0 }]),
    ]);
    expect(analysis.signals.find((s) => s.code === "unanimous_criterion_failure")?.bucket).toBe("task");
  });
});

describe("the unanimous-failure sentence counts its agents", () => {
  const failing = (agent: string) => synthetic(agent, [{ name: "c", value: 0 }]);

  it("says 'both' for two agents", () => {
    const analysis = analyzeFailures({ taskName: "t", oracleStatus: "pass" }, [
      failing("claude-code"),
      failing("codex"),
    ]);
    const signal = analysis.signals.find((s) => s.code === "unanimous_criterion_failure");
    expect(signal?.evidence).toMatch(/claude-code and codex both failed/);
  });

  it("does not say 'both' for three agents", () => {
    // It read "claude-code, codex and gemini both failed".
    const analysis = analyzeFailures({ taskName: "t", oracleStatus: "pass" }, [
      failing("claude-code"),
      failing("codex"),
      failing("gemini"),
    ]);
    const signal = analysis.signals.find((s) => s.code === "unanimous_criterion_failure");
    expect(signal?.evidence).not.toMatch(/both/);
    expect(signal?.evidence).toMatch(/all 3 agents failed/);
  });

  it("agrees with itself about singular and plural criteria", () => {
    const analysis = analyzeFailures({ taskName: "t", oracleStatus: "pass" }, [
      failing("a"),
      failing("b"),
    ]);
    const signal = analysis.signals.find((s) => s.code === "unanimous_criterion_failure");
    expect(signal?.title).toMatch(/^1 criterion failed by every agent$/);
    expect(signal?.evidence).toMatch(/the same criterion/);
  });
});
