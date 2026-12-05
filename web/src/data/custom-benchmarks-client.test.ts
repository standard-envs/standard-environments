import { afterEach, expect, it, vi } from "vitest";

import {
  createCustomBenchmark,
  CustomBenchmarkRequestError,
  deleteTask,
  ForkChunkError,
  fetchCustomBenchmarkMembers,
  fetchCustomBenchmarkTaskCounts,
  fetchCustomBenchmarks,
  fetchBehindForks,
  fetchBehindForksSummary,
  fetchForkUpdatePlan,
  fetchTaxonomyRegistry,
  findExactBenchmark,
  forkInChunks,
  prefillTaxonomy,
  previewTaskDeletion,
  setCustomBenchmarkOrder,
  updateFork,
  type CustomBenchmarkFields,
} from "./custom-benchmarks-client";
import { apiUrl } from "./test-support";

const BENCHMARK_ID = "5d0c1e2f-0000-4000-8000-00000000c0de";
const DIGEST = `sha256:${"a".repeat(64)}`;

afterEach(() => {
  vi.unstubAllGlobals();
});

/** A stable task id for fork `index`. */
function taskId(index: number): string {
  return `00000000-0000-4000-8000-${index.toString().padStart(12, "0")}`;
}

/** `TaskRead` as `POST /forks` and the member route return it. */
function taskWire(index: number, overrides: Record<string, unknown> = {}) {
  return {
    task_id: taskId(index),
    org: "dev-contributor",
    name: `task-${index}-fork`,
    version: 1,
    digest: DIGEST,
    archive_digest: DIGEST,
    state: "accepted",
    provenance: "benchmark_reference",
    visibility: "private",
    contributor_id: "dev-contributor",
    forked_from_digest: DIGEST,
    title: `Task ${index}`,
    summary: null,
    domain: null,
    category: null,
    domains: [
      { key: "software_computing", label: "Software", primary: true, confidence: 1 },
    ],
    capabilities: [],
    environments: [],
    difficulty: null,
    tags: [],
    profile_version: null,
    task_format_version: null,
    has_structured_prompt: false,
    has_golden_trajectory: false,
    app_slugs: [],
    created_at: "2026-09-30T12:00:00Z",
    superseded_by_task_id: null,
    author_run_status: null,
    ...overrides,
  };
}

/** A custom benchmark as the API returns it, holding `taskCount` tasks. */
function benchmarkWire(taskCount: number) {
  return {
    benchmark_id: BENCHMARK_ID,
    owner_id: "dev-contributor",
    name: "Tuning set",
    description: "",
    visibility: "private",
    domain_keys: ["software_computing"],
    capability_keys: ["coding_software_maintenance"],
    environment_keys: [],
    taxonomy_version: "v1",
    tags: [],
    task_count: taskCount,
    archived_at: null,
    created_at: "2026-09-30T12:00:00Z",
    updated_at: "2026-09-30T12:00:00Z",
  };
}

/** A JSON response with this status and body. */
function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

/** Answers each `POST /forks` with forks of the ids it was sent. */
function forkServer(options: { failOnCall?: number; withBenchmark?: boolean } = {}) {
  let calls = 0;
  let members = 0;
  return vi.fn(async (_url: string, init: RequestInit) => {
    calls += 1;
    if (calls === options.failOnCall) {
      return json(409, { detail: "the fork of acme/widget was refused" });
    }
    const body = JSON.parse(init.body as string) as { task_ids: string[] };
    members += body.task_ids.length;
    return json(201, {
      forks: body.task_ids.map((id) => taskWire(Number(id.slice(-12)))),
      benchmark: options.withBenchmark ? benchmarkWire(members) : null,
    });
  });
}

const NEW_FIELDS: CustomBenchmarkFields = {
  name: "Tuning set",
  description: "",
  domainKeys: ["software_computing"],
  capabilityKeys: ["coding_software_maintenance"],
  environmentKeys: [],
  tags: [],
};

