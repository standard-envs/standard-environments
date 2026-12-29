import { afterEach, describe, expect, it, vi } from "vitest";

import {
  loadForkComparison,
  runForkGate,
} from "./fork-comparison-client";
import { apiUrl } from "./test-support";

const DRAFT_ID = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
const REVISION_ID = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
const PARENT_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const PARENT_DIGEST = `sha256:${"a".repeat(64)}`;
const FORK_DIGEST = `sha256:${"b".repeat(64)}`;
const MEMBER_ONE = "11111111-1111-4111-8111-111111111111";
const MEMBER_TWO = "22222222-2222-4222-8222-222222222222";
const TRIAL_ONE = "33333333-3333-4333-8333-333333333333";
const TRIAL_TWO = "44444444-4444-4444-8444-444444444444";
const TRIAL_THREE = "55555555-5555-4555-8555-555555555555";

function response(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function criterion(
  id: string,
  statement: string,
  weight: number,
) {
  return {
    id,
    statement,
    kind: "programmatic",
    path: `tests/${id}.py`,
    dimension: "ledger",
    function: "rk.file_exists",
    config: {},
    weight,
    rubric: null,
    shared: false,
  };
}

function measuredGate(
  outcome = "passing",
  nopReward = 0,
  oracleReward = 1,
) {
  return {
    nop_reward: nopReward,
    oracle_reward: oracleReward,
    nop_exceptions: 0,
    oracle_exceptions: 0,
    gate_error: null,
    canary_present: true,
    schema_valid: true,
    quality_check_passed: true,
    checked_at: "2026-08-21T12:00:00Z",
    passed: outcome === "passing",
    outcome,
  };
}

function draftWorkspace(overrides: Record<string, unknown> = {}) {
  const current = {
    revision_id: REVISION_ID,
    sequence: 1,
    manifest_digest: FORK_DIGEST,
    harbor_digest: FORK_DIGEST,
  };
  return {
    draft: {
      draft_id: DRAFT_ID,
      base_task_id: null,
      forked_from_digest: PARENT_DIGEST,
      org: "acme",
      name: "learned-widget",
      current,
      contributor_id: "dev-contributor",
      updated_at: "2026-08-21T12:00:00Z",
      state: "draft",
      submission_id: null,
      author_run_status: "not_run",
    },
    parent_task_id: PARENT_ID,
    revision_id: REVISION_ID,
    sequence: 1,
    manifest_digest: FORK_DIGEST,
    harbor_digest: FORK_DIGEST,
    forked_from_digest: PARENT_DIGEST,
    instruction: "Line one\nFork line",
    task_toml: '[task]\nname = "acme/learned-widget"\ntimeout = 10',
    app_slugs: ["clock", "docs"],
    criteria: {
      aggregation: "weighted_mean",
      criteria: [
        criterion("ledger", "Fork statement", 1),
        criterion("added", "Added statement", 1),
      ],
    },
    estimated_usd: 0.5,
    active_job_id: null,
    active_job_status: null,
    active_live_trial_ids: [],
    validity_gate: null,
    ...overrides,
  };
}

function parentWorkspace(
  validityGate: unknown = null,
  overrides: Record<string, unknown> = {},
) {
  return {
    task: {
      task_id: PARENT_ID,
      org: "acme",
      name: "proven-widget",
      digest: PARENT_DIGEST,
      app_slugs: ["clock", "sheets"],
    },
    validity_gate: validityGate,
    instruction: "Line one\nParent line",
    task_toml: '[task]\nname = "acme/proven-widget"\ntimeout = 10',
    criteria: {
      aggregation: "weighted_mean",
      criteria: [
        criterion("ledger", "Parent statement", 2),
        criterion("removed", "Removed statement", 1),
      ],
    },
    ...overrides,
  };
}

function diagnostics(reverse = false, digest = PARENT_DIGEST) {
  const members = [
    {
      member_id: MEMBER_ONE,
      provider: "anthropic",
      model: "claude",
    },
    {
      member_id: MEMBER_TWO,
      provider: "openai",
      model: "gpt",
    },
  ];
  const summaries = [
    { member_id: MEMBER_ONE, curve_shape: "step", rung_at_first_pass: "l1" },
    {
      member_id: MEMBER_TWO,
      curve_shape: "monotonic",
      rung_at_first_pass: "l2",
    },
  ];
  const points = [
    {
      member_id: MEMBER_ONE,
      evidence: [{ trial_id: TRIAL_ONE }, { trial_id: TRIAL_TWO }],
    },
    {
      member_id: MEMBER_TWO,
      evidence: [{ trial_id: TRIAL_THREE }],
    },
  ];
  const attributions = [
    { trial_id: TRIAL_ONE, bucket: "task", mode: "missing affordance" },
    { trial_id: TRIAL_TWO, bucket: "agent", mode: "navigation" },
  ];
  const gateHistory = [
    {
      checked_at: "2026-08-20T12:00:00Z",
      outcome: "oracle_below_one",
      rungs: [
        { rung: "nop", reward: 0 },
        { rung: "oracle", reward: 0.5 },
      ],
    },
    {
      checked_at: "2026-08-21T12:00:00Z",
      outcome: "passing",
      rungs: [
        { rung: "nop", reward: 0 },
        { rung: "oracle", reward: 1 },
      ],
    },
  ];
  const ordered = <T,>(values: T[]) => (reverse ? [...values].reverse() : values);
  return {
    schema_version: "diagnostics/v1",
    task_id: PARENT_ID,
    digest,
    hint_curve: {
      status: "measured",
      runs: [
        {
          model_set: { members: ordered(members) },
          points: ordered(points),
          summaries: ordered(summaries),
        },
      ],
    },
    failure_attribution: {
      status: "measured",
      runs: [
        {
          model_set: { members: ordered(members) },
          attributions: ordered(attributions),
        },
      ],
    },
    gate_history: {
      status: "measured",
      entries: ordered(gateHistory),
    },
  };
}

function mockComparisonFetch({
  draft = draftWorkspace(),
  parent = parentWorkspace(),
  diagnostic = diagnostics(),
}: {
  draft?: unknown;
  parent?: unknown;
  diagnostic?: unknown;
} = {}) {
  const fetch = vi
    .fn()
    .mockResolvedValueOnce(response(draft))
    .mockResolvedValueOnce(response(parent))
    .mockResolvedValueOnce(response(diagnostic));
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

afterEach(() => vi.unstubAllGlobals());

describe("fork comparison client", () => {
  it("builds compact bundle deltas and isolates the task identity-only TOML change", async () => {
    mockComparisonFetch();

    const comparison = await loadForkComparison(DRAFT_ID);

    expect(comparison.diff.instruction).toEqual({
      status: "changed",
      lines: [
        { kind: "unchanged", value: "Line one" },
        { kind: "removed", value: "Parent line" },
        { kind: "added", value: "Fork line" },
      ],
    });
    expect(comparison.diff.criteria).toEqual({
      status: "changed",
      changes: [
        {
          id: "added",
          status: "added",
          fields: [],
        },
        {
          id: "ledger",
          status: "changed",
          fields: [
            {
              field: "statement",
              parent: "Parent statement",
              fork: "Fork statement",
            },
            { field: "weight", parent: "2", fork: "1" },
          ],
        },
        {
          id: "removed",
          status: "removed",
          fields: [],
        },
      ],
    });
    expect(comparison.diff.apps).toEqual({
      status: "changed",
      added: ["docs"],
      removed: ["sheets"],
    });
    expect(comparison.diff.taskToml).toEqual({
      status: "unchanged",
      lines: [],
      identityChange: {
        parent: "acme/proven-widget",
        fork: "acme/learned-widget",
      },
    });
    expect(comparison.fork.instruments).toEqual({
      gate: { status: "not_measured" },
      criterionResults: { status: "not_measured" },
      hintCurve: { status: "not_measured" },
      failureAttribution: { status: "not_measured" },
    });
    expect(JSON.stringify(comparison.fork.instruments)).not.toMatch(
      /oracle 1\.00|missing affordance|first pass/,
    );
  });

  it.each([
    ["kind", { kind: "judge" }, "kind", "programmatic", "judge"],
    ["path", { path: "tests/material-v2.py" }, "path", "tests/material.py", "tests/material-v2.py"],
    ["dimension", { dimension: "quality" }, "dimension", "ledger", "quality"],
    ["function", { function: "rk.value_equals" }, "fn", "rk.file_exists", "rk.value_equals"],
    ["shared", { shared: true }, "shared", "false", "true"],
  ])(
    "includes a criterion %s change without unchanged fields",
    async (_label, forkPatch, expectedField, parentValue, forkValue) => {
      const parentCriterion = criterion("material", "Same statement", 1);
      const forkCriterion = { ...parentCriterion, ...forkPatch };
      mockComparisonFetch({
        draft: draftWorkspace({
          criteria: { aggregation: "weighted_mean", criteria: [forkCriterion] },
        }),
        parent: parentWorkspace(null, {
          criteria: { aggregation: "weighted_mean", criteria: [parentCriterion] },
        }),
      });

      const comparison = await loadForkComparison(DRAFT_ID);

      expect(comparison.diff.criteria.changes).toEqual([
        {
          id: "material",
          status: "changed",
          fields: [
            { field: expectedField, parent: parentValue, fork: forkValue },
          ],
        },
      ]);
    },
  );

  it("includes config changes as stable JSON and ignores object key order", async () => {
    const parentMaterial = {
      ...criterion("material", "Same statement", 1),
      config: { z: 1, nested: { beta: true, alpha: "before" } },
    };
    const forkMaterial = {
      ...parentMaterial,
      config: { nested: { alpha: "after", beta: true }, z: 1 },
    };
    const parentOrderOnly = {
      ...criterion("order-only", "Same statement", 1),
      config: { second: 2, first: 1 },
    };
    const forkOrderOnly = {
      ...parentOrderOnly,
      config: { first: 1, second: 2 },
    };
    mockComparisonFetch({
      draft: draftWorkspace({
        criteria: {
          aggregation: "weighted_mean",
          criteria: [forkMaterial, forkOrderOnly],
        },
      }),
      parent: parentWorkspace(null, {
        criteria: {
          aggregation: "weighted_mean",
          criteria: [parentMaterial, parentOrderOnly],
        },
      }),
    });

    const comparison = await loadForkComparison(DRAFT_ID);

    expect(comparison.diff.criteria.changes).toEqual([
      {
        id: "material",
        status: "changed",
        fields: [
          {
            field: "config",
            parent: '{"nested":{"alpha":"before","beta":true},"z":1}',
            fork: '{"nested":{"alpha":"after","beta":true},"z":1}',
          },
        ],
      },
    ]);
  });

  it("diffs two steps that reuse one criterion id as two criteria", async () => {
    const step = (name: string, statement: string) => ({
      ...criterion("g01", statement, 1),
      path: `steps/${name}/tests/recall/judge.toml`,
      dimension: `${name}/recall`,
    });
    mockComparisonFetch({
      draft: draftWorkspace({
        criteria: {
          aggregation: "weighted_mean",
          criteria: [step("review", "Finds the bug"), step("validator", "Checks it again")],
        },
      }),
      parent: parentWorkspace(null, {
        criteria: {
          aggregation: "weighted_mean",
          criteria: [step("review", "Finds the bug"), step("validator", "Checks it")],
        },
      }),
    });

    const comparison = await loadForkComparison(DRAFT_ID);

    expect(comparison.diff.criteria.changes).toEqual([
      {
        id: "validator/g01",
        status: "changed",
        fields: [{ field: "statement", parent: "Checks it", fork: "Checks it again" }],
      },
    ]);
  });

  it("includes rubric changes as stable, concise JSON", async () => {
    const parentCriterion = {
      ...criterion("material", "Same statement", 1),
      kind: "judge",
      rubric: {
        type: "binary",
        judge: "judge-v1",
        prompt: "Parent prompt",
        files: ["ledger.txt"],
        negated: false,
        optional: false,
      },
    };
    const forkCriterion = {
      ...parentCriterion,
      rubric: { ...parentCriterion.rubric, prompt: "Fork prompt" },
    };
    mockComparisonFetch({
      draft: draftWorkspace({
        criteria: { aggregation: "weighted_mean", criteria: [forkCriterion] },
      }),
      parent: parentWorkspace(null, {
        criteria: { aggregation: "weighted_mean", criteria: [parentCriterion] },
      }),
    });

    const comparison = await loadForkComparison(DRAFT_ID);

    expect(comparison.diff.criteria.changes).toEqual([
      {
        id: "material",
        status: "changed",
        fields: [
          {
            field: "rubric",
            parent:
              '{"files":["ledger.txt"],"judge":"judge-v1","negated":false,"optional":false,"prompt":"Parent prompt","type":"binary"}',
            fork:
              '{"files":["ledger.txt"],"judge":"judge-v1","negated":false,"optional":false,"prompt":"Fork prompt","type":"binary"}',
          },
        ],
      },
    ]);
  });

  it("normalizes only the first [task] name and preserves MCP server name changes", async () => {
    const parentToml = [
      "[task]",
      'name = "acme/proven-widget"',
      "[[environment.mcp_servers]]",
      'name = "filesystem"',
    ].join("\n");
    const forkToml = [
      "[task]",
      'name = "acme/learned-widget"',
      "[[environment.mcp_servers]]",
      'name = "filesystem-v2"',
    ].join("\n");
    mockComparisonFetch({
      draft: draftWorkspace({ task_toml: forkToml }),
      parent: parentWorkspace(null, { task_toml: parentToml }),
    });

    const comparison = await loadForkComparison(DRAFT_ID);

    expect(comparison.diff.taskToml.status).toBe("changed");
    expect(
      comparison.diff.taskToml.lines.filter((line) => line.kind !== "unchanged"),
    ).toEqual([
      { kind: "removed", value: 'name = "filesystem"' },
      { kind: "added", value: 'name = "filesystem-v2"' },
    ]);
    expect(JSON.stringify(comparison.diff.taskToml.lines)).not.toMatch(
      /acme\/(proven|learned)-widget/,
    );
  });

  it("bounds whole-field replacement when either text side exceeds 2000 lines", async () => {
    const parentInstruction = Array.from(
      { length: 2_001 },
      (_, index) => `parent ${index}`,
    ).join("\n");
    const forkInstruction = Array.from(
      { length: 2_001 },
      (_, index) => `fork ${index}`,
    ).join("\n");
    mockComparisonFetch({
      draft: draftWorkspace({ instruction: forkInstruction }),
      parent: parentWorkspace(null, { instruction: parentInstruction }),
    });

    const comparison = await loadForkComparison(DRAFT_ID);

    expect(comparison.diff.instruction).toEqual({
      status: "changed",
      lines: [
        {
          kind: "removed",
          value: "[parent field replaced: 2001 lines omitted]",
        },
        {
          kind: "added",
          value: "[fork field replacement: 2001 lines omitted]",
        },
      ],
    });
  });

  it("aggregates hint and attribution evidence independent of response order", async () => {
    mockComparisonFetch({ diagnostic: diagnostics(false) });
    const forward = await loadForkComparison(DRAFT_ID);
    vi.unstubAllGlobals();
    mockComparisonFetch({ diagnostic: diagnostics(true) });
    const reversed = await loadForkComparison(DRAFT_ID);

    expect(reversed.parent.instruments.hintCurve).toEqual(
      forward.parent.instruments.hintCurve,
    );
    expect(reversed.parent.instruments.failureAttribution).toEqual(
      forward.parent.instruments.failureAttribution,
    );
    expect(reversed.parent.instruments.gate).toEqual(
      forward.parent.instruments.gate,
    );
    expect(forward.parent.instruments.hintCurve).toEqual({
      status: "measured",
      summary:
        "1 run · 2 models · 2 members · 3 trials · first pass l1 ×1, l2 ×1 · shapes monotonic ×1, step ×1",
    });
    expect(forward.parent.instruments.failureAttribution).toEqual({
      status: "measured",
      summary:
        "1 run · 2 models · 2 members · 2 trials · agent: navigation ×1, task: missing affordance ×1",
    });
  });

  it("prefers authoritative parent validity_gate and falls back to latest history", async () => {
    mockComparisonFetch({
      parent: parentWorkspace(measuredGate("oracle_below_one", 0, 0.75)),
    });
    const authoritative = await loadForkComparison(DRAFT_ID);
    expect(authoritative.parent.instruments.gate).toEqual({
      status: "measured",
      summary: "oracle below one · nop 0.00 · oracle 0.75",
    });

    vi.unstubAllGlobals();
    mockComparisonFetch();
    const fallback = await loadForkComparison(DRAFT_ID);
    expect(fallback.parent.instruments.gate).toEqual({
      status: "measured",
      summary: "passing · nop 0.00 · oracle 1.00",
    });
  });

  it("orders gate history by parsed instants rather than timestamp spelling", async () => {
    const diagnostic = diagnostics();
    diagnostic.gate_history.entries = [
      {
        checked_at: "2026-08-21T01:00:00+02:00",
        outcome: "oracle_below_one",
        rungs: [
          { rung: "nop", reward: 0 },
          { rung: "oracle", reward: 0.5 },
        ],
      },
      {
        checked_at: "2026-08-20T23:30:00Z",
        outcome: "passing",
        rungs: [
          { rung: "nop", reward: 0 },
          { rung: "oracle", reward: 1 },
        ],
      },
    ];
    mockComparisonFetch({ diagnostic });

    const comparison = await loadForkComparison(DRAFT_ID);

    expect(comparison.parent.instruments.gate).toEqual({
      status: "measured",
      summary: "passing · nop 0.00 · oracle 1.00",
    });
  });

  it.each([
    ["draft id", { draft: { ...draftWorkspace().draft, draft_id: PARENT_ID } }],
    ["revision", { revision_id: PARENT_ID }],
    ["sequence", { sequence: 2 }],
    ["manifest digest", { manifest_digest: PARENT_DIGEST }],
    ["harbor digest", { harbor_digest: PARENT_DIGEST }],
    ["fork digest", { forked_from_digest: FORK_DIGEST }],
  ])("fails closed on incoherent draft workspace %s", async (_label, patch) => {
    const base = draftWorkspace();
    const draft =
      "draft" in patch
        ? { ...base, draft: patch.draft }
        : { ...base, ...patch };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(draft)));

    await expect(
      loadForkComparison(DRAFT_ID),
    ).rejects.toThrow("not one coherent revision");
  });

  it("fails closed when the draft has no visible parent", async () => {
    const base = draftWorkspace();
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        response({
          ...base,
          draft: { ...base.draft, forked_from_digest: null },
          parent_task_id: null,
          forked_from_digest: null,
        }),
      ),
    );

    await expect(
      loadForkComparison(DRAFT_ID),
    ).rejects.toThrow("not a fork with a visible parent");
  });

  it("fails closed when the parent digest disagrees with lineage", async () => {
    mockComparisonFetch({
      parent: {
        ...parentWorkspace(),
        task: { ...parentWorkspace().task, digest: FORK_DIGEST },
      },
    });

    await expect(
      loadForkComparison(DRAFT_ID),
    ).rejects.toThrow("lineage changed");
  });

  it("fails closed when diagnostics disagree with the parent digest", async () => {
    mockComparisonFetch({ diagnostic: diagnostics(false, FORK_DIGEST) });

    await expect(
      loadForkComparison(DRAFT_ID),
    ).rejects.toThrow("diagnostics changed");
  });

  it("runs only the exact preflighted revision without client cost overrides", async () => {
    const fetch = vi.fn().mockResolvedValue(response({ job_id: PARENT_ID }));
    vi.stubGlobal("fetch", fetch);

    await runForkGate(DRAFT_ID, REVISION_ID, 0.5);

    expect(fetch).toHaveBeenCalledWith(
      apiUrl(`/drafts/${DRAFT_ID}/gate`),
      {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          expected_revision_id: REVISION_ID,
          max_estimated_usd: 0.5,
        }),
      },
    );
  });

  it("maps a 409 carrying the current revision to a stale-revision remedy", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        response(
          {
            code: "revision_conflict",
            detail: "Draft revision is stale.",
            current_revision_id: PARENT_ID,
          },
          409,
        ),
      ),
    );

    await expect(
      runForkGate(DRAFT_ID, REVISION_ID, 0.5),
    ).rejects.toMatchObject({
      name: "ComparisonGateRunError",
      code: "stale_revision",
      remedy: "Reloaded the comparison to the current draft revision. Retry the gate.",
    });
  });

  it("maps credential and gate refusals to a typed adjacent remedy", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        response(
          {
            code: "credential_conflict",
            detail: "Credential selection is ambiguous.",
          },
          409,
        ),
      ),
    );

    await expect(
      runForkGate(DRAFT_ID, REVISION_ID, 0.5),
    ).rejects.toMatchObject({
      name: "ComparisonGateRunError",
      code: "credential_conflict",
      remedy: "Review saved credentials in Settings, then retry.",
    });
  });

  it.each(["platform_revalidation_unavailable", "owner_keys_revalidation_unavailable"])(
    "names the owner's keys when revalidation on them is unavailable (wire code %s)",
    async (wireCode) => {
      vi.stubGlobal(
        "fetch",
        vi.fn().mockResolvedValue(
          response(
            {
              code: wireCode,
              detail: "revalidation on the owner's keys is unavailable; no gate run was queued",
            },
            503,
          ),
        ),
      );

      await expect(runForkGate(DRAFT_ID, REVISION_ID, 0.5)).rejects.toMatchObject({
        name: "ComparisonGateRunError",
        code: "owner_keys_revalidation_unavailable",
        remedy: "Revalidation on the owner's keys is unavailable. Retry when the provider is configured.",
      });
    },
  );

  it("names the deployment's lane refusal instead of asking for a retry", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        response(
          {
            code: "lane_refused",
            detail: "this deployment launches trials only on gcpbatch, not docker",
          },
          409,
        ),
      ),
    );

    await expect(runForkGate(DRAFT_ID, REVISION_ID, 0.5)).rejects.toMatchObject({
      name: "ComparisonGateRunError",
      code: "lane_refused",
      remedy: "This deployment cannot run gates. Run it where a Docker worker serves them.",
    });
  });

  it("suppresses the credential suggestion only for exhausted prepaid credit 402s", async () => {
    const creditDetail =
      "the organization this launch is billed to has no prepaid credit left; an owner must add credit in Settings → Usage before new work starts";
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(response({ code: "spend_refused", detail: creditDetail }, 402)),
    );
    await expect(runForkGate(DRAFT_ID, REVISION_ID, 0.5)).rejects.toMatchObject({
      name: "ComparisonGateRunError",
      code: "spend_refused",
      message: creditDetail,
      remedy: "",
    });

    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(response({ code: "spend_refused", detail: "Spend ceiling exceeded." }, 402)),
    );
    await expect(runForkGate(DRAFT_ID, REVISION_ID, 0.5)).rejects.toMatchObject({
      name: "ComparisonGateRunError",
      code: "spend_refused",
      remedy: "Use your own provider credential, or a smaller run under your spend ceiling, then retry.",
    });
  });
});


