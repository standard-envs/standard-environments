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
  searchEvalPlannerCatalog,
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

  it("forwards the AbortSignal on a read and a write", async () => {
    const signal = new AbortController().signal;
    answer(200, { format: 1, catalog: {} });
    await fetchEvalPlannerCatalog({ signal });
    expect(calls().map((call) => call.signal)).toEqual([signal]);
    answer(200, detail());
    await createEvalPlan({ request_id: "req-5", name: "Draft" }, { signal });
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

  it("refuses a plan id before fetching", async () => {
    answer(200, detail());
    await expect(fetchEvalPlan("../etc")).rejects.toThrow(/plan id/);
    expect(vi.mocked(fetch)).not.toHaveBeenCalled();
  });
});