/** The JSON bodies of every request this fetch mock received, in order. */
function sentBodies(fetchMock: ReturnType<typeof vi.fn>) {
  return fetchMock.mock.calls.map(
    ([, init]) => JSON.parse((init as RequestInit).body as string) as Record<string, unknown>,
  );
}

it("forks 60 tasks in 25, 25, 10, creating the benchmark only once", async () => {
  const fetchMock = forkServer({ withBenchmark: true });
  vi.stubGlobal("fetch", fetchMock);
  const ids = Array.from({ length: 60 }, (_, index) => taskId(index + 1));
  const seen: number[] = [];

  const result = await forkInChunks(ids, { kind: "new", fields: NEW_FIELDS }, (progress) =>
    seen.push(progress.forks.length),
  );

  expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
    apiUrl("/forks"),
    apiUrl("/forks"),
    apiUrl("/forks"),
  ]);
  const bodies = sentBodies(fetchMock);
  expect(bodies.map((body) => (body.task_ids as string[]).length)).toEqual([25, 25, 10]);
  expect(bodies.flatMap((body) => body.task_ids as string[])).toEqual(ids);
  expect(bodies[0]).toMatchObject({ new_benchmark: { name: "Tuning set" } });
  expect(bodies[0]).not.toHaveProperty("benchmark_id");
  for (const later of bodies.slice(1)) {
    expect(later).toMatchObject({ benchmark_id: BENCHMARK_ID });
    expect(later).not.toHaveProperty("new_benchmark");
  }
  expect(seen).toEqual([25, 50, 60]);
  expect(result.forks).toHaveLength(60);
  expect(result.benchmark?.taskCount).toBe(60);
});

it("stops at a failed chunk and resumes it against the same benchmark", async () => {
  const fetchMock = forkServer({ withBenchmark: true, failOnCall: 2 });
  vi.stubGlobal("fetch", fetchMock);
  const ids = Array.from({ length: 60 }, (_, index) => taskId(index + 1));

  const failure = await forkInChunks(ids, { kind: "new", fields: NEW_FIELDS }).catch(
    (error: unknown) => error,
  );

  expect(failure).toBeInstanceOf(ForkChunkError);
  const chunkError = failure as ForkChunkError;
  expect(fetchMock).toHaveBeenCalledTimes(2);
  expect(chunkError.message).toBe("the fork of acme/widget was refused");
  expect(chunkError.progress.forks).toHaveLength(25);
  expect(chunkError.remaining).toEqual(ids.slice(25));
  expect(chunkError.failedChunk).toEqual(ids.slice(25, 50));

  const resumed = await forkInChunks(
    chunkError.remaining,
    { kind: "new", fields: NEW_FIELDS },
    undefined,
    chunkError.progress,
  );
  const retried = sentBodies(fetchMock).slice(2);
  expect(retried.map((body) => (body.task_ids as string[]).length)).toEqual([25, 10]);
  for (const body of retried) {
    expect(body).toMatchObject({ benchmark_id: BENCHMARK_ID });
    expect(body).not.toHaveProperty("new_benchmark");
  }
  expect(resumed.forks).toHaveLength(60);
});

it("sends a fork-only request with no benchmark field", async () => {
  const fetchMock = forkServer();
  vi.stubGlobal("fetch", fetchMock);

  const result = await forkInChunks([taskId(7)], { kind: "none" });

  expect(sentBodies(fetchMock)).toEqual([{ task_ids: [taskId(7)] }]);
  expect(result.benchmark).toBeNull();
  expect(result.forks[0]).toMatchObject({
    id: taskId(7),
    primaryDomainKey: "software_computing",
    primaryCapabilityKey: null,
  });
});