it("compares preserved rubric source paths and contents independently of criteria", async () => {
  mockComparisonFetch({
    parent: parentWorkspace(null, { criteria: { aggregation: "reported", criteria: [], rubric_documents: [
      { path: "tests/rubric.md", content: "Original policy" },
      { path: "tests/removed.json", content: "{}" },
    ] } }),
    draft: draftWorkspace({ criteria: { aggregation: "reported", criteria: [], rubric_documents: [
      { path: "tests/added.json", content: "{}" },
      { path: "tests/rubric.md", content: "Changed policy" },
    ] } }),
  });
  const comparison = await loadForkComparison(DRAFT_ID);
  expect(comparison.diff.criteria.status).toBe("changed");
  expect(comparison.diff.criteria.documents?.map(({ path }) => path)).toEqual([
    "tests/added.json", "tests/removed.json", "tests/rubric.md",
  ]);
  expect(comparison.diff.criteria.documents?.[2].diff.lines).toEqual([
    { kind: "removed", value: "Original policy" }, { kind: "added", value: "Changed policy" },
  ]);
});


it("ignores rubric document ordering when paths and contents match", async () => {
  const documents = [{ path: "tests/rubric.md", content: "Policy" }, { path: "tests/rubrics.json", content: "{}" }];
  mockComparisonFetch({
    parent: parentWorkspace(null, { criteria: { aggregation: "reported", criteria: [], rubric_documents: documents } }),
    draft: draftWorkspace({ criteria: { aggregation: "reported", criteria: [], rubric_documents: [...documents].reverse() } }),
  });
  expect((await loadForkComparison(DRAFT_ID)).diff.criteria).toEqual({ status: "unchanged", changes: [] });
});


