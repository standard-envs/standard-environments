import { afterEach, describe, expect, it, vi } from "vitest";

import codeReviewTask from "./__fixtures__/code-review-team-task-toml.json";

import type {
  AuthoringWorkspace,
  DraftAuthoringWorkspace,
} from "./authoring-client";
import * as authoringApi from "./authoring-client";
import { apiUrl } from "./test-support";
import {
  AuthoringRequestError,
  compileDraftAuthoring,
  loadAuthoringTaskSchema,
  loadDraftTextFile,
  loadDraftAuthoringWorkspace,
  loadAuthoringWorkspace,
  loadTaskPreviewWorkspace,
  previewDraftAuthoring,
  removeAuthoringCriterion,
  updateAuthoringCriterion,
  writeAuthoringInstruction,
  writeDraftInstruction,
} from "./authoring-client";

const TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const DRAFT_ID = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
const REVISION_ID = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
const NEXT_TASK_ID = "5b0c2a7e-6f1d-4c3b-9a8e-2d4f6b8a0c1e";
const TASK_DIGEST = `sha256:${"a".repeat(64)}`;

function response(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "content-type": "application/json" },
  });
}

function emptyGateResponse(revisionId: string): Response {
  return response({
    draft_id: DRAFT_ID,
    revision_id: revisionId,
    sequence: 2,
    manifest_digest: `sha256:${"e".repeat(64)}`,
    harbor_digest: `sha256:${"f".repeat(64)}`,
    validity_gate: null,
  });
}

function draftWorkspaceWire(overrides: Record<string, unknown> = {}) {
  return {
    draft: {
      draft_id: DRAFT_ID,
      base_task_id: TASK_ID,
      forked_from_digest: `sha256:${"a".repeat(64)}`,
      org: "acme",
      name: "private-fork",
      current: {
        revision_id: REVISION_ID,
        sequence: 2,
        manifest_digest: `sha256:${"b".repeat(64)}`,
        harbor_digest: `sha256:${"c".repeat(64)}`,
      },
      contributor_id: "dev-contributor",
      updated_at: "2026-08-22T12:00:00Z",
      state: "draft",
      submission_id: null,
      author_run_status: "not_run",
      secret_token: "nested-secret",
    },
    parent_task_id: TASK_ID,
    revision_id: REVISION_ID,
    sequence: 2,
    manifest_digest: `sha256:${"b".repeat(64)}`,
    harbor_digest: `sha256:${"c".repeat(64)}`,
    forked_from_digest: `sha256:${"a".repeat(64)}`,
    instruction: "Exact draft instruction",
    task_toml: '[task]\nname = "acme/private-fork"\n',
    app_slugs: ["clock"],
    criteria: { aggregation: "weighted_mean", criteria: [] },
    estimated_usd: 1.25,
    active_job_id: null,
    active_job_status: null,
    active_live_trial_ids: [],
    validity_gate: null,
    secret_token: "root-secret",
    task: { title: "must not become a Task" },
    ...overrides,
  };
}

function loadedWorkspace(): AuthoringWorkspace {
  return {
    draftId: DRAFT_ID,
    revisionId: REVISION_ID,
    task: {
      id: TASK_ID,
      org: "acme",
      name: "ledger",
      version: "3",
      digest: `sha256:${"a".repeat(64)}`,
      title: "Ledger reconciliation",
      instruction: "Old instruction",
      domain: "finance",
      state: "draft",
      harborVersion: "1.4",
      contributorId: "dev-contributor",
      updatedAt: "2026-08-21T12:00:00Z",
      apps: [],
      gate: [],
      provenance: "contributed",
    },
    criteria: {
      aggregation: "weighted_mean",
      criteria: [
        {
          id: "judge-ledger",
          statement: "Old statement",
          kind: "judge",
          weight: 1,
          path: "tests/ledger/rubric.toml",
          dimension: "ledger",
          fn: "judge",
          config: {},
        },
      ],
    },
  };
}

afterEach(() => vi.unstubAllGlobals());

it("loads a task with a read-only penalty whose taxonomy is awaiting backfill", async () => {
  /** Signed verifier penalties survive the real task workspace wire parser. */
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      response({
        task: {
          task_id: TASK_ID,
          org: "gdpval",
          name: "nurse-practitioners",
          version: 1,
          digest: `sha256:${"a".repeat(64)}`,
          state: "draft",
          provenance: "benchmark_reference",
          visibility: "benchmark",
          contributor_id: "dev-admin",
          title: "Nurse Practitioners",
          domain: null,
          category: "clinical-notes",
          tags: ["soap", "triage"],
          task_format_version: "1.4",
          profile_version: null,
          app_slugs: [],
          created_at: "2026-08-28T23:34:32Z",
          validity_gate: null,
          author_run_status: "not_applicable",
        },
        validity_gate: null,
        instruction: "Write a SOAP note.",
        task_toml: '[task]\nname = "gdpval/nurse-practitioners"\n',
        config: { task: { name: "gdpval/nurse-practitioners" } },
        verifier_modes: { task: "shared", steps: [] },
        criteria: { aggregation: "reported", criteria: [{ id: "hazard", statement: "Unsafe claim", kind: "judge", path: "tests/rubric/hazard/judge.toml", dimension: "hazard", function: "judge", config: {}, weight: -2, rubric: null, shared: false, editable: false }] },
        can_edit: false,
      }),
    ),
  );

  const workspace = await loadTaskPreviewWorkspace(TASK_ID);

  expect(workspace.criteria.criteria[0]).toMatchObject({ weight: -2, editable: false });
  expect(workspace.task.domain).toBeNull();
  expect(workspace.task).toMatchObject({ category: "clinical-notes", tags: ["soap", "triage"] });
  expect(workspace.task.authorRunStatus).toBe("not_applicable");
  expect(workspace.task.canEdit).toBe(false);
  // No gate row: the gate section waits for a first check instead of inventing one.
  expect(workspace.task.gateEvidence).toBeNull();
});