it("prefills the most frequent primary, ties going to the earliest row", () => {
  expect(
    prefillTaxonomy([
      { primaryDomainKey: "finance", primaryCapabilityKey: "research" },
      { primaryDomainKey: "software", primaryCapabilityKey: null },
      { primaryDomainKey: "software", primaryCapabilityKey: "coding" },
      { primaryDomainKey: "finance", primaryCapabilityKey: null },
    ]),
  ).toEqual({ domainKeys: ["finance"], capabilityKeys: ["research"] });
  expect(
    prefillTaxonomy([
      { primaryDomainKey: null, primaryCapabilityKey: null },
      { primaryDomainKey: "software", primaryCapabilityKey: "coding" },
      { primaryDomainKey: "software", primaryCapabilityKey: "coding" },
    ]),
  ).toEqual({ domainKeys: ["software"], capabilityKeys: ["coding"] });
  expect(prefillTaxonomy([{ primaryDomainKey: null }])).toEqual({
    domainKeys: [],
    capabilityKeys: [],
  });
});

it("reads the registry and surfaces a validation error's message", async () => {
  vi.stubGlobal(
    "fetch",
    vi
      .fn()
      .mockResolvedValueOnce(
        json(200, {
          version: "v1",
          axes: [
            {
              axis: "domain",
              max_selections: 3,
              requires_primary: true,
              terms: [{ key: "finance", label: "Finance", definition: "Money." }],
            },
          ],
        }),
      )
      .mockResolvedValueOnce(
        json(422, { detail: [{ msg: "domain_keys allows at most 3" }] }),
      ),
  );

  await expect(fetchTaxonomyRegistry()).resolves.toEqual({
    version: "v1",
    axes: [
      {
        axis: "domain",
        maxSelections: 3,
        requiresPrimary: true,
        terms: [{ key: "finance", label: "Finance", definition: "Money." }],
      },
    ],
  });
  const failure = await setCustomBenchmarkOrder(BENCHMARK_ID, [], []).catch(
    (error: unknown) => error,
  );
  expect(failure).toBeInstanceOf(CustomBenchmarkRequestError);
  expect((failure as Error).message).toBe("domain_keys allows at most 3");
});

it("reads an error body with the app's shared parser, falling back by subject", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValueOnce(json(422, { detail: [{ msg: 42 }] })),
  );

  const failure = await setCustomBenchmarkOrder(BENCHMARK_ID, [], []).catch(
    (error: unknown) => error,
  );
  expect(failure).toBeInstanceOf(CustomBenchmarkRequestError);
  expect((failure as CustomBenchmarkRequestError).status).toBe(422);
  expect((failure as Error).message).toBe(
    "Custom benchmark request failed with HTTP 422",
  );
});

it("reads members in order with their run counts", async () => {
  const fetchMock = vi.fn().mockResolvedValue(
    json(200, {
      items: [
        { ordinal: 0, run_count: 2, graded_trial_count: 5, task: taskWire(1) },
        { ordinal: 1, run_count: 0, graded_trial_count: 0, task: taskWire(2) },
      ],
      total: 2,
      limit: 500,
      offset: 0,
    }),
  );
  vi.stubGlobal("fetch", fetchMock);

  const page = await fetchCustomBenchmarkMembers(BENCHMARK_ID);

  expect(String(fetchMock.mock.calls[0]?.[0])).toBe(
    apiUrl(`/custom-benchmarks/${BENCHMARK_ID}/tasks?limit=500&offset=0`),
  );
  expect(page.items.map((item) => [item.ordinal, item.runCount, item.task.id])).toEqual([
    [0, 2, taskId(1)],
    [1, 0, taskId(2)],
  ]);
  expect(page.items[0].gradedTrialCount).toBe(5);
});