it.each(["added", "removed"] as const)("labels %s rubric documents without inventing blank lines", async (status) => {
  const documents = [{ path: "tests/empty.md", content: "" }, { path: "tests/rubric.md", content: "Policy" }];
  mockComparisonFetch({
    parent: parentWorkspace(null, { criteria: { aggregation: "reported", criteria: [], rubric_documents: status === "removed" ? documents : [] } }),
    draft: draftWorkspace({ criteria: { aggregation: "reported", criteria: [], rubric_documents: status === "added" ? documents : [] } }),
  });
  const changes = (await loadForkComparison(DRAFT_ID)).diff.criteria.documents;
  expect(changes).toEqual([
    { path: "tests/empty.md", status, diff: { status: "changed", lines: [] } },
    { path: "tests/rubric.md", status, diff: { status: "changed", lines: [{ kind: status, value: "Policy" }] } },
  ]);
});

it.each(["added", "removed", "changed", "unchanged"])(
  "compares every judge path when a repeated id is %s",
  async (status) => {
    const judge = (folder: string, statement: string) => ({
      ...criterion("shared", statement, 1), kind: "judge", function: "rk.llm_judge",
      path: `steps/review/tests/rubric/${folder}/judge.toml`, dimension: `review/${folder}`,
      editable: false,
    });
    const a = judge("a", "Alpha");
    const b = judge("b", "Beta");
    const before = status === "added" ? [b] : [a, b];
    const after = status === "removed" ? [b] : [status === "changed" ? judge("a", "Updated") : a, b];
    mockComparisonFetch({
      draft: draftWorkspace({ criteria: { aggregation: "reported", criteria: after } }),
      parent: parentWorkspace(null, { criteria: { aggregation: "reported", criteria: before } }),
    });
    const { diff } = await loadForkComparison(DRAFT_ID);
    if (status === "unchanged") {
      expect(diff.criteria.status).toBe("unchanged");
      expect(diff.criteria.changes).toEqual([]);
    } else {
      expect(diff.criteria.changes).toEqual([{
        id: "steps/review/tests/rubric/a/judge.toml · shared", status,
        fields: status === "changed" ? [{ field: "statement", parent: "Alpha", fork: "Updated" }] : [],
      }]);
    }
  },
);