it("carries the gate's rung rewards and canary for the task page's gate section", async () => {
  const gate = {
    task_id: TASK_ID,
    digest: `sha256:${"a".repeat(64)}`,
    nop_reward: 0,
    oracle_reward: 0.5,
    nop_exceptions: 0,
    oracle_exceptions: 0,
    gate_error: null,
    canary_present: true,
    schema_valid: true,
    quality_check_passed: false,
    schema_diagnostics: [],
    checked_at: "2026-08-21T12:01:00Z",
    passed: false,
    outcome: "oracle_below_one",
  };
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      response({
        task: {
          task_id: TASK_ID,
          org: "acme",
          name: "ledger",
          version: 1,
          digest: `sha256:${"a".repeat(64)}`,
          state: "accepted",
          provenance: "contributed",
          visibility: "private",
          contributor_id: "dev-contributor",
          title: "Ledger reconciliation",
          domain: null,
          task_format_version: "1.4",
          profile_version: null,
          app_slugs: [],
          created_at: "2026-08-21T12:00:00Z",
          validity_gate: gate,
          author_run_status: "not_applicable",
        },
        validity_gate: gate,
        instruction: "Reconcile the ledger.",
        task_toml: '[task]\nname = "acme/ledger"\n',
        config: { task: { name: "acme/ledger" } },
        verifier_modes: { task: "shared", steps: [] },
        criteria: { aggregation: "weighted_mean", criteria: [] },
        can_edit: false,
      }),
    ),
  );

  const { task } = await loadTaskPreviewWorkspace(TASK_ID);

  expect(task.gateEvidence).toEqual({ nopReward: 0, oracleReward: 0.5, canaryPresent: true });
  expect(task.isFork).toBe(false);
  expect(task.forkOrigin).toBeNull();
});

it.each([
  { version: 1, latest_version: 4, can_update: true },
  null,
])("identifies a fork even when its origin data is %j", async (origin) => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      response({
        task: {
          task_id: TASK_ID, org: "dev-contributor", name: "ledger-fork", version: 2,
          digest: `sha256:${"a".repeat(64)}`, state: "draft", provenance: "contributed",
          visibility: "private", contributor_id: "dev-contributor", title: "Ledger",
          domain: null, task_format_version: "1.4", profile_version: null, app_slugs: [],
          created_at: "2026-11-14T12:00:00Z", validity_gate: null,
          author_run_status: "not_applicable",
          forked_from_digest: `sha256:${"b".repeat(64)}`,
          fork_origin: origin,
        },
        validity_gate: null,
        instruction: "Reconcile the ledger.",
        task_toml: '[task]\nname = "dev-contributor/ledger-fork"\n',
        config: null,
        verifier_modes: null,
        criteria: { aggregation: "weighted_mean", criteria: [] },
        can_edit: true,
      }),
    ),
  );

  const { task } = await loadTaskPreviewWorkspace(TASK_ID);

  expect(task.isFork).toBe(true);
  expect(task.forkOrigin).toEqual(origin ? { version: 1, latestVersion: 4, canUpdate: true } : null);
});

it("maps every gate rung and the retained quality report the task page shows", async () => {
  const gate = {
    nop_reward: 0,
    oracle_reward: 1,
    nop_exceptions: 0,
    oracle_exceptions: 0,
    gate_error: null,
    canary_present: true,
    schema_valid: true,
    quality_check_passed: true,
    checked_at: "2026-08-22T12:00:00Z",
    passed: true,
    outcome: "passing",
    rungs: [
      { rung: "nop", status: "pass", job_id: "11111111-1111-4111-8111-111111111111", trial_id: null },
      { rung: "oracle", status: "pass", job_id: "22222222-2222-4222-8222-222222222222", trial_id: null },
      {
        rung: "check",
        status: "pass",
        job_id: "33333333-3333-4333-8333-333333333333",
        trial_id: "44444444-4444-4444-8444-444444444444",
      },
    ],
    quality_report: {
      trial_id: "44444444-4444-4444-8444-444444444444",
      agent: "claude-code",
      model: "claude-sonnet-4-6",
      criteria: [{ id: "taskgen_quality", outcome: "pass", explanation: "The task is self-contained." }],
    },
  };
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      response({
        task: {
          task_id: TASK_ID,
          org: "acme",
          name: "ledger",
          version: 1,
          digest: `sha256:${"a".repeat(64)}`,
          state: "accepted",
          provenance: "contributed",
          visibility: "private",
          contributor_id: "dev-contributor",
          title: "Ledger reconciliation",
          domain: null,
          task_format_version: "1.4",
          profile_version: null,
          app_slugs: [],
          created_at: "2026-08-21T12:00:00Z",
          validity_gate: null,
          author_run_status: "not_applicable",
        },
        validity_gate: gate,
        instruction: "Reconcile the ledger.",
        task_toml: "[environment]\ncpus = 2\n",
        config: { environment: { cpus: 2 } },
        verifier_modes: { task: "shared", steps: [] },
        criteria: { aggregation: "weighted_mean", criteria: [] },
        can_edit: false,
        can_run: false,
      }),
    ),
  );

  const { task } = await loadTaskPreviewWorkspace(TASK_ID);

  expect(task).toMatchObject({
    canRun: false,
    gateOutcome: "passing",
    gatePassed: true,
    gateEvidence: { nopReward: 0, oracleReward: 1, canaryPresent: true },
    gate: [
      { id: "schema", status: "pass" },
      { id: "canary", kind: "info" },
      { id: "nop", status: "pass", offerable: false },
      { id: "oracle", status: "pass", offerable: false },
      {
        id: "check",
        status: "pass",
        trialId: "44444444-4444-4444-8444-444444444444",
        report: {
          criteria: [{ id: "taskgen_quality", outcome: "pass", explanation: "The task is self-contained." }],
        },
      },
    ],
  });
});