it("reads whether the caller may run or fork each member", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
    json(200, {
      items: [
        { ordinal: 0, run_count: 0, graded_trial_count: 0, can_run: true, task: taskWire(1) },
        { ordinal: 1, run_count: 0, graded_trial_count: 0, can_run: false, task: taskWire(2) },
      ],
      total: 2,
      limit: 500,
      offset: 0,
    }),
  ));

  const page = await fetchCustomBenchmarkMembers(BENCHMARK_ID);

  expect(page.items.map((item) => item.canRun)).toEqual([true, false]);
});

it("marks a chunk whose outcome is unknown so it is never blindly retried", async () => {
  const fetchMock = forkServer({ withBenchmark: true });
  fetchMock.mockRejectedValueOnce(new TypeError("Failed to fetch"));
  vi.stubGlobal("fetch", fetchMock);

  const lost = await forkInChunks([taskId(1)], { kind: "new", fields: NEW_FIELDS }).catch(
    (error: unknown) => error as ForkChunkError,
  );
  expect((lost as ForkChunkError).refused).toBe(false);

  vi.stubGlobal("fetch", forkServer({ failOnCall: 1 }));
  const refused = await forkInChunks([taskId(1)], { kind: "none" }).catch(
    (error: unknown) => error as ForkChunkError,
  );
  expect((refused as ForkChunkError).refused).toBe(true);
});

it("treats a 5xx fork answer as unknown, since the chunk may have committed", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(json(502, { detail: "bad gateway" })));

  const failed = await forkInChunks([taskId(1)], { kind: "none" }).catch(
    (error: unknown) => error as ForkChunkError,
  );
  expect(failed).toBeInstanceOf(ForkChunkError);
  expect((failed as ForkChunkError).refused).toBe(false);
});

it("reads every page of my benchmarks", async () => {
  const fetchMock = vi
    .fn()
    .mockResolvedValueOnce(
      json(200, { items: [benchmarkWire(1)], total: 2, limit: 1, offset: 0 }),
    )
    .mockResolvedValueOnce(
      json(200, {
        items: [{ ...benchmarkWire(2), benchmark_id: "5d0c1e2f-0000-4000-8000-00000000c0df" }],
        total: 2,
        limit: 1,
        offset: 1,
      }),
    );
  vi.stubGlobal("fetch", fetchMock);

  const benchmarks = await fetchCustomBenchmarks();
  expect(benchmarks.map((benchmark) => benchmark.taskCount)).toEqual([1, 2]);
  expect(fetchMock).toHaveBeenCalledTimes(2);
  expect(String(fetchMock.mock.calls[1]?.[0])).toContain("offset=1");
});

it("asks the server for the live benchmark holding exactly the selection", async () => {
  const fetchMock = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () =>
    json(200, { benchmark: benchmarkWire(2) }),
  );
  vi.stubGlobal("fetch", fetchMock);
  const selection = [1, 2].map((index) => ({ taskId: taskId(index), digest: DIGEST }));

  const found = await findExactBenchmark(selection);

  expect(found?.taskCount).toBe(2);
  const [url, init] = fetchMock.mock.calls[0]!;
  expect(new URL(url, "http://x").pathname).toBe("/api/ge/custom-benchmarks/match");
  expect(init.method).toBe("POST");
  expect(JSON.parse(String(init.body))).toEqual({
    tasks: selection.map((task) => ({ task_id: task.taskId, digest: task.digest })),
  });
  fetchMock.mockResolvedValueOnce(json(200, { benchmark: null }));
  expect(await findExactBenchmark(selection)).toBeNull();
});

it("creates a benchmark with its exact owned versions in order, in one request", async () => {
  const fetchMock = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(
    async () => json(201, benchmarkWire(2)),
  );
  vi.stubGlobal("fetch", fetchMock);

  const created = await createCustomBenchmark(NEW_FIELDS, undefined, [
    { taskId: taskId(2), digest: DIGEST },
    { taskId: taskId(1), digest: DIGEST },
  ]);
  await createCustomBenchmark(NEW_FIELDS);

  expect(created.taskCount).toBe(2);
  expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
    apiUrl("/custom-benchmarks"),
    apiUrl("/custom-benchmarks"),
  ]);
  const [filled, empty] = sentBodies(fetchMock);
  expect(filled).toMatchObject({
    name: "Tuning set",
    tasks: [
      { task_id: taskId(2), digest: DIGEST },
      { task_id: taskId(1), digest: DIGEST },
    ],
  });
  // An empty benchmark sends no tasks key, as before.
  expect(empty).not.toHaveProperty("tasks");
});


