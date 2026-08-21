import { afterEach, describe, expect, it, vi } from "vitest";

import type { AuthoringWorkspace } from "./authoring-client";
import {
  loadAuthoringWorkspace,
  removeAuthoringCriterion,
  updateAuthoringCriterion,
  writeAuthoringInstruction,
} from "./authoring-client";

const TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const DRAFT_ID = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
const REVISION_ID = "36af7554-ad7d-4141-b9bb-d31b12933aa0";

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

    const workspace = await loadAuthoringWorkspace(TASK_ID, "dev-contributor");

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
        gate: expect.arrayContaining([
          expect.objectContaining({ id: "schema", status: "fail" }),
          expect.objectContaining({ id: "quality", status: "pass" }),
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
      `http://localhost:8000/tasks/${TASK_ID}`,
      `http://localhost:8000/tasks/${TASK_ID}/drafts`,
      `http://localhost:8000/drafts/${DRAFT_ID}/files/instruction.md`,
      `http://localhost:8000/drafts/${DRAFT_ID}/criteria`,
      `http://localhost:8000/drafts/${DRAFT_ID}/revisions/${REVISION_ID}/gate`,
    ]);
    expect(fetch.mock.calls[1]?.[1]).toMatchObject({
      method: "POST",
      headers: { "X-Dev-User": "dev-contributor" },
    });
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
      "dev-contributor",
    );

    expect(updated).toMatchObject({
      draftId: DRAFT_ID,
      revisionId: nextRevision,
      task: {
        digest: `sha256:${"f".repeat(64)}`,
        instruction: "New instruction",
      },
    });
    expect(updated.task.gate.every((check) => check.status === "pending")).toBe(
      true,
    );
    expect(fetch).toHaveBeenNthCalledWith(
      1,
      `http://localhost:8000/drafts/${DRAFT_ID}/files/instruction.md`,
      {
        method: "PUT",
        headers: {
          "X-Dev-User": "dev-contributor",
          "content-type": "application/json",
        },
        body: JSON.stringify({
          expected_revision_id: REVISION_ID,
          content: "New instruction",
        }),
      },
    );
    expect(fetch.mock.calls[1]?.[0]).toBe(
      `http://localhost:8000/drafts/${DRAFT_ID}/criteria`,
    );
    expect(fetch.mock.calls[2]?.[0]).toBe(
      `http://localhost:8000/drafts/${DRAFT_ID}/revisions/${nextRevision}/gate`,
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
      "dev-contributor",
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
      `http://localhost:8000/drafts/${DRAFT_ID}/criteria/judge-ledger`,
      {
        method: "PATCH",
        headers: {
          "X-Dev-User": "dev-contributor",
          "content-type": "application/json",
        },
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
      "dev-contributor",
    );

    expect(updated.revisionId).toBe(nextRevision);
    expect(updated.task.digest).toBe(`sha256:${"f".repeat(64)}`);
    expect(updated.criteria.criteria).toEqual([]);
    expect(fetch).toHaveBeenNthCalledWith(
      1,
      `http://localhost:8000/drafts/${DRAFT_ID}/criteria/judge%2Fledger?expected_revision_id=${REVISION_ID}`,
      {
        method: "DELETE",
        headers: { "X-Dev-User": "dev-contributor" },
      },
    );
  });
});