it("carries the task's continuation default to the launch toggle", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      response({
        task: {
          task_id: TASK_ID,
          org: "proximal-evals",
          name: "flash-fs",
          version: 1,
          digest: `sha256:${"a".repeat(64)}`,
          state: "accepted",
          provenance: "contributed",
          visibility: "private",
          contributor_id: "dev-admin",
          title: "Crash-proof flash filesystem",
          domain: null,
          task_format_version: "1.3",
          profile_version: null,
          app_slugs: [],
          created_at: "2026-10-02T12:00:00Z",
          validity_gate: null,
          author_run_status: "not_applicable",
        },
        validity_gate: null,
        instruction: "Build it.",
        task_toml: codeReviewTask.task_toml,
        config: codeReviewTask.config,
        verifier_modes: codeReviewTask.verifier_modes,
        criteria: { aggregation: "weighted_mean", criteria: [] },
        can_edit: true,
        can_save_private: true,
        can_run: false,
      }),
    ),
  );

  const workspace = await loadTaskPreviewWorkspace(TASK_ID);

  expect(workspace.task.canSavePrivate).toBe(true);
  expect(workspace.task.canRun).toBe(false);
});

it("carries the server's gate-spend permission separately from task execution", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      response({
        task: {
          task_id: TASK_ID,
          org: "acme",
          name: "ledger",
          version: 1,
          digest: `sha256:${"a".repeat(64)}`,
          state: "accepted",
          provenance: "contributed",
          visibility: "private",
          contributor_id: "author",
          title: "Ledger reconciliation",
          domain: null,
          task_format_version: "1.4",
          profile_version: null,
          app_slugs: [],
          created_at: "2026-08-21T12:00:00Z",
          validity_gate: null,
          author_run_status: "not_applicable",
        },
        validity_gate: null,
        instruction: "Reconcile the ledger.",
        task_toml: "[environment]\ncpus = 2\n",
        config: { environment: { cpus: 2 } },
        verifier_modes: { task: "shared", steps: [] },
        criteria: { aggregation: "weighted_mean", criteria: [] },
        can_edit: false,
        can_run: true,
        can_run_gate: false,
      }),
    ),
  );

  const { task } = await loadTaskPreviewWorkspace(TASK_ID);

  expect(task.canRun).toBe(true);
  expect(task.canRunGate).toBe(false);
});

it("carries the raw task.toml and its parsed config for the task.toml panel", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      response({
        task: {
          task_id: TASK_ID,
          org: "code-review-team",
          name: "ge-d07-llm-judge",
          version: 8,
          digest: TASK_DIGEST,
          state: "draft",
          provenance: "contributed",
          visibility: "private",
          contributor_id: "dev-contributor",
          title: "ge-d07",
          domain: null,
          task_format_version: "1.4",
          profile_version: null,
          app_slugs: [],
          created_at: "2026-10-17T12:00:00Z",
          validity_gate: null,
          author_run_status: "completed",
        },
        validity_gate: null,
        instruction: "Review the change.",
        task_toml: codeReviewTask.task_toml,
        config: codeReviewTask.config,
        verifier_modes: codeReviewTask.verifier_modes,
        live_log: "agent/team.log",
        criteria: { aggregation: "weighted_mean", criteria: [] },
        can_edit: true,
        can_save_private: true,
      }),
    ),
  );

  const { task } = await loadTaskPreviewWorkspace(TASK_ID);

  expect(task.liveLog).toBe("agent/team.log");
  expect(task.taskToml).toBe(codeReviewTask.task_toml);
  expect(task.config).toEqual(codeReviewTask.config);
  expect(task.verifierModes).toEqual(codeReviewTask.verifier_modes);
});

it("loads a workspace whose task.toml no longer parses, or an API that predates the parsed views", async () => {
  for (const extra of [{ config: null, verifier_modes: null }, {}]) {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        response({
          task: {
            task_id: TASK_ID, org: "acme", name: "stale", version: 1, digest: TASK_DIGEST,
            state: "draft", provenance: "contributed", visibility: "private",
            contributor_id: "dev-contributor", title: "Stale", domain: null,
            task_format_version: "1.4", profile_version: null, app_slugs: [],
            created_at: "2026-10-17T12:00:00Z", validity_gate: null, author_run_status: "not_run",
          },
          validity_gate: null,
          instruction: "Do it.",
          task_toml: "[task\nname = 1",
          ...extra,
          criteria: { aggregation: "weighted_mean", criteria: [] },
          can_edit: true,
        }),
      ),
    );

    const { task } = await loadTaskPreviewWorkspace(TASK_ID);

    expect(task.taskToml).toBe("[task\nname = 1");
    expect(task.config).toBeNull();
    expect(task.verifierModes).toBeNull();
    expect(task.liveLog).toBeNull();
  }
});