it("previews a task deletion and maps its counts and token", async () => {
  const fetchMock = vi.fn().mockResolvedValue(
    json(200, {
      task_id: taskId(1),
      name: "code-review-team/ge-d02",
      version: 2,
      run_count: 3,
      trial_count: 4,
      benchmark_count: 1,
      run_group_count: 2,
      preview_token: null,
      expires_at: null,
    }),
  );
  vi.stubGlobal("fetch", fetchMock);

  const preview = await previewTaskDeletion(taskId(1));

  expect(String(fetchMock.mock.calls[0]?.[0])).toBe(apiUrl(`/tasks/${taskId(1)}/delete/preview`));
  expect(fetchMock.mock.calls[0]?.[1]).toMatchObject({ method: "POST" });
  expect(preview).toEqual({
    name: "code-review-team/ge-d02",
    version: 2,
    runCount: 3,
    trialCount: 4,
    benchmarkCount: 1,
    runGroupCount: 2,
    previewToken: null,
  });
});

it("confirms a task deletion with the preview's token, or none", async () => {
  const fetchMock = vi
    .fn()
    .mockImplementation(async () => json(200, { task_id: taskId(1), deleted_job_ids: [] }));
  vi.stubGlobal("fetch", fetchMock);

  await deleteTask(taskId(1), "token-1");
  await deleteTask(taskId(1), null);

  expect(String(fetchMock.mock.calls[0]?.[0])).toBe(apiUrl(`/tasks/${taskId(1)}/delete`));
  expect(sentBodies(fetchMock)).toEqual([{ preview_token: "token-1" }, { preview_token: null }]);
});

it("reads a fork's update plan and sends the update with the kept conflicts", async () => {
  const fork = taskId(7);
  const fetchMock = vi.fn(async (_url: string, init?: RequestInit) =>
    init?.method === "POST"
      ? json(201, { ...taskWire(8), version: 3, state: "draft" })
      : json(200, {
          from_version: 1,
          to_version: 2,
          files: [
            { path: "instruction.md", source: "conflict" },
            { path: "tests/test.sh", source: "origin" },
          ],
        }),
  );
  vi.stubGlobal("fetch", fetchMock);

  await expect(fetchForkUpdatePlan(fork)).resolves.toEqual({
    fromVersion: 1,
    toVersion: 2,
    files: [
      { path: "instruction.md", source: "conflict" },
      { path: "tests/test.sh", source: "origin" },
    ],
  });
  await expect(updateFork(fork, 2, ["instruction.md"])).resolves.toEqual({
    id: taskId(8),
    version: 3,
    state: "draft",
  });
  expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
    apiUrl(`/forks/${fork}/update`),
    apiUrl(`/forks/${fork}/update`),
  ]);
  expect(JSON.parse(fetchMock.mock.calls[1]?.[1]?.body as string)).toEqual({
    to_version: 2,
    keep_fork: ["instruction.md"],
  });
});

it("raises the server's refusal of an update", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => json(409, { detail: "save or discard your draft first" })),
  );
  await expect(updateFork(taskId(7), 2, [])).rejects.toThrow(
    "save or discard your draft first",
  );
});

it("refuses an update answer whose review state is not a task state", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => json(201, { ...taskWire(8), state: "published" })));
  await expect(updateFork(taskId(7), 2, [])).rejects.toThrow();
});

