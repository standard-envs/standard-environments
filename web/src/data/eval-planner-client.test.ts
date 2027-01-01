import { afterEach, describe, expect, it, vi } from "vitest";

import { DatasetRequestError } from "./dataset-client";
import {
  EvalPlannerConflictError,
  assertEvalPlanId,
  createEvalPlan,
  deleteEvalPlan,
  fetchEvalPlan,
  fetchEvalPlannerCatalog,
  fetchEvalPlans,
  previewEvalPlanBrief,
  previewEvalPlanGym,
  previewEvalPlanScaffold,
  recordEvalPlanCheck,
  rescanEvalPlan,
  scopeEvalPlan,
  searchEvalPlannerCatalog,
  searchEvalPlannerTraces,
  convertEvalPlan,
  updateEvalPlan,
} from "./eval-planner-client";

const PLAN = {
  id: "plan-1",
  name: "Draft",
  description: "a draft",
  base_gym: "gym",
  graph: { nodes: [], edges: [] },
};

/** The detail envelope the service returns for a read, a create and an update. */
function detail(version = 4): unknown {
  return { format: 1, plan: PLAN, version };
}

/** Stub `fetch` so the next call gets this status and payload. */
function answer(status: number, payload: unknown): void {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => ({
      ok: status >= 200 && status < 300,
      status,
      json: async () => payload,
    })),
  );
}