describe("saveTaskConfigEdits", () => {
  const schemaDigest = `sha256:${"9".repeat(64)}`;
  const nextRevision = "f9469e6b-8100-475a-b64f-132576118cc3";
  const operations = [
    { op: "set" as const, path: ["steps", 0, "verifier"], value: { environment_mode: "shared" } },
  ];
  /** A draft revision row as the API sends it. */
  const ARCHIVE = `sha256:${"b".repeat(64)}`;
  const TASK = { id: TASK_ID, digest: TASK_DIGEST, archiveDigest: ARCHIVE };
  const revision = (revisionId: string, harborDigest: string, manifestDigest = ARCHIVE) => ({
    revision_id: revisionId,
    sequence: revisionId === REVISION_ID ? 1 : 2,
    manifest_digest: manifestDigest,
    harbor_digest: harborDigest,
  });
  /** The draft detail `POST /tasks/{id}/drafts` returns. */
  const draft = (revisionId: string, harborDigest: string) => ({
    draft_id: DRAFT_ID,
    base_task_id: TASK_ID,
    org: "acme",
    name: "private-fork",
    current: revision(revisionId, harborDigest),
  });

  /** A fake API for the save path that records each call in order. */
  function routes(draftDigest: string, manifestDigest = ARCHIVE, onCompile?: () => void) {
    const calls: string[] = [];
    let revisionId = REVISION_ID;
    const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      // Like the browser's fetch, an aborted signal rejects the request.
      if (init?.signal?.aborted) throw new DOMException("aborted", "AbortError");
      calls.push(`${method} ${url.replace(apiUrl(""), "")}`);
      if (url.endsWith(`/tasks/${TASK_ID}/drafts`)) return response(draft(revisionId, draftDigest));
      if (url.endsWith(`/drafts/${DRAFT_ID}/workspace`)) {
        const current = revisionId === REVISION_ID
          ? revision(revisionId, draftDigest, manifestDigest)
          : revision(revisionId, `sha256:${"d".repeat(64)}`, `sha256:${"f".repeat(64)}`);
        const base = draftWorkspaceWire();
        return response(draftWorkspaceWire({
          draft: { ...base.draft, current },
          revision_id: current.revision_id,
          sequence: current.sequence,
          manifest_digest: current.manifest_digest,
          harbor_digest: current.harbor_digest,
          config: codeReviewTask.config,
          task_toml: codeReviewTask.task_toml,
          tree: { entries: [], total: 0, limit: 0, offset: 0 },
          diagnostics: [],
          schema_digest: schemaDigest,
        }));
      }
      if (url.endsWith(`/drafts/${DRAFT_ID}/compile`)) {
        onCompile?.();
        revisionId = nextRevision;
        return response({
          draft: draft(nextRevision, `sha256:${"d".repeat(64)}`),
          task_toml: codeReviewTask.task_toml,
          config: codeReviewTask.config,
          diagnostics: [],
          changed: true,
        });
      }
      if (url.endsWith(`/drafts/${DRAFT_ID}/versions`)) {
        return response({
          task_id: NEXT_TASK_ID,
          org: "acme",
          name: "private-fork",
          version: 9,
          digest: `sha256:${"d".repeat(64)}`,
          state: "draft",
          provenance: "contributed",
          visibility: "private",
          contributor_id: "dev-contributor",
          title: "Private fork",
          domain: null,
          task_format_version: "1.4",
          profile_version: null,
          app_slugs: [],
          created_at: "2026-10-17T12:00:00Z",
          validity_gate: null,
          author_run_status: "not_run",
        });
      }
      return new Response("unexpected", { status: 500 });
    });
    vi.stubGlobal("fetch", fetch);
    return { fetch, calls };
  }

  it("opens the draft, compiles the staged operations and saves the next version", async () => {
    const { fetch, calls } = routes(TASK_DIGEST);

    const nextTaskId = await authoringApi.saveTaskConfigEdits(
      TASK,
      schemaDigest,
      operations,
    );

    expect(nextTaskId).toBe(NEXT_TASK_ID);
    expect(calls).toEqual([
      `POST /tasks/${TASK_ID}/drafts`,
      `GET /drafts/${DRAFT_ID}/workspace`,
      `POST /drafts/${DRAFT_ID}/compile`,
      `GET /drafts/${DRAFT_ID}/workspace`,
      `POST /drafts/${DRAFT_ID}/versions`,
    ]);
    const compile = fetch.mock.calls.find(([input]) => String(input).endsWith("/compile"));
    expect(JSON.parse(String(compile?.[1]?.body))).toEqual({
      expected_revision_id: REVISION_ID,
      schema_digest: schemaDigest,
      config_operations: operations,
      file_mutations: [],
    });
    const save = fetch.mock.calls.find(([input]) => String(input).endsWith("/versions"));
    expect(JSON.parse(String(save?.[1]?.body))).toEqual({ expected_revision_id: nextRevision });
  });

  it("refuses a draft whose only edits are files outside Harbor's digest", async () => {
    const { calls } = routes(TASK_DIGEST, `sha256:${"c".repeat(64)}`);

    await expect(authoringApi.saveTaskConfigEdits(TASK, schemaDigest, operations)).rejects.toBeInstanceOf(
      authoringApi.DraftHasChangesError,
    );
    expect(calls).not.toContain(`POST /drafts/${DRAFT_ID}/compile`);
  });

  it("finishes the save once compiling has started, even if the caller aborts", async () => {
    const controller = new AbortController();
    const { calls } = routes(TASK_DIGEST, ARCHIVE, () => controller.abort());

    await expect(authoringApi.saveTaskConfigEdits(TASK, schemaDigest, operations, controller.signal)).resolves.toBe(
      NEXT_TASK_ID,
    );
    expect(calls.at(-1)).toBe(`POST /drafts/${DRAFT_ID}/versions`);
  });

  it("refuses without compiling when the draft already differs from the task", async () => {
    const { calls } = routes(`sha256:${"e".repeat(64)}`, `sha256:${"e".repeat(64)}`);

    const saving = authoringApi.saveTaskConfigEdits(
      TASK,
      schemaDigest,
      operations,
    );

    await expect(saving).rejects.toBeInstanceOf(authoringApi.DraftHasChangesError);
    await expect(saving).rejects.toMatchObject({ draftId: DRAFT_ID });
    expect(calls.some((call) => /compile|versions/.test(call))).toBe(false);
  });
});

// Code review, PR 577: TaskRead always carries visibility; a read without it is a
// broken contract to refuse, not a task to show with Edit hidden.
it("refuses a task read that carries no visibility", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      response({
        task: {
          task_id: TASK_ID,
          org: "dev-contributor",
          name: "widget-fork",
          version: 2,
          digest: `sha256:${"a".repeat(64)}`,
          state: "draft",
          provenance: "benchmark_reference",
          contributor_id: "dev-contributor",
          title: "Widget fork",
          domain: null,
          task_format_version: "1.4",
          profile_version: null,
          app_slugs: [],
          created_at: "2026-09-30T20:00:00Z",
          validity_gate: null,
          author_run_status: "not_applicable",
        },
        validity_gate: null,
        instruction: "Do it.",
        criteria: { aggregation: "weighted_mean", criteria: [] },
        can_edit: true,
      }),
    ),
  );

  await expect(loadTaskPreviewWorkspace(TASK_ID)).rejects.toThrow();
});

it("shares only the narrow authoring document contract", () => {
  const loader: (
    draftId: string,
    signal: AbortSignal,
  ) => Promise<DraftAuthoringWorkspace> = loadDraftAuthoringWorkspace;

  expect(loader).toBe(loadDraftAuthoringWorkspace);
});

