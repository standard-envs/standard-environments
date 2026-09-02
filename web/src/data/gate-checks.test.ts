/**
 * The gate as per-check facts (ticket 135).
 *
 * The old mapping had one state machine for all four chips: "pending unless
 * the whole gate finished, then pass or fail". That collapsed three different
 * things a rung can be in — never asked, asked and answered, asked and unable
 * to answer — into two, so an imported task that had simply never been gated
 * looked identical to one mid-ladder, and `canary: absent` read as a failure
 * on tasks that legitimately carry no canary of ours.
 *
 * Each case below is one of those distinctions.
 */

import { describe, expect, it } from "vitest";

import { gateChecks, gateErrorLabel } from "./authoring-client";

type GateWire = Parameters<typeof gateChecks>[0];

function wire(overrides: Partial<NonNullable<GateWire>> = {}): GateWire {
  return {
    nop_reward: null,
    oracle_reward: null,
    nop_exceptions: null,
    oracle_exceptions: null,
    gate_error: null,
    canary_present: true,
    schema_valid: true,
    quality_check_passed: false,
    checked_at: null,
    passed: false,
    outcome: "not_run",
    rungs: [],
    quality_report: null,
    ...overrides,
  };
}

function byId(gate: GateWire) {
  return Object.fromEntries(gateChecks(gate).map((check) => [check.id, check]));
}

