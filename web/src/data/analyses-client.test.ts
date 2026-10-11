import { afterEach, expect, it, vi } from "vitest";

import { fetchAnalyses, launchAnalysis, targetQuery } from "./analyses-client";

afterEach(() => vi.unstubAllGlobals());

/** A round analysis as `GET /analyses?round_id=` writes it, with launch fields. */
function wire(overrides: Record<string, unknown>) {
  return {
    analysis_id: "9dda597c-061c-47e5-8280-c8e062e111c1",
    target_kind: "round",
    round_id: "0f6c8a32-2b41-4c55-9d7e-3a1f2e4b5c6d",
    round_revision: 1,
    current_revision: 1,
    stale: false,
    group_id: null,
    job_ids: [],
    file_count: 7,
    unpacked_bytes: 2048,
    status: "ready",
    job_id: null,
    agent: null,
    error: null,
    producer: "run-analysis@0.3.0",
    model: null,
    author: "Dev Contributor",
    created_at: "2026-10-10T20:00:00+00:00",
    ...overrides,
  };
}

it("lists a round whose newest analysis is an in-app launch still running", async () => {
  const queued = wire({
    analysis_id: "d893d2a4-d46d-4ef8-9141-81295a8f8bf8",
    file_count: null,
    unpacked_bytes: null,
    status: "queued",
    job_id: "5f0e2f6a-1c3d-4e5f-9a7b-6c5d4e3f2a10",
    agent: "claude-code",
  });
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(new Response(JSON.stringify([queued, wire({})]), { status: 200 })),
  );

  const analyses = await fetchAnalyses({ kind: "round", roundId: "0f6c8a32-2b41-4c55-9d7e-3a1f2e4b5c6d" });

  expect(analyses.map((analysis) => [analysis.status, analysis.fileCount])).toEqual([
    ["queued", null],
    ["ready", 7],
  ]);
});

it("names a jobs target once per job, and a launch posts the target with the choice", async () => {
  const fetch = vi.fn().mockResolvedValue(
    new Response(JSON.stringify(wire({ target_kind: "jobs", round_id: null, status: "queued" })), {
      status: 202,
    }),
  );
  vi.stubGlobal("fetch", fetch);

  expect(targetQuery({ kind: "jobs", jobIds: ["a", "b"] }).toString()).toBe("job_id=a&job_id=b");
  await launchAnalysis({ kind: "jobs", jobIds: ["a", "b"] }, { agent: "claude-code", model: "m" });

  const [url, init] = fetch.mock.calls[0];
  expect(url).toBe("/api/ge/analyses/launch");
  expect(JSON.parse(init.body)).toEqual({ job_ids: ["a", "b"], agent: "claude-code", model: "m" });
});

it("carries a refused launch's message and code", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ detail: { code: "no_credential", message: "No credential." } }), {
        status: 409,
      }),
    ),
  );

  const refused = launchAnalysis({ kind: "run_group", groupId: "g" }, { agent: "claude-code", model: "m" });

  await expect(refused).rejects.toMatchObject({ message: "No credential.", code: "no_credential" });
});

it("names each target kind on the list route, and posts a chosen credential (CI review, PR 819)", async () => {
  const roundId = "0f6c8a32-2b41-4c55-9d7e-3a1f2e4b5c6d";
  const groupId = "5b1e9d7a-3c42-4f8e-a6d1-2e9b7c4f0a13";
  expect(targetQuery({ kind: "round", roundId }).toString()).toBe(`round_id=${roundId}`);
  expect(targetQuery({ kind: "run_group", groupId }).toString()).toBe(`group_id=${groupId}`);

  const fetch = vi.fn(async () => new Response(JSON.stringify([]), { status: 200 }));
  vi.stubGlobal("fetch", fetch);
  await fetchAnalyses({ kind: "run_group", groupId });
  expect(String((fetch.mock.calls[0] as unknown[])[0])).toBe(`/api/ge/analyses?group_id=${groupId}`);

  fetch.mockResolvedValue(
    new Response(JSON.stringify(wire({ target_kind: "run_group", round_id: null, group_id: groupId, status: "queued" })), {
      status: 202,
    }),
  );
  await launchAnalysis({ kind: "run_group", groupId }, { agent: "codex", model: "m", credentialId: "cred-oai" });
  const [, init] = fetch.mock.calls[1] as unknown as [string, RequestInit];
  expect(JSON.parse(String(init.body))).toEqual({
    group_id: groupId,
    agent: "codex",
    model: "m",
    credential_id: "cred-oai",
  });
});