it("reads every page of members behind their origin in order", async () => {
  const fetchMock = vi
    .fn<(url: string) => Promise<Response>>()
    .mockResolvedValueOnce(
      json(200, {
        revision: "2026-11-15T12:00:00Z", items: [
          { task_id: taskId(7), org: "dev-contributor", name: "widget-fork", from_version: 1, to_version: 3 },
        ],
        next_cursor: 41,
      }),
    )
    .mockResolvedValueOnce(
      json(200, {
        revision: "2026-11-15T12:00:00Z", items: [
          { task_id: taskId(8), org: "dev-contributor", name: "other-fork", from_version: 2, to_version: 4 },
        ],
        next_cursor: null,
      }),
    );
  vi.stubGlobal("fetch", fetchMock);

  await expect(fetchBehindForks("bench-1")).resolves.toEqual([
    { taskId: taskId(7), org: "dev-contributor", name: "widget-fork", fromVersion: 1, toVersion: 3 },
    { taskId: taskId(8), org: "dev-contributor", name: "other-fork", fromVersion: 2, toVersion: 4 },
  ]);
  expect(fetchMock.mock.calls.map(([url]) => String(url))).toEqual([
    apiUrl("/custom-benchmarks/bench-1/behind-forks?limit=500"),
    apiUrl("/custom-benchmarks/bench-1/behind-forks?limit=500&cursor=41"),
  ]);
});

it("continues after an empty page when its cursor is non-null", async () => {
  const fetchMock = vi
    .fn<(url: string) => Promise<Response>>()
    .mockResolvedValueOnce(json(200, { revision: "2026-11-15T12:00:00Z", items: [], next_cursor: 12 }))
    .mockResolvedValueOnce(
      json(200, {
        revision: "2026-11-15T12:00:00Z", items: [
          { task_id: taskId(8), org: "dev-contributor", name: "other-fork", from_version: 2, to_version: 4 },
        ],
        next_cursor: null,
      }),
    );
  vi.stubGlobal("fetch", fetchMock);

  await expect(fetchBehindForks("bench-1")).resolves.toEqual([
    { taskId: taskId(8), org: "dev-contributor", name: "other-fork", fromVersion: 2, toVersion: 4 },
  ]);
  expect(fetchMock).toHaveBeenCalledTimes(2);
  expect(String(fetchMock.mock.calls[1]?.[0])).toBe(
    apiUrl("/custom-benchmarks/bench-1/behind-forks?limit=500&cursor=12"),
  );
});

