import { afterEach, expect, it, vi } from "vitest";
import { fetchTaskRuns } from "./dataset-client";

vi.mock("./real", () => ({ listTrials: () => [] }));
const taskId = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const trialId = "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f";

/** Supplies the list endpoint wire shape without detail-only rewards. */
function page(overrides: Record<string, unknown> = {}) {
  return { items: [{ trial_id: trialId, task_id: taskId, agent_name: "codex",
    model_name: null, exception_type: null, started_at: null,
    finished_at: "2026-10-01T12:00:00Z", cost_usd: null }],
    total: 1051, limit: 25, offset: 50, ...overrides };
}

/** Returns an independent response body for a hermetic API read. */
function response(body: unknown) { return new Response(JSON.stringify(body)); }

afterEach(() => vi.unstubAllGlobals());

it("requests one explicit API page and retains its actual server cursor", async () => {
  const signal = new AbortController().signal;
  const fetch = vi.fn().mockResolvedValue(response(page()));
  vi.stubGlobal("fetch", fetch);
  const rows = await fetchTaskRuns(taskId, null, signal, { offset: 50 });
  expect(fetch).toHaveBeenCalledExactlyOnceWith(
    expect.stringContaining(`/trials?task_id=${taskId}&limit=50&offset=50`),
    { method: "GET", signal });
  expect(rows).toMatchObject({ total: 1051, limit: 25, offset: 50 });
  expect(rows.items).toEqual([expect.objectContaining({ trialId, source: "api" })]);
});

it.each([
  ["invalid total", { total: -1 }],
  ["invalid row", { items: [{ trial_id: "not-a-uuid" }] }],
  ["wrong cursor", { offset: 0 }],
  ["foreign task", { items: [{ ...page().items[0], task_id: "7db115b0-5575-4d8a-a6f1-dd2481988ceb" }] }],
])("rejects %s rather than presenting a sharing page", async (_name, invalid) => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(page(invalid))));
  await expect(fetchTaskRuns(taskId, null, undefined, { offset: 50 })).rejects.toThrow();
});

it("propagates aborted page requests without manufacturing empty results", async () => {
  const controller = new AbortController();
  const aborted = new DOMException("Aborted", "AbortError");
  vi.stubGlobal("fetch", vi.fn().mockRejectedValue(aborted));
  controller.abort();
  await expect(fetchTaskRuns(taskId, null, controller.signal, { offset: 50 })).rejects.toBe(aborted);
});
