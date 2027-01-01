import { afterEach, describe, expect, it, vi } from "vitest";

import { DatasetRequestError } from "./dataset-client";
import {
  assertEddBoardId,
  createEddBoard,
  deleteEddBoard,
  fetchEddBoard,
  fetchEddBoards,
  fetchEddTemplates,
  logEddIteration,
  previewEddBrief,
  previewEddScaffold,
  updateEddBoard,
  validateEddBoard,
} from "./edd-client";

const BOARD = {
  id: "board-1",
  name: "Board",
  schema_version: 1,
  sandbox: { port_base: 4100 },
  handoff: { written: true },
  eval_artifact: { id: "art-1" },
  local_analyses: [{ verdict: "ready" }],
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
function calls(): { method: string; url: string; body: string | undefined }[] {
  return vi.mocked(fetch).mock.calls.map(([url, init]) => ({
    method: (init as RequestInit | undefined)?.method ?? "GET",
    url: String(url),
    body: (init as RequestInit | undefined)?.body as string | undefined,
  }));
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("assertEddBoardId", () => {
  it("rejects an id the proxy would answer 404 for, before any request", () => {
    expect(() => assertEddBoardId("Has Caps")).toThrow(/board id/);
    expect(() => assertEddBoardId("-leading-dash")).toThrow(/board id/);
    expect(() => assertEddBoardId("")).toThrow(/board id/);
  });

  it("accepts lowercase letters, digits, dashes and underscores", () => {
    expect(assertEddBoardId("a")).toBe("a");
    expect(assertEddBoardId("board_1-a")).toBe("board_1-a");
  });
});

describe("edd client", () => {
  it("reads the template list", async () => {
    answer(200, { templates: [{ id: "blank", name: "Blank", extra: 1 }] });
    const got = await fetchEddTemplates();
    expect(calls()).toEqual([{ method: "GET", url: "/api/ge/refinement/edd/templates", body: undefined }]);
    expect(got.templates[0]).toMatchObject({ id: "blank", name: "Blank", extra: 1 });
  });

  it("reads the board list", async () => {
    answer(200, { boards: [{ id: "board-1", name: "Board", updated_at: "t" }] });
    const got = await fetchEddBoards();
    expect(calls()[0]).toMatchObject({ method: "GET", url: "/api/ge/refinement/edd/boards" });
    expect(got.boards).toHaveLength(1);
  });

  it("reads one board and keeps fields it does not name", async () => {
    answer(200, BOARD);
    const got = await fetchEddBoard("board-1");
    expect(calls()[0]).toMatchObject({ method: "GET", url: "/api/ge/refinement/edd/boards/board-1" });
    expect(got.sandbox).toEqual({ port_base: 4100 });
    expect(got.eval_artifact).toEqual({ id: "art-1" });
  });

  it("creates a board", async () => {
    answer(200, BOARD);
    await createEddBoard({ name: "Board", goal: "ship" });
    const [call] = calls();
    expect(call).toMatchObject({ method: "POST", url: "/api/ge/refinement/edd/boards" });
    expect(JSON.parse(call?.body ?? "")).toEqual({ name: "Board", goal: "ship" });
  });

  it("updates a board with only the fields it was given", async () => {
    answer(200, BOARD);
    await updateEddBoard("board-1", { name: "Renamed" });
    const [call] = calls();
    expect(call).toMatchObject({ method: "PUT", url: "/api/ge/refinement/edd/boards/board-1" });
    expect(JSON.parse(call?.body ?? "")).toEqual({ name: "Renamed" });
  });

  it("refuses an update whose id names another board", async () => {
    answer(200, BOARD);
    await expect(updateEddBoard("board-1", { id: "board-2" })).rejects.toThrow(/board id/);
    expect(vi.mocked(fetch)).not.toHaveBeenCalled();
  });

  it("updates a board with the document it was given", async () => {
    answer(200, BOARD);
    await updateEddBoard("board-1", BOARD);
    const [call] = calls();
    expect(call).toMatchObject({ method: "PUT", url: "/api/ge/refinement/edd/boards/board-1" });
    expect(JSON.parse(call?.body ?? "")).toMatchObject({ sandbox: { port_base: 4100 } });
  });

  it("deletes a board", async () => {
    answer(200, { deleted: "board-1" });
    const got = await deleteEddBoard("board-1");
    expect(calls()[0]).toMatchObject({ method: "DELETE", url: "/api/ge/refinement/edd/boards/board-1" });
    expect(got.deleted).toBe("board-1");
  });

  it("logs an iteration", async () => {
    answer(200, BOARD);
    await logEddIteration("board-1", { summary: "ran", phase: "run_eval" });
    const [call] = calls();
    expect(call).toMatchObject({ method: "POST", url: "/api/ge/refinement/edd/boards/board-1/iterations" });
    expect(JSON.parse(call?.body ?? "")).toEqual({ summary: "ran", phase: "run_eval" });
  });

  it("previews a brief for a stage", async () => {
    answer(200, { board_id: "board-1", stage: "seed_world", title: "t", summary: "s", markdown: "m" });
    const got = await previewEddBrief("board-1", "seed_world");
    const [call] = calls();
    expect(call).toMatchObject({ method: "POST", url: "/api/ge/refinement/edd/boards/board-1/brief" });
    expect(JSON.parse(call?.body ?? "")).toEqual({ stage: "seed_world" });
    expect(got.stage).toBe("seed_world");
  });

  it("validates the stored board when no candidate is given", async () => {
    answer(200, { ok: true, verdict: "ready", checks: [] });
    const got = await validateEddBoard("board-1");
    const [call] = calls();
    expect(call).toMatchObject({ method: "POST", url: "/api/ge/refinement/edd/boards/board-1/validate" });
    expect(JSON.parse(call?.body ?? "")).toEqual({});
    expect(got.verdict).toBe("ready");
  });

  it("forwards a candidate board's own fields for validation", async () => {
    answer(200, { ok: false, verdict: "blocked", checks: [] });
    await validateEddBoard("board-1", { port_base: 4100, graph: { nodes: [], edges: [] } });
    expect(JSON.parse(calls()[0]?.body ?? "")).toEqual({
      port_base: 4100,
      graph: { nodes: [], edges: [] },
    });
  });

  it("previews a scaffold, sending an object when no port base is given", async () => {
    answer(200, { board_id: "board-1", directory: "/tmp/s", port_base: 4100 });
    const got = await previewEddScaffold("board-1");
    const [call] = calls();
    expect(call).toMatchObject({
      method: "POST",
      url: "/api/ge/refinement/edd/boards/board-1/scaffold-preview",
    });
    expect(JSON.parse(call?.body ?? "")).toEqual({});
    expect(got.port_base).toBe(4100);
  });

  it.each([404, 422, 503])("raises DatasetRequestError for HTTP %s", async (status) => {
    answer(status, { detail: "no" });
    await expect(fetchEddBoard("board-1")).rejects.toBeInstanceOf(DatasetRequestError);
  });

  it("refuses a board id before fetching", async () => {
    answer(200, BOARD);
    await expect(fetchEddBoard("../etc")).rejects.toThrow(/board id/);
    expect(vi.mocked(fetch)).not.toHaveBeenCalled();
  });

  it("refuses a port base outside 1024-64500 before fetching", async () => {
    answer(200, { ok: true, verdict: "ready", checks: [] });
    await expect(validateEddBoard("board-1", { port_base: 80 })).rejects.toThrow(/port_base/);
    expect(vi.mocked(fetch)).not.toHaveBeenCalled();
  });
});
