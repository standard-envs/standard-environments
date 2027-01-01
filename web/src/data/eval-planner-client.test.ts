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
  version: 4,
  description: "a draft",
  base_gym: "gym",
  scope_preset: "narrow",
  goal_text: "ship",
  extra: { kept: true },
};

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
  });

  it("accepts lowercase letters, digits, dashes and underscores", () => {
    expect(assertEvalPlanId("a")).toBe("a");
    expect(assertEvalPlanId("plan_1-a")).toBe("plan_1-a");
  });
});

describe("eval planner client", () => {
  it("reads the catalog", async () => {
    answer(200, { catalog: [{ id: "gym", name: "Gym", extra: 1 }] });
    const got = await fetchEvalPlannerCatalog();
    expect(calls()).toEqual([
      { method: "GET", url: "/api/ge/refinement/eval-planner/catalog", body: undefined, signal: undefined },
    ]);
    expect(got.catalog[0]).toMatchObject({ id: "gym", name: "Gym", extra: 1 });
  });

  it("searches the catalog, encoding only the filters it was given", async () => {
    answer(200, { results: [], total: 0 });
    await searchEvalPlannerCatalog({ q: "a b", tier: "core", limit: 10 });
    expect(calls()[0]?.url).toBe(
      "/api/ge/refinement/eval-planner/catalog/search?q=a+b&tier=core&limit=10",
    );
  });

  it("searches with every filter", async () => {
    answer(200, { results: [{ id: "gym" }], total: 1 });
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
    expect(got.total).toBe(1);
  });

  it("reads the plan list", async () => {
    answer(200, { plans: [PLAN] });
    const got = await fetchEvalPlans();
    expect(calls()[0]).toMatchObject({ method: "GET", url: "/api/ge/refinement/eval-planner/plans" });
    expect(got.plans).toHaveLength(1);
  });

  it("reads one plan and keeps fields it does not name", async () => {
    answer(200, PLAN);
    const got = await fetchEvalPlan("plan-1");
    expect(calls()[0]).toMatchObject({
      method: "GET",
      url: "/api/ge/refinement/eval-planner/plans/plan-1",
    });
    expect(got.extra).toEqual({ kept: true });
    expect(got.version).toBe(4);
  });

  it("creates a plan with the fields it was given", async () => {
    answer(200, PLAN);
    await createEvalPlan({ request_id: "req-1", name: "Draft", goal_text: "ship" });
    const [call] = calls();
    expect(call).toMatchObject({ method: "POST", url: "/api/ge/refinement/eval-planner/plans" });
    expect(JSON.parse(call?.body ?? "")).toEqual({
      request_id: "req-1",
      name: "Draft",
      goal_text: "ship",
    });
  });

  it("updates a plan with only the fields it was given", async () => {
    answer(200, PLAN);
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

  it("keeps a reconvert flag on a partial update", async () => {
    answer(200, PLAN);
    await updateEvalPlan("plan-1", { request_id: "req-3", expected_version: 4, reconvert: true });
    expect(JSON.parse(calls()[0]?.body ?? "")).toEqual({
      request_id: "req-3",
      expected_version: 4,
      reconvert: true,
    });
  });

  it("deletes a confirmed plan", async () => {
    answer(200, { deleted: "plan-1" });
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
    answer(200, { catalog: [] });
    await fetchEvalPlannerCatalog({ signal });
    answer(200, PLAN);
    await createEvalPlan({ request_id: "req-5" }, { signal });
    expect(calls().every((call) => call.signal === signal)).toBe(true);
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

  it("keeps a string 409 as a plain DatasetRequestError", async () => {
    answer(409, { detail: "repeated request" });
    const error = await createEvalPlan({ request_id: "req-7" }).catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(DatasetRequestError);
    expect(error).not.toBeInstanceOf(EvalPlannerConflictError);
  });

  it.each([404, 422, 503])("raises DatasetRequestError for HTTP %s", async (status) => {
    answer(status, { detail: "no" });
    await expect(fetchEvalPlan("plan-1")).rejects.toBeInstanceOf(DatasetRequestError);
  });

  it("refuses a plan id before fetching", async () => {
    answer(200, PLAN);
    await expect(fetchEvalPlan("../etc")).rejects.toThrow(/plan id/);
    expect(vi.mocked(fetch)).not.toHaveBeenCalled();
  });
});