/** The requests the stubbed `fetch` saw, in order. */
function calls(): { method: string; url: string; body: string | undefined; signal: unknown }[] {
  return vi.mocked(fetch).mock.calls.map(([url, init]) => ({
    method: (init as RequestInit | undefined)?.method ?? "GET",
    url: String(url),
    body: (init as RequestInit | undefined)?.body as string | undefined,
    signal: (init as RequestInit | undefined)?.signal,
  }));
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("assertEvalPlanId", () => {
  it("rejects an id the proxy would answer 404 for, before any request", () => {
    expect(() => assertEvalPlanId("Has Caps")).toThrow(/plan id/);
    expect(() => assertEvalPlanId("-leading-dash")).toThrow(/plan id/);
    expect(() => assertEvalPlanId("")).toThrow(/plan id/);
    expect(() => assertEvalPlanId("a/b")).toThrow(/plan id/);
    expect(() => assertEvalPlanId("plan\n")).toThrow(/plan id/);
    expect(() => assertEvalPlanId("plan\r\n")).toThrow(/plan id/);
  });

  it("accepts lowercase letters, digits, dashes and underscores", () => {
    expect(assertEvalPlanId("a")).toBe("a");
    expect(assertEvalPlanId("plan_1-a")).toBe("plan_1-a");
  });
});

describe("eval planner client", () => {
  it("reads the catalog as an object", async () => {
    answer(200, { format: 1, catalog: { scope: { presets: [] }, gyms: [{ id: "gym" }] } });
    const got = await fetchEvalPlannerCatalog();
    expect(calls()).toEqual([
      { method: "GET", url: "/api/ge/refinement/eval-planner/catalog", body: undefined, signal: undefined },
    ]);
    expect(got.catalog.gyms).toEqual([{ id: "gym" }]);
  });

  it("searches the catalog, encoding only the filters it was given", async () => {
    answer(200, { format: 1, search: { matches: [] } });
    await searchEvalPlannerCatalog({ q: "a b", tier: "core", limit: 10 });
    expect(calls()[0]?.url).toBe(
      "/api/ge/refinement/eval-planner/catalog/search?q=a+b&tier=core&limit=10",
    );
  });

  it("searches with every filter and keeps the search object", async () => {
    answer(200, { format: 1, search: { matches: [{ id: "gym" }], total: 1 } });
    const got = await searchEvalPlannerCatalog({
      q: "",
      tier: "all",
      backend: "docker",
      limit: 60,
      offset: 120,
    });
    expect(calls()[0]?.url).toBe(
      "/api/ge/refinement/eval-planner/catalog/search?q=&tier=all&backend=docker&limit=60&offset=120",
    );
    expect(got.search).toMatchObject({ total: 1 });
  });

  it("reads the plan list, whose rows carry no version", async () => {
    answer(200, { format: 1, plans: [{ id: "plan-1", name: "Draft", node_count: 3 }] });
    const got = await fetchEvalPlans();
    expect(calls()[0]).toMatchObject({ method: "GET", url: "/api/ge/refinement/eval-planner/plans" });
    expect(got.plans[0]).toMatchObject({ id: "plan-1", node_count: 3 });
    expect(got.plans[0]).not.toHaveProperty("version");
  });

  it("reads one plan from the detail envelope", async () => {
    answer(200, detail());
    const got = await fetchEvalPlan("plan-1");
    expect(calls()[0]).toMatchObject({
      method: "GET",
      url: "/api/ge/refinement/eval-planner/plans/plan-1",
    });
    expect(got.version).toBe(4);
    expect(got.plan.graph).toEqual({ nodes: [], edges: [] });
  });

  it("creates a plan with the fields it was given", async () => {
    answer(200, detail());
    await createEvalPlan({ request_id: "req-1", name: "Draft", base_gym: null });
    const [call] = calls();
    expect(call).toMatchObject({ method: "POST", url: "/api/ge/refinement/eval-planner/plans" });
    expect(JSON.parse(call?.body ?? "")).toEqual({
      request_id: "req-1",
      name: "Draft",
      base_gym: null,
    });
  });

  const scan = {
    request_id: "0b076ca4-6a46-47bc-aefa-a66e7458d103",
    sources: [
      { repo_source_id: "00000000-0000-0000-0000-000000000001" },
      { repo_source_id: "00000000-0000-0000-0000-000000000001", ref: "topic/ui", folder: "app", role: "backend" },
    ],
    auto_convert: false,
  };

  it("creates from ordered selections with initial scope and metadata", async () => {
    answer(200, detail(1));
    const input = {
      ...scan, name: "Draft", plan_id: "plan-1", description: "demo", base_gym: "shop",
      goal: "test", preset: "smart_default" as const,
    };
    const result = await createEvalPlan(input);
    expect(result.version).toBe(1);
    const [call] = calls();
    expect(call).toMatchObject({ method: "POST", url: "/api/ge/refinement/eval-planner/plans" });
    expect(JSON.parse(call.body ?? "")).toEqual(input);
  });

  it("rescans the version read, keeping the signal and returned draft", async () => {
    const signal = new AbortController().signal;
    answer(200, detail(5));
    const input = { ...scan, expected_version: 4 };
    const result = await rescanEvalPlan("plan-1", input, { signal });
    expect(result.version).toBe(5);
    const [call] = calls();
    expect(call).toMatchObject({ method: "POST", url: "/api/ge/refinement/eval-planner/plans/plan-1/rescan" });
    expect(call.signal).toBe(signal);
    expect(JSON.parse(call.body ?? "")).toEqual(input);
  });

  it("refuses empty scans and client-supplied file maps before fetch", async () => {
    answer(200, detail());
    await expect(createEvalPlan({ ...scan, name: "Draft", sources: [] })).rejects.toThrow();
    const sources = [{ ...scan.sources[0], files: { "main.py": "pass" } }];
    await expect(rescanEvalPlan("p", { ...scan, sources, expected_version: 4 })).rejects.toThrow();
    expect(calls()).toHaveLength(0);
  });

  it("updates a plan with only the fields it was given", async () => {
    answer(200, detail(5));
    await updateEvalPlan("plan-1", { request_id: "req-2", expected_version: 4, name: "Renamed" });
    const [call] = calls();
    expect(call).toMatchObject({
      method: "POST",
      url: "/api/ge/refinement/eval-planner/plans/plan-1/update",
    });
    expect(JSON.parse(call?.body ?? "")).toEqual({
      request_id: "req-2",
      expected_version: 4,
      name: "Renamed",
    });
  });

  it("keeps notes and a graph on a partial update", async () => {
    answer(200, detail(5));
    const graph = { nodes: [{ id: "n", label: "N" }], edges: [] };
    await updateEvalPlan("plan-1", { request_id: "req-3", expected_version: 4, notes: ["a"], graph });
    expect(JSON.parse(calls()[0]?.body ?? "")).toEqual({
      request_id: "req-3",
      expected_version: 4,
      notes: ["a"],
      graph,
    });
  });

  it("deletes a confirmed plan", async () => {
    answer(200, { format: 1, deleted: "plan-1" });
    const got = await deleteEvalPlan("plan-1", {
      request_id: "req-4",
      expected_version: 4,
      confirm: true,
    });
    const [call] = calls();
    expect(call).toMatchObject({
      method: "POST",
      url: "/api/ge/refinement/eval-planner/plans/plan-1/delete",
    });
    expect(JSON.parse(call?.body ?? "")).toEqual({
      request_id: "req-4",
      expected_version: 4,
      confirm: true,
    });
    expect(got.deleted).toBe("plan-1");
  });

  it("forwards the AbortSignal on a read, a write and a preview", async () => {
    const signal = new AbortController().signal;
    answer(200, { format: 1, catalog: {} });
    await fetchEvalPlannerCatalog({ signal });
    expect(calls().map((call) => call.signal)).toEqual([signal]);
    answer(200, detail());
    await createEvalPlan({ request_id: "req-5", name: "Draft" }, { signal });
    expect(calls().map((call) => call.signal)).toEqual([signal]);
    answer(200, { format: 1, brief: {} });
    await previewEvalPlanBrief("plan-1", undefined, { signal });
    expect(calls().map((call) => call.signal)).toEqual([signal]);
  });

  it("raises a conflict error for a structured 409, still a DatasetRequestError", async () => {
    answer(409, { detail: { error: "newer_version", summary: "stale", version: 7 } });
    const error = await updateEvalPlan("plan-1", {
      request_id: "req-6",
      expected_version: 4,
    }).catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(EvalPlannerConflictError);
    expect(error).toBeInstanceOf(DatasetRequestError);
    const conflict = error as EvalPlannerConflictError;
    expect(conflict.status).toBe(409);
    expect(conflict.conflict).toEqual({ error: "newer_version", summary: "stale", version: 7 });
  });

  it("keeps an extra key on a structured 409", async () => {
    answer(409, { detail: { error: "newer_version", summary: "stale", version: 7, extra: "x" } });
    const error = await updateEvalPlan("plan-1", {
      request_id: "req-8",
      expected_version: 4,
    }).catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(EvalPlannerConflictError);
    expect((error as EvalPlannerConflictError).conflict).toMatchObject({
      error: "newer_version",
      summary: "stale",
      version: 7,
      extra: "x",
    });
  });

  it("keeps a negative conflict version as a plain refusal", async () => {
    answer(409, { detail: { error: "newer_version", summary: "stale", version: -1 } });
    const error = await updateEvalPlan("plan-1", {
      request_id: "req-9",
      expected_version: 4,
    }).catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(DatasetRequestError);
    expect(error).not.toBeInstanceOf(EvalPlannerConflictError);
  });

  it("keeps a string 409 as a plain DatasetRequestError", async () => {
    answer(409, { detail: "repeated request" });
    const error = await createEvalPlan({ request_id: "req-7", name: "Draft" }).catch(
      (caught: unknown) => caught,
    );
    expect(error).toBeInstanceOf(DatasetRequestError);
    expect(error).not.toBeInstanceOf(EvalPlannerConflictError);
  });

  it("names the planner in a 422 whose detail is an array", async () => {
    answer(422, { detail: [{ loc: ["query", "limit"], msg: "greater than 0", type: "greater_than" }] });
    const error = await searchEvalPlannerCatalog({ limit: 1 }).catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(DatasetRequestError);
    expect((error as DatasetRequestError).message).toBe("Eval Planner request failed with HTTP 422");
  });

  it.each([404, 422, 503])("raises DatasetRequestError for HTTP %s", async (status) => {
    answer(status, { detail: "no" });
    await expect(fetchEvalPlan("plan-1")).rejects.toBeInstanceOf(DatasetRequestError);
  });

  it("refuses a detail whose version is not a nonnegative integer", async () => {
    answer(200, { format: 1, plan: PLAN, version: 1.5 });
    await expect(fetchEvalPlan("plan-1")).rejects.toThrow();
  });

  it("searches traces for one workflow", async () => {
    answer(200, { format: 1, sessions: [{ id: "t1", title: "lane · run" }] });
    const found = await searchEvalPlannerTraces({
      workflow_id: "11111111-1111-4111-8111-111111111111",
      lane: "main",
      run: "r1",
      q: "seat",
      limit: 5,
    });
    expect(found.sessions).toEqual([{ id: "t1", title: "lane · run" }]);
    const [call] = calls();
    const url = new URL(call.url, "http://local");
    expect(url.pathname).toBe("/api/ge/refinement/eval-planner/traces");
    expect(url.searchParams.get("workflow_id")).toBe("11111111-1111-4111-8111-111111111111");
    expect(url.searchParams.get("lane")).toBe("main");
    expect(url.searchParams.get("run")).toBe("r1");
    expect(url.searchParams.get("q")).toBe("seat");
    expect(url.searchParams.get("limit")).toBe("5");
  });

  it("sends only the workflow when the other trace filters are omitted", async () => {
    answer(200, { format: 1, sessions: [] });
    await searchEvalPlannerTraces({ workflow_id: "11111111-1111-4111-8111-111111111111" });
    const [call] = calls();
    expect(new URL(call.url, "http://local").search).toBe(
      "?workflow_id=11111111-1111-4111-8111-111111111111",
    );
  });

  it("refuses a trace search whose workflow id is not a uuid", async () => {
    answer(200, { format: 1, sessions: [] });
    await expect(searchEvalPlannerTraces({ workflow_id: "workflow-1" })).rejects.toThrow();
    expect(vi.mocked(fetch).mock.calls.length).toBe(0);
  });

  it("scopes a plan with the fields it was given", async () => {
    answer(200, detail());
    await scopeEvalPlan("plan-1", {
      request_id: "22222222-2222-4222-8222-222222222222",
      expected_version: 4,
      preset: "pr_and_review",
      capabilities: ["core_code_and_board"],
      node_overrides: { api: "in_scope" },
      reset_locks: false,
    });
    const [call] = calls();
    expect(call.method).toBe("POST");
    expect(call.url).toContain("/refinement/eval-planner/plans/plan-1/scope");
    expect(JSON.parse(call.body ?? "")).toEqual({
      request_id: "22222222-2222-4222-8222-222222222222",
      expected_version: 4,
      preset: "pr_and_review",
      capabilities: ["core_code_and_board"],
      node_overrides: { api: "in_scope" },
      reset_locks: false,
    });
  });

  it("refuses a scope preset the service does not have", async () => {
    answer(200, detail());
    await expect(
      scopeEvalPlan("plan-1", {
        request_id: "22222222-2222-4222-8222-222222222222",
        expected_version: 4,
        preset: "made-up" as "everything",
      }),
    ).rejects.toThrow();
    expect(vi.mocked(fetch).mock.calls.length).toBe(0);
  });

  it("converts a plan", async () => {
    answer(200, detail(5));
    const saved = await convertEvalPlan("plan-1", {
      request_id: "33333333-3333-4333-8333-333333333333",
      expected_version: 4,
    });
    expect(saved.version).toBe(5);
    const [call] = calls();
    expect(call.url).toContain("/plans/plan-1/convert");
    expect(JSON.parse(call.body ?? "")).toEqual({
      request_id: "33333333-3333-4333-8333-333333333333",
      expected_version: 4,
    });
  });

  it("records a check", async () => {
    answer(200, detail());
    await recordEvalPlanCheck("plan-1", {
      request_id: "44444444-4444-4444-8444-444444444444",
      expected_version: 2,
      id: "health-check",
      status: "verified",
      note: "Health endpoint responds",
    });
    const [call] = calls();
    expect(call.url).toContain("/plans/plan-1/checks");
    expect(JSON.parse(call.body ?? "").status).toBe("verified");
  });

  it("refuses a check status the service does not store", async () => {
    answer(200, detail());
    await expect(
      recordEvalPlanCheck("plan-1", {
        request_id: "44444444-4444-4444-8444-444444444444",
        expected_version: 2,
        id: "health-check",
        status: "done" as "verified",
      }),
    ).rejects.toThrow();
    expect(vi.mocked(fetch).mock.calls.length).toBe(0);
  });

  it("previews a brief with no body when no stage is given", async () => {
    answer(200, { format: 1, brief: { stage: "scaffold_gaps" } });
    const rendered = await previewEvalPlanBrief("plan-1");
    expect(rendered.brief).toEqual({ stage: "scaffold_gaps" });
    const [call] = calls();
    expect(call.method).toBe("POST");
    expect(call.url).toContain("/plans/plan-1/brief");
    expect(call.body).toBeUndefined();
  });

  it("previews a brief at the stage it was given", async () => {
    answer(200, { format: 1, brief: { stage: "deep_scan" } });
    await previewEvalPlanBrief("plan-1", { stage: "deep_scan" });
    expect(JSON.parse(calls()[0].body ?? "")).toEqual({ stage: "deep_scan" });
  });

  it("refuses a brief stage the service cannot render", async () => {
    answer(200, { format: 1, brief: {} });
    await expect(previewEvalPlanBrief("plan-1", { stage: "final" as "deep_scan" })).rejects.toThrow();
    expect(vi.mocked(fetch).mock.calls.length).toBe(0);
  });

  it("previews the scaffold and the gym files", async () => {
    answer(200, { format: 1, files: { "main.py": "print(1)" }, contract: { name: "gym" } });
    const scaffold = await previewEvalPlanScaffold("plan-1", { world: "captured" });
    expect(scaffold.files["main.py"]).toBe("print(1)");
    expect(JSON.parse(calls()[0].body ?? "")).toEqual({ world: "captured" });
    expect(calls()[0].url).toContain("/scaffold-preview");
    answer(200, { format: 1, files: {}, contract: {} });
    await previewEvalPlanGym("plan-1");
    expect(calls()[0].url).toContain("/gym-preview");
    expect(calls()[0].body).toBeUndefined();
  });

  it("raises a conflict from a scope and a 404 from a preview", async () => {
    answer(409, { detail: { error: "stale", summary: "reread", version: 6 } });
    await expect(
      scopeEvalPlan("plan-1", {
        request_id: "22222222-2222-4222-8222-222222222222",
        expected_version: 4,
      }),
    ).rejects.toBeInstanceOf(EvalPlannerConflictError);
    answer(404, { detail: "Plan not found" });
    await expect(previewEvalPlanBrief("plan-1")).rejects.toMatchObject({ status: 404 });
    answer(422, { detail: [{ msg: "bad" }] });
    await expect(previewEvalPlanScaffold("plan-1", {})).rejects.toMatchObject({ status: 422 });
    answer(503, { detail: "down" });
    await expect(previewEvalPlanGym("plan-1", {})).rejects.toMatchObject({ status: 503 });
  });

  it("rejects the plan id before a scope or a preview", async () => {
    answer(200, detail());
    await expect(
      scopeEvalPlan("Bad Id", {
        request_id: "22222222-2222-4222-8222-222222222222",
        expected_version: 4,
      }),
    ).rejects.toThrow(/plan id/);
    await expect(
      convertEvalPlan("../x", {
        request_id: "33333333-3333-4333-8333-333333333333",
        expected_version: 0,
      }),
    ).rejects.toThrow(/plan id/);
    await expect(previewEvalPlanBrief("")).rejects.toThrow(/plan id/);
    expect(vi.mocked(fetch).mock.calls.length).toBe(0);
  });

  it("refuses a plan id before fetching", async () => {
    answer(200, detail());
    await expect(fetchEvalPlan("../etc")).rejects.toThrow(/plan id/);
    expect(vi.mocked(fetch)).not.toHaveBeenCalled();
  });
});