it("projects only an exact draft subject without fake task metadata", async () => {
  const validity_gate = {
    nop_reward: 0, oracle_reward: null, nop_exceptions: 0, oracle_exceptions: null,
    gate_error: null, canary_present: true, schema_valid: true, quality_check_passed: false,
    checked_at: null, passed: false, outcome: "not_run",
    start: { containers: [], startup: null, collectors: [], missing_files: ["/app/report.md"] },
  };
  const fetch = vi.fn().mockResolvedValue(response(draftWorkspaceWire({ validity_gate })));
  vi.stubGlobal("fetch", fetch);
  const signal = new AbortController().signal;

  const workspace = await loadDraftAuthoringWorkspace(
    DRAFT_ID,
    signal,
  );

  expect(Object.keys(workspace).sort()).toEqual([
    "apps",
    "authorRunStatus",
    "baseTaskId",
    "config",
    "contributorId",
    "criteria",
    "diagnostics",
    "digest",
    "document",
    "draftId",
    "forkedFromDigest",
    "gate",
    "gatePassed",
    "gateStart",
    "kind",
    "manifestDigest",
    "name",
    "org",
    "parentTaskId",
    "revisionId",
    "schemaDigest",
    "sequence",
    "state",
    "taskToml",
    "tree",
    "updatedAt",
  ]);
  expect(JSON.stringify(workspace)).not.toMatch(/root-secret|nested-secret|title/);
  expect(workspace.document).toEqual({ instruction: "Exact draft instruction" });
  expect(workspace.baseTaskId).toBe(TASK_ID);
  expect(workspace.gateStart?.missingFiles).toEqual(["/app/report.md"]);
  expect(fetch).toHaveBeenCalledWith(
    apiUrl(`/drafts/${DRAFT_ID}/workspace`),
    {
      method: "GET",
      headers: {},
      signal,
    },
  );

  fetch.mockResolvedValue(response(draftWorkspaceWire({ instruction: 42 })));
  await expect(
    loadDraftAuthoringWorkspace(DRAFT_ID, signal),
  ).rejects.toThrow();
});

it("loads the pinned schema and sends the same typed batch to preview and compile", async () => {
  const nextRevision = "f9469e6b-8100-475a-b64f-132576118cc3";
  const schemaDigest = `sha256:${"9".repeat(64)}`;
  const fetch = vi
    .fn()
    .mockResolvedValueOnce(response({
      harbor_version: "0.21.0",
      schema_version: "1.4",
      schema_digest: schemaDigest,
      root: { type: "object", properties: { artifacts: { type: "array" } } },
    }))
    .mockResolvedValueOnce(response({
      task_toml: 'schema_version = "1.4"\nartifacts = ["/tmp/out"]\n',
      config: { schema_version: "1.4", artifacts: ["/tmp/out"] },
      diagnostics: [],
      valid: true,
      would_change: true,
    }))
    .mockResolvedValueOnce(response({
      draft: {
        draft_id: DRAFT_ID,
        base_task_id: null,
        org: "acme",
        name: "task",
        current: {
          revision_id: nextRevision,
          sequence: 2,
          manifest_digest: `sha256:${"a".repeat(64)}`,
          harbor_digest: `sha256:${"b".repeat(64)}`,
        },
      },
      task_toml: 'schema_version = "1.4"\nartifacts = ["/tmp/out"]\n',
      config: { schema_version: "1.4", artifacts: ["/tmp/out"] },
      diagnostics: [],
      changed: true,
    }))
    .mockResolvedValueOnce(response(draftWorkspaceWire({
      revision_id: nextRevision,
      sequence: 2,
      draft: {
        ...draftWorkspaceWire().draft,
        current: {
          revision_id: nextRevision,
          sequence: 2,
          manifest_digest: `sha256:${"b".repeat(64)}`,
          harbor_digest: `sha256:${"c".repeat(64)}`,
        },
      },
    })));
  vi.stubGlobal("fetch", fetch);
  const signal = new AbortController().signal;
  const schema = await loadAuthoringTaskSchema(signal);
  expect(schema).toMatchObject({ harborVersion: "0.21.0", schemaDigest });

  const base = {
    draftId: DRAFT_ID,
    revisionId: REVISION_ID,
  } as DraftAuthoringWorkspace;
  const operations = [{ op: "set" as const, path: ["artifacts"], value: ["/tmp/out"] }];
  const preview = await previewDraftAuthoring(base, schemaDigest, operations, [], signal);
  expect(preview.wouldChange).toBe(true);
  await compileDraftAuthoring(base, schemaDigest, operations, [], signal);
  expect(JSON.parse(String(fetch.mock.calls[1]?.[1]?.body))).toEqual({
    expected_revision_id: REVISION_ID,
    schema_digest: schemaDigest,
    config_operations: operations,
    file_mutations: [],
  });
  expect(JSON.parse(String(fetch.mock.calls[2]?.[1]?.body))).toEqual({
    expected_revision_id: REVISION_ID,
    schema_digest: schemaDigest,
    config_operations: operations,
    file_mutations: [],
  });
});