it("stops on a full last page when its cursor is null", async () => {
  const items = Array.from({ length: 500 }, (_, index) => ({
    task_id: taskId(index + 1),
    org: "dev-contributor",
    name: `widget-${index + 1}`,
    from_version: 1,
    to_version: 2,
  }));
  const fetchMock = vi.fn<(url: string) => Promise<Response>>(async () =>
    json(200, { revision: "2026-11-15T12:00:00Z", items, next_cursor: null }),
  );
  vi.stubGlobal("fetch", fetchMock);

  await expect(fetchBehindForks("bench-1")).resolves.toHaveLength(500);
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("propagates a server error from a later page", async () => {
  const fetchMock = vi
    .fn<(url: string) => Promise<Response>>()
    .mockResolvedValueOnce(json(200, { revision: "2026-11-15T12:00:00Z", items: [], next_cursor: 12 }))
    .mockResolvedValueOnce(json(409, { detail: "benchmark is no longer editable" }));
  vi.stubGlobal("fetch", fetchMock);

  const failure = await fetchBehindForks("bench-1").catch((error: unknown) => error);

  expect(failure).toBeInstanceOf(CustomBenchmarkRequestError);
  expect((failure as Error).message).toBe("benchmark is no longer editable");
  expect(fetchMock).toHaveBeenCalledTimes(2);
});

it("rejects a cursor that does not advance", async () => {
  const fetchMock = vi
    .fn<(url: string) => Promise<Response>>()
    .mockResolvedValueOnce(json(200, { revision: "2026-11-15T12:00:00Z", items: [], next_cursor: 12 }))
    .mockResolvedValueOnce(json(200, { revision: "2026-11-15T12:00:00Z", items: [], next_cursor: 12 }));
  vi.stubGlobal("fetch", fetchMock);

  await expect(fetchBehindForks("bench-1")).rejects.toThrow("Behind-forks cursor did not advance");
  expect(fetchMock).toHaveBeenCalledTimes(2);
});

it("stops pagination when a pending request aborts", async () => {
  const fetchMock = vi.fn((_url: string, init: RequestInit) =>
    new Promise<Response>((_resolve, reject) => {
      init.signal?.addEventListener("abort", () => reject(init.signal?.reason), { once: true });
    }),
  );
  vi.stubGlobal("fetch", fetchMock);
  const controller = new AbortController();

  const request = fetchBehindForks("bench-1", controller.signal);
  controller.abort();

  await expect(request).rejects.toMatchObject({ name: "AbortError" });
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("does not start another page when abort races with a successful response", async () => {
  let resolvePage!: (response: Response) => void;
  const pendingPage = new Promise<Response>((resolve) => {
    resolvePage = resolve;
  });
  const fetchMock = vi.fn(() => pendingPage);
  vi.stubGlobal("fetch", fetchMock);
  const controller = new AbortController();

  const request = fetchBehindForks("bench-1", controller.signal);
  controller.abort();
  resolvePage(json(200, { revision: "2026-11-15T12:00:00Z", items: [], next_cursor: 12 }));

  await expect(request).rejects.toMatchObject({ name: "AbortError" });
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

/** A paged behind-fork read with a membership revision. */
function behindPage(ids: number[], revision: string, next_cursor: number | null) {
  return json(200, {
    revision,
    items: ids.map((index) => ({ task_id: taskId(index), org: "dev-contributor", name: `fork-${index}`, from_version: 1, to_version: 2 })),
    next_cursor,
  });
}

it.each([false, true])("restarts the complete behind list when the revision changes (empty last page: %s)", async (empty) => {
  const first = "2026-11-15T12:00:00Z";
  const moved = "2026-11-15T12:01:00Z";
  const fetchMock = vi.fn()
    .mockResolvedValueOnce(behindPage([1], first, 12))
    .mockResolvedValueOnce(behindPage(empty ? [] : [2], moved, null))
    .mockResolvedValueOnce(behindPage([2], moved, 12))
    .mockResolvedValueOnce(behindPage([1], moved, null));
  vi.stubGlobal("fetch", fetchMock);

  const rows = await fetchBehindForks("bench-1");

  expect(rows.map((row) => row.taskId)).toEqual([taskId(2), taskId(1)]);
  expect(fetchMock.mock.calls.map(([url]) => String(url))).toEqual([
    apiUrl("/custom-benchmarks/bench-1/behind-forks?limit=500"),
    apiUrl("/custom-benchmarks/bench-1/behind-forks?limit=500&cursor=12"),
    apiUrl("/custom-benchmarks/bench-1/behind-forks?limit=500"),
    apiUrl("/custom-benchmarks/bench-1/behind-forks?limit=500&cursor=12"),
  ]);
});

it.each([true, false])("rejects duplicate task ids within a stable revision (same page: %s)", async (samePage) => {
  const revision = "2026-11-15T12:00:00Z";
  const fetchMock = vi.fn()
    .mockResolvedValueOnce(behindPage(samePage ? [1, 1] : [1], revision, samePage ? null : 12))
    .mockResolvedValueOnce(behindPage([1], revision, null));
  vi.stubGlobal("fetch", fetchMock);

  await expect(fetchBehindForks("bench-1")).rejects.toThrow("Duplicate behind-fork task id");
  expect(fetchMock).toHaveBeenCalledTimes(samePage ? 1 : 2);
});

it("does not restart a changed revision after cancellation", async () => {
  const controller = new AbortController();
  const fetchMock = vi.fn()
    .mockResolvedValueOnce(behindPage([1], "2026-11-15T12:00:00Z", 12))
    .mockImplementationOnce(async () => {
      controller.abort();
      return behindPage([], "2026-11-15T12:01:00Z", null);
    });
  vi.stubGlobal("fetch", fetchMock);

  await expect(fetchBehindForks("bench-1", controller.signal)).rejects.toMatchObject({ name: "AbortError" });
  expect(fetchMock).toHaveBeenCalledTimes(2);
});

it.each([true, false])("reads only update availability from the summary endpoint (%s)", async (hasUpdates) => {
  const fetchMock = vi.fn().mockResolvedValue(json(200, { has_updates: hasUpdates }));
  vi.stubGlobal("fetch", fetchMock);
  const signal = new AbortController().signal;

  await expect(fetchBehindForksSummary("bench-1", signal)).resolves.toBe(hasUpdates);
  expect(fetchMock).toHaveBeenCalledWith(
    apiUrl("/custom-benchmarks/bench-1/behind-forks/summary"),
    expect.objectContaining({ signal }),
  );
});

it("posts visible task ids to tasks/counts and maps multi-item wire facts and unrunnable ids", /** Verify request serialization and multi-item response mapping for counts. */ async () => {
  const firstId = taskId(1);
  const secondId = taskId(2);
  const offPageBlockedId = taskId(9);
  const fetchMock = vi.fn().mockResolvedValue(
    json(200, {
      items: [
        {
          task_id: firstId,
          run_count: 3,
          graded_trial_count: 7,
          can_run: true,
          run_readiness: { runnable: true, admission: "accepted", reason: null },
          source_benchmark: "Terminal-Bench",
          fork_origin: { version: 1, latest_version: 2, can_update: true },
        },
        {
          task_id: secondId,
          run_count: 0,
          graded_trial_count: 0,
          can_run: false,
          run_readiness: { runnable: false, admission: "no_bundle", reason: "no bundle" },
          source_benchmark: null,
          fork_origin: null,
        },
      ],
      unrunnable_task_ids: [secondId, offPageBlockedId],
    }),
  );
  vi.stubGlobal("fetch", fetchMock);
  const signal = new AbortController().signal;

  const result = await fetchCustomBenchmarkTaskCounts(BENCHMARK_ID, [firstId, secondId], signal);

  expect(fetchMock).toHaveBeenCalledWith(
    apiUrl(`/custom-benchmarks/${BENCHMARK_ID}/tasks/counts`),
    expect.objectContaining({
      method: "POST",
      body: JSON.stringify({ task_ids: [firstId, secondId], include_unrunnable: true }),
      signal,
    }),
  );
  expect(result.unrunnableTaskIds).toEqual([secondId, offPageBlockedId]);
  expect(result.items.get(firstId)).toEqual({
    taskId: firstId,
    runCount: 3,
    gradedTrialCount: 7,
    canRun: true,
    runReadiness: { runnable: true, admission: "accepted", reason: null },
    sourceBenchmark: "Terminal-Bench",
    forkOrigin: { version: 1, latestVersion: 2, canUpdate: true },
  });
  expect(result.items.get(secondId)).toEqual({
    taskId: secondId,
    runCount: 0,
    gradedTrialCount: 0,
    canRun: false,
    runReadiness: { runnable: false, admission: "no_bundle", reason: "no bundle" },
    sourceBenchmark: null,
    forkOrigin: null,
  });

  fetchMock.mockResolvedValueOnce(json(404, { detail: "Custom benchmark not found" }));
  await expect(fetchCustomBenchmarkTaskCounts(BENCHMARK_ID, [firstId])).rejects.toMatchObject({
    status: 404,
    message: "Custom benchmark not found",
  });
});