describe("gateChecks", () => {
  it("names all five facts, once each", () => {
    expect(gateChecks(wire()).map((check) => check.id)).toEqual([
      "schema",
      "canary",
      "nop",
      "oracle",
      "check",
    ]);
  });

  it("treats canary as provenance, never as a verdict", () => {
    // An imported bundle: valid schema, no canary of ours. That is not a
    // failure of anything (principal, 2026-08-26).
    const checks = byId(wire({ canary_present: false, schema_valid: true }));
    expect(checks.canary.kind).toBe("info");
    expect(checks.canary.status).not.toBe("fail");
    expect(checks.schema.status).toBe("pass");
  });

  it("says not run rather than failed when a rung has never been asked", () => {
    const checks = byId(wire());
    expect(checks.nop.status).toBe("not_run");
    expect(checks.oracle.status).toBe("not_run");
    expect(checks.check.status).toBe("not_run");
  });

  it("offers exactly the rungs that have never run", () => {
    const fresh = gateChecks(wire()).filter((check) => check.offerable);
    expect(fresh.map((check) => check.id)).toEqual(["nop", "oracle"]);

    // A clean prior result makes re-running pointless, so the button gives
    // way to the recorded result (principal, 2026-08-26).
    const ran = gateChecks(
      wire({
        nop_reward: 0,
        nop_exceptions: 0,
        oracle_reward: 1,
        oracle_exceptions: 0,
        checked_at: "2026-08-27T10:00:00Z",
      }),
    ).filter((check) => check.offerable);
    expect(ran).toEqual([]);
  });

  it("keeps a void rung apart from a rung that scored badly", () => {
    const voided = byId(
      wire({ nop_reward: null, nop_exceptions: 1, gate_error: "verifier_failed" }),
    );
    expect(voided.nop.status).toBe("void");
    expect(voided.nop.detail).toBe(gateErrorLabel("verifier_failed"));

    const scored = byId(wire({ nop_reward: 0.5, nop_exceptions: 0 }));
    expect(scored.nop.status).toBe("fail");
    expect(scored.nop.detail).toContain("0.5");
  });

  it("shows the check rung running while the ladder is still climbing", () => {
    const climbing = byId(
      wire({
        nop_reward: 0,
        nop_exceptions: 0,
        oracle_reward: 1,
        oracle_exceptions: 0,
        checked_at: null,
      }),
    );
    expect(climbing.check.status).toBe("running");
  });

  it("passes the check rung only on recorded evidence", () => {
    const passed = byId(
      wire({
        nop_reward: 0,
        nop_exceptions: 0,
        oracle_reward: 1,
        oracle_exceptions: 0,
        quality_check_passed: true,
        checked_at: "2026-08-27T10:00:00Z",
        passed: true,
        outcome: "passing",
      }),
    );
    expect(passed.check.status).toBe("pass");
  });

  it("uses server-owned rung lifecycle and retains the analyze report", () => {
    const checks = byId(
      wire({
        rungs: [
          { rung: "nop", status: "pass", job_id: crypto.randomUUID(), trial_id: null },
          {
            rung: "oracle",
            status: "running",
            job_id: crypto.randomUUID(),
            trial_id: null,
          },
          {
            rung: "check",
            status: "pass",
            job_id: crypto.randomUUID(),
            trial_id: "11111111-1111-4111-8111-111111111111",
          },
        ],
        quality_report: {
          trial_id: "11111111-1111-4111-8111-111111111111",
          agent: "claude-code",
          model: "claude-sonnet-4-6",
          criteria: [
            { id: "taskgen_quality", outcome: "pass", explanation: "checked" },
          ],
        },
      }),
    );

    expect(checks.oracle.status).toBe("running");
    expect(checks.check.trialId).toBe("11111111-1111-4111-8111-111111111111");
    expect(checks.check.report?.criteria).toEqual([
      { id: "taskgen_quality", outcome: "pass", explanation: "checked" },
    ]);
  });

  it("retains the active rung's worker-published live stream", () => {
    const streamRef = `${crypto.randomUUID()}:nop__live`;
    const checks = byId(
      wire({
        rungs: [
          {
            rung: "nop",
            status: "running",
            job_id: crypto.randomUUID(),
            trial_id: null,
            live_trial_ids: [streamRef],
          },
        ],
      }),
    );

    expect(checks.nop.liveTrialIds).toEqual([streamRef]);
  });

  it.each([
    ["docker", null, "Docker"],
    ["gcpbatch", "us-east1", "GCP Batch · us-east1"],
  ])("retains the active %s execution lane", (environment, region, label) => {
    const jobId = crypto.randomUUID();
    const checks = byId(
      wire({
        rungs: [
          {
            rung: "nop",
            status: "running",
            job_id: jobId,
            trial_id: null,
            environment,
            region,
          },
        ],
      }),
    );

    expect(checks.nop).toMatchObject({
      status: "running",
      jobId,
      executionLane: label,
    });
  });

  it("keeps failure detail on server-owned rung lifecycle", () => {
    const checks = byId(
      wire({
        nop_reward: 0.5,
        nop_exceptions: 0,
        oracle_reward: null,
        oracle_exceptions: 1,
        gate_error: "verifier_failed",
        rungs: [
          { rung: "nop", status: "fail", job_id: crypto.randomUUID(), trial_id: null },
          {
            rung: "oracle",
            status: "void",
            job_id: crypto.randomUUID(),
            trial_id: null,
          },
          { rung: "check", status: "not_run", job_id: null, trial_id: null },
        ],
      }),
    );

    expect(checks.nop.detail).toBe("scored 0.5");
    expect(checks.oracle.detail).toBe(gateErrorLabel("verifier_failed"));
  });

  it("offers no rung while a server-owned ladder is active", () => {
    const offered = gateChecks(
      wire({
        rungs: [
          { rung: "nop", status: "pending", job_id: crypto.randomUUID(), trial_id: null },
          { rung: "oracle", status: "not_run", job_id: null, trial_id: null },
          { rung: "check", status: "not_run", job_id: null, trial_id: null },
        ],
      }),
    ).filter((check) => check.offerable);

    expect(offered).toEqual([]);
  });

  it("never offers the worker-chained check rung as independently runnable", () => {
    const checks = byId(
      wire({
        rungs: [
          { rung: "nop", status: "pass", job_id: crypto.randomUUID(), trial_id: null },
          {
            rung: "oracle",
            status: "pass",
            job_id: crypto.randomUUID(),
            trial_id: null,
          },
          {
            rung: "check",
            status: "not_run",
            job_id: null,
            trial_id: null,
          },
        ],
      }),
    );

    expect(checks.check.status).toBe("not_run");
    expect(checks.check.offerable).toBe(false);
  });

  it("renders an unknown server error code verbatim rather than dropping it", () => {
    // A stale enum mirror crashed the whole task page once; the rule since is
    // that a code nobody has labelled is still shown.
    expect(gateErrorLabel("something_new_the_server_says")).toBe(
      "something_new_the_server_says",
    );
    expect(gateErrorLabel("judge_unavailable")).toBe(
      "the rubric's judge could not be reached",
    );
    expect(gateErrorLabel(null)).toBeUndefined();
  });

  it("has no opinion at all when there is no gate row", () => {
    expect(gateChecks(null).every((check) => check.status === "not_run")).toBe(
      true,
    );
  });
});