it("maps structured preview diagnostics and rejects an incoherent compile reload", async () => {
  const nextRevision = "f9469e6b-8100-475a-b64f-132576118cc3";
  const fetch = vi
    .fn()
    .mockResolvedValueOnce(response({
      task_toml: '[task]\nname = "acme/task"\n',
      config: { task: { name: "acme/task" } },
      diagnostics: [{
        severity: "warning",
        code: "provider_unverified",
        message: "Provider support is unverified",
        config_path: ["environment", "gpus", 0],
        file_path: null,
        source: "provider",
      }],
      valid: true,
      would_change: false,
    }))
    .mockResolvedValueOnce(response({
      draft: {
        draft_id: DRAFT_ID,
        base_task_id: null,
        org: "acme",
        name: "task",
        current: {
          revision_id: nextRevision,
          sequence: 2,
          manifest_digest: `sha256:${"a".repeat(64)}`,
          harbor_digest: `sha256:${"b".repeat(64)}`,
        },
      },
      task_toml: '[task]\nname = "acme/task"\n',
      config: { task: { name: "acme/task" } },
      diagnostics: [],
      changed: true,
    }))
    .mockResolvedValueOnce(response(draftWorkspaceWire()));
  vi.stubGlobal("fetch", fetch);
  const workspace = { draftId: DRAFT_ID, revisionId: REVISION_ID } as DraftAuthoringWorkspace;
  const signal = new AbortController().signal;

  const preview = await previewDraftAuthoring(workspace, `sha256:${"9".repeat(64)}`, [], [], signal);
  expect(preview.diagnostics).toEqual([{
    severity: "warning",
    code: "provider_unverified",
    message: "Provider support is unverified",
    configPath: ["environment", "gpus", 0],
    filePath: null,
    source: "provider",
  }]);
  await expect(
    compileDraftAuthoring(workspace, `sha256:${"9".repeat(64)}`, [], [], signal),
  ).rejects.toThrow("Compile did not return one coherent revision");
});

it("encodes nested file paths and rejects files from a different revision", async () => {
  const fetch = vi.fn().mockResolvedValue(response({
    revision_id: REVISION_ID,
    path: "environment/my file.txt",
    content: "hello",
  }));
  vi.stubGlobal("fetch", fetch);
  const workspace = { draftId: DRAFT_ID, revisionId: REVISION_ID } as DraftAuthoringWorkspace;
  const signal = new AbortController().signal;

  await expect(loadDraftTextFile(
    workspace,
    "environment/my file.txt",
    signal,
  )).resolves.toBe("hello");
  expect(fetch).toHaveBeenCalledWith(
    apiUrl(`/drafts/${DRAFT_ID}/files/environment/my%20file.txt`),
    expect.objectContaining({ signal }),
  );

  fetch.mockResolvedValue(response({
    revision_id: "f9469e6b-8100-475a-b64f-132576118cc3",
    path: "environment/my file.txt",
    content: "stale",
  }));
  await expect(loadDraftTextFile(
    workspace,
    "environment/my file.txt",
    signal,
  )).rejects.toThrow("not from the loaded revision");
});

it("reads a draft whose last authored run was cancelled", async () => {
  const draft = { ...draftWorkspaceWire().draft, author_run_status: "cancelled" };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(draftWorkspaceWire({ draft }))));

  const workspace = await loadDraftAuthoringWorkspace(DRAFT_ID, new AbortController().signal);

  expect(workspace.authorRunStatus).toBe("cancelled");
});

it("fails closed when nested and root draft lineage describe different revisions", async () => {
  const wire = draftWorkspaceWire({
    forked_from_digest: `sha256:${"d".repeat(64)}`,
  });
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(wire)));

  await expect(
    loadDraftAuthoringWorkspace(
      DRAFT_ID,
      new AbortController().signal,
    ),
  ).rejects.toThrow("not one coherent revision");
});

it("shows the current revision and reload or retry guidance after a stale draft write", async () => {
  const fetch = vi.fn().mockResolvedValue(response(draftWorkspaceWire()));
  vi.stubGlobal("fetch", fetch);
  const signal = new AbortController().signal;
  const workspace = await loadDraftAuthoringWorkspace(
    DRAFT_ID,
    signal,
  );
  fetch.mockResolvedValue(
    new Response(
      JSON.stringify({
        code: "revision_conflict",
        detail: "draft revision is stale",
        current_revision_id: "f9469e6b-8100-475a-b64f-132576118cc3",
      }),
      { status: 409 },
    ),
  );

  const error = await writeDraftInstruction(
    workspace,
    "Newer local instruction",
    signal,
  ).catch((caught: unknown) => caught);

  expect(error).toBeInstanceOf(AuthoringRequestError);
  expect(error).toMatchObject({
    status: 409,
    code: "revision_conflict",
    currentRevisionId: "f9469e6b-8100-475a-b64f-132576118cc3",
  });
});

describe("loadAuthoringWorkspace", () => {
  it("opens the current user's draft and maps one exact revision without inventing metadata", async () => {
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(
        response({
          task_id: TASK_ID,
          org: "acme",
          name: "ledger",
          version: 3,
          digest: `sha256:${"a".repeat(64)}`,
          archive_digest: `sha256:${"b".repeat(64)}`,
          state: "draft",
          provenance: "contributed",
          visibility: "private",
          contributor_id: "dev-contributor",
          forked_from_digest: null,
          title: "Ledger reconciliation",
          summary: null,
          domain: "finance",
          difficulty: null,
          tags: [],
          profile_version: "1.4",
          task_format_version: "1.4",
          has_structured_prompt: false,
          has_golden_trajectory: false,
          app_slugs: ["clock"],
          created_at: "2026-08-21T12:00:00Z",
          superseded_by_task_id: null,
          validity_gate: {
            task_id: TASK_ID,
            digest: `sha256:${"a".repeat(64)}`,
            nop_reward: 0,
            oracle_reward: 1,
            nop_exceptions: 0,
            oracle_exceptions: 0,
            gate_error: null,
            canary_present: true,
            schema_valid: true,
            quality_check_passed: true,
            schema_diagnostics: [],
            checked_at: "2026-08-21T12:01:00Z",
            passed: true,
            outcome: "passing",
          },
        }),
      )
      .mockResolvedValueOnce(
        response({
          draft_id: DRAFT_ID,
          base_task_id: TASK_ID,
          org: "acme",
          name: "ledger",
          current: {
            revision_id: REVISION_ID,
            sequence: 1,
            manifest_digest: `sha256:${"c".repeat(64)}`,
            harbor_digest: `sha256:${"d".repeat(64)}`,
          },
        }),
      )
      .mockResolvedValueOnce(
        response({
          revision_id: REVISION_ID,
          path: "instruction.md",
          content: "Reconcile the ledger.",
        }),
      )
      .mockResolvedValueOnce(
        response({
          revision_id: REVISION_ID,
          aggregation: "weighted_mean",
          criteria: [
            {
              id: "judge-ledger",
              statement: "The ledger is reconciled",
              kind: "judge",
              path: "tests/ledger/rubric.toml",
              dimension: "ledger",
              function: "judge",
              config: { files: ["/app/output.json"], bounds: { min: 0, max: 1 } },
              weight: 2,
              rubric: {
                type: "numeric",
                judge: "claude-code",
                prompt: "Score the reconciliation.",
                files: ["/app/output.json"],
                negated: false,
                optional: true,
              },
              shared: true,
            },
          ],
        }),
      )
      .mockResolvedValueOnce(
        response({
          draft_id: DRAFT_ID,
          revision_id: REVISION_ID,
          sequence: 1,
          manifest_digest: `sha256:${"c".repeat(64)}`,
          harbor_digest: `sha256:${"d".repeat(64)}`,
          validity_gate: {
            revision_id: REVISION_ID,
            digest: `sha256:${"d".repeat(64)}`,
            nop_reward: 0,
            oracle_reward: 1,
            nop_exceptions: 0,
            oracle_exceptions: 0,
            gate_error: null,
            canary_present: false,
            schema_valid: true,
            quality_check_passed: true,
            quality_check_job_id: null,
            quality_check_status: null,
            quality_failed_criteria: [],
            schema_diagnostics: [],
            checked_at: "2026-08-21T12:01:00Z",
            passed: false,
            outcome: "checks_failed",
          },
        }),
      );
    vi.stubGlobal("fetch", fetch);

    const workspace = await loadAuthoringWorkspace(TASK_ID);

    expect(workspace).toMatchObject({
      draftId: DRAFT_ID,
      revisionId: REVISION_ID,
      task: {
        id: TASK_ID,
        org: "acme",
        name: "ledger",
        version: "3",
        digest: `sha256:${"d".repeat(64)}`,
        instruction: "Reconcile the ledger.",
        apps: [{ id: "clock", name: "clock" }],
        /* Per-check facts (ticket 135): schema and canary are separate rows,
           and canary is provenance rather than a check — this gate has a
           valid schema and no canary, which is exactly what an import looks
           like, and it must not read as a schema failure. */
        gate: expect.arrayContaining([
          expect.objectContaining({ id: "schema", status: "pass", kind: "check" }),
          expect.objectContaining({
            id: "canary",
            status: "not_run",
            kind: "info",
          }),
          expect.objectContaining({ id: "nop", status: "pass" }),
          expect.objectContaining({ id: "oracle", status: "pass" }),
          expect.objectContaining({ id: "check", status: "pass" }),
        ]),
      },
      criteria: {
        aggregation: "weighted_mean",
        criteria: [
          expect.objectContaining({
            id: "judge-ledger",
            fn: "judge",
            shared: true,
            config: {
              files: ["/app/output.json"],
              bounds: { min: 0, max: 1 },
            },
            rubric: expect.objectContaining({
              type: "numeric",
              files: ["/app/output.json"],
              optional: true,
            }),
          }),
        ],
      },
    });
    expect(fetch.mock.calls.map(([url]) => url)).toEqual([
      apiUrl(`/tasks/${TASK_ID}`),
      apiUrl(`/tasks/${TASK_ID}/drafts`),
      apiUrl(`/drafts/${DRAFT_ID}/files/instruction.md`),
      apiUrl(`/drafts/${DRAFT_ID}/criteria`),
      apiUrl(`/drafts/${DRAFT_ID}/revisions/${REVISION_ID}/gate`),
    ]);
    expect(fetch.mock.calls[1]?.[1]).toMatchObject({ method: "POST" });
  });
});

describe("writeAuthoringInstruction", () => {
  it("fences the write with the loaded revision and advances one coherent workspace", async () => {
    const nextRevision = "6b914e4b-d3ca-439f-b208-1d37e5d3a5d2";
    const workspace = loadedWorkspace();
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(
        response({
          draft_id: DRAFT_ID,
          base_task_id: TASK_ID,
          org: "acme",
          name: "ledger",
          current: {
            revision_id: nextRevision,
            sequence: 2,
            manifest_digest: `sha256:${"e".repeat(64)}`,
            harbor_digest: `sha256:${"f".repeat(64)}`,
          },
        }),
      )
      .mockResolvedValueOnce(
        response({
          revision_id: nextRevision,
          aggregation: "weighted_mean",
          criteria: [],
        }),
      )
      .mockResolvedValueOnce(
        response({
          draft_id: DRAFT_ID,
          revision_id: nextRevision,
          sequence: 2,
          manifest_digest: `sha256:${"e".repeat(64)}`,
          harbor_digest: `sha256:${"f".repeat(64)}`,
          validity_gate: null,
        }),
      );
    vi.stubGlobal("fetch", fetch);

    const updated = await writeAuthoringInstruction(
      workspace,
      "New instruction",
    );

    expect(updated).toMatchObject({
      draftId: DRAFT_ID,
      revisionId: nextRevision,
      task: {
        digest: `sha256:${"f".repeat(64)}`,
        instruction: "New instruction",
      },
    });
    /* A revision with no gate row at all: every fact is `not_run`, which is
       not `fail` and not `pending` — nothing has been asked of this bundle
       yet, and the two run rungs are therefore offerable (ticket 135). */
    expect(updated.task.gate.every((check) => check.status === "not_run")).toBe(
      true,
    );
    expect(
      updated.task.gate.filter((check) => check.offerable).map((c) => c.id),
    ).toEqual(["nop", "oracle"]);
    expect(updated.task.gatePassed).toBe(false);
    expect(updated.task.gateOutcome).toBeNull();
    expect(fetch).toHaveBeenNthCalledWith(
      1,
      apiUrl(`/drafts/${DRAFT_ID}/files/instruction.md`),
      {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          expected_revision_id: REVISION_ID,
          content: "New instruction",
        }),
      },
    );
    expect(fetch.mock.calls[1]?.[0]).toBe(
      apiUrl(`/drafts/${DRAFT_ID}/criteria`),
    );
    expect(fetch.mock.calls[2]?.[0]).toBe(
      apiUrl(`/drafts/${DRAFT_ID}/revisions/${nextRevision}/gate`),
    );
  });
});

describe("updateAuthoringCriterion", () => {
  it("sends the current revision and returns the server's new criteria with matching instruction", async () => {
    const nextRevision = "6b914e4b-d3ca-439f-b208-1d37e5d3a5d2";
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(
        response({
          revision_id: nextRevision,
          aggregation: "weighted_mean",
          criteria: [
            {
              id: "judge-ledger",
              statement: "New statement",
              kind: "judge",
              path: "tests/ledger/rubric.toml",
              dimension: "ledger",
              function: "judge",
              config: {},
              weight: 3,
              rubric: null,
              shared: false,
            },
          ],
        }),
      )
      .mockResolvedValueOnce(
        response({
          revision_id: nextRevision,
          path: "instruction.md",
          content: "Old instruction",
        }),
      )
      .mockResolvedValueOnce(emptyGateResponse(nextRevision));
    vi.stubGlobal("fetch", fetch);

    const updated = await updateAuthoringCriterion(
      loadedWorkspace(),
      "judge-ledger",
      { statement: "New statement", weight: 3 },
    );

    expect(updated).toMatchObject({
      revisionId: nextRevision,
      task: {
        digest: `sha256:${"f".repeat(64)}`,
        instruction: "Old instruction",
      },
      criteria: {
        criteria: [
          expect.objectContaining({
            id: "judge-ledger",
            statement: "New statement",
            weight: 3,
          }),
        ],
      },
    });
    expect(fetch).toHaveBeenNthCalledWith(
      1,
      apiUrl(`/drafts/${DRAFT_ID}/criteria/judge-ledger`),
      {
        method: "PATCH",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          expected_revision_id: REVISION_ID,
          statement: "New statement",
          weight: 3,
        }),
      },
    );
  });
});

describe("removeAuthoringCriterion", () => {
  it("deletes against the loaded revision and returns the surviving projection", async () => {
    const nextRevision = "6b914e4b-d3ca-439f-b208-1d37e5d3a5d2";
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(
        response({
          revision_id: nextRevision,
          aggregation: "weighted_mean",
          criteria: [],
        }),
      )
      .mockResolvedValueOnce(
        response({
          revision_id: nextRevision,
          path: "instruction.md",
          content: "Old instruction",
        }),
      )
      .mockResolvedValueOnce(emptyGateResponse(nextRevision));
    vi.stubGlobal("fetch", fetch);

    const updated = await removeAuthoringCriterion(
      loadedWorkspace(),
      "judge/ledger",
    );

    expect(updated.revisionId).toBe(nextRevision);
    expect(updated.task.digest).toBe(`sha256:${"f".repeat(64)}`);
    expect(updated.criteria.criteria).toEqual([]);
    expect(fetch).toHaveBeenNthCalledWith(
      1,
      apiUrl(`/drafts/${DRAFT_ID}/criteria/judge%2Fledger?expected_revision_id=${REVISION_ID}`),
      { method: "DELETE", headers: {} },
    );
  });
});

describe("draft deletion", () => {
  const preview = {
    preview_token: "token-1",
    expires_at: "2026-10-13T02:00:00Z",
    revisions: 2,
    deletable: 1,
    later: 0,
    still_running: 0,
    held_back: 0,
    published_versions: ["v1"],
    published_task_ids: ["5f0c1e9a-2b7d-4c3e-9a1f-6d8b2e4c7a90"],
  };

  it("previews with a bodiless POST and parses the counts", async () => {
    const fetch = vi.fn().mockResolvedValue(response(preview));
    vi.stubGlobal("fetch", fetch);

    await expect(authoringApi.previewDraftDeletion(DRAFT_ID)).resolves.toEqual(preview);

    expect(fetch).toHaveBeenCalledWith(
      apiUrl(`/drafts/${DRAFT_ID}/delete/preview`),
      expect.objectContaining({ method: "POST" }),
    );
    expect(fetch.mock.calls[0][1].body).toBeUndefined();
  });

  it("confirms with the preview token and parses the outcome", async () => {
    const result = { deleted_job_ids: ["job-1"], failed_job_ids: [], remaining: 0, outcome: "deleted" };
    const fetch = vi.fn().mockResolvedValue(response(result));
    vi.stubGlobal("fetch", fetch);

    await expect(authoringApi.deleteDraft(DRAFT_ID, "token-1")).resolves.toEqual(result);

    expect(fetch).toHaveBeenCalledWith(
      apiUrl(`/drafts/${DRAFT_ID}/delete`),
      expect.objectContaining({ method: "POST", body: JSON.stringify({ preview_token: "token-1" }) }),
    );
  });

  it("refuses a result whose outcome it does not know", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        response({ deleted_job_ids: [], failed_job_ids: [], remaining: 0, outcome: "archived" }),
      ),
    );

    await expect(authoringApi.deleteDraft(DRAFT_ID, "token-1")).rejects.toThrow();
  });
});

describe("REVIEWED_VISIBILITIES", () => {
  it("is keyed by TaskVisibility, so an unknown visibility is a type error", () => {
    // @ts-expect-error "publik" is not a TaskVisibility.
    expect(authoringApi.REVIEWED_VISIBILITIES.has("publik")).toBe(false);
    expect(authoringApi.REVIEWED_VISIBILITIES.has("benchmark")).toBe(true);
  });
});


it("loads read-only penalty weights through the draft workspace parser", async () => {
  /** Draft and published workspaces retain the same signed verifier penalties. */
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(draftWorkspaceWire({
    criteria: { aggregation: "reported", criteria: [{ id: "hazard", statement: "Unsafe claim", kind: "judge", path: "tests/rubric/hazard/judge.toml", dimension: "hazard", function: "judge", config: {}, weight: -2, rubric: null, shared: false, editable: false }] },
  }))));
  const workspace = await loadDraftAuthoringWorkspace(DRAFT_ID, new AbortController().signal);
  expect(workspace.criteria.criteria[0]).toMatchObject({ weight: -2, editable: false });
});
