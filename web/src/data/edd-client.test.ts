import { afterEach, describe, expect, it, vi } from "vitest";

import { DatasetRequestError } from "./dataset-client";
import {
  assertEddBoardId,
  assertEddRepoId,
  createEddBoard,
  deleteEddBoard,
  fetchEddBoard,
  fetchEddBoards,
  fetchEddTemplates,
  generateEddBoard,
  logEddIteration,
  previewEddBrief,
  previewEddScaffold,
  removeEddRepo,
  scanEddRepo,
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

describe("assertEddRepoId", () => {
  it.each(["", "../etc", ".repo", "-repo", "repo/name", "repo name", "repo\n", "répo"])(
    "rejects invalid repository id %j",
    (id) => expect(() => assertEddRepoId(id)).toThrow(/repository id/),
  );

  it.each(["a", "0", "Repo_1.name-2"])("accepts repository id %j", (id) => {
    expect(assertEddRepoId(id)).toBe(id);
  });
});

describe("edd client", () => {
  it("scans a repository and retains the returned board fields", async () => {
    answer(200, BOARD);
    expect(scanEddRepo).toEqual(expect.any(Function));
    const input = { repo_source_id: "12402b0d-41c1-4ceb-8fdc-93ea72337c72" };
    const got = await scanEddRepo("board-1", input);
    const [call] = calls();
    expect(call).toMatchObject({ method: "POST", url: "/api/ge/refinement/edd/boards/board-1/repos/scan-repo" });
    expect(JSON.parse(call?.body ?? "")).toEqual(input);
    expect(got).toEqual(BOARD);
  });

  it("generates a board with multiple repository selectors", async () => {
    answer(200, BOARD);
    const input = {
      repos: [
        { repo_source_id: "12402b0d-41c1-4ceb-8fdc-93ea72337c72", folder: null, ref: "feature/a", role: "template" as const, notes: "example" },
        { repo_source_id: "a7c5e1fb-3b0e-4169-b37d-5c9dd7bc77f8", role: null },
      ],
      include_agent_placeholder: false,
    };
    expect(await generateEddBoard("board-1", input)).toEqual(BOARD);
    expect(calls()[0]).toMatchObject({ method: "POST", url: "/api/ge/refinement/edd/boards/board-1/generate" });
    expect(JSON.parse(calls()[0]?.body ?? "")).toEqual(input);
  });

  it("removes a repository with an encoded safe id", async () => {
    answer(200, BOARD);
    const id = "Repo_1.name-2";
    expect(await removeEddRepo("board-1", id)).toEqual(BOARD);
    expect(calls()[0]).toEqual({ method: "DELETE", url: `/api/ge/refinement/edd/boards/board-1/repos/${encodeURIComponent(id)}`, body: undefined });
  });

  it.each(["target_repo", "template", "legacy_agent", "recon_notes"] as const)(
    "accepts the %s repository role", async (role) => {
      answer(200, BOARD);
      await scanEddRepo("board-1", { repo_source_id: "12402b0d-41c1-4ceb-8fdc-93ea72337c72", role });
      expect(JSON.parse(calls()[0]?.body ?? "").role).toBe(role);
    },
  );

  it("rejects invalid inputs before any request", async () => {
    answer(200, BOARD);
    const source = { repo_source_id: "12402b0d-41c1-4ceb-8fdc-93ea72337c72" };
    await expect(scanEddRepo("bad/id", source)).rejects.toThrow(/board id/);
    await expect(generateEddBoard("bad/id", { repos: [source] })).rejects.toThrow(/board id/);
    await expect(removeEddRepo("bad/id", "repo")).rejects.toThrow(/board id/);
    await expect(removeEddRepo("board-1", "../repo")).rejects.toThrow(/repository id/);
    await expect(scanEddRepo("board-1", { repo_source_id: "bad" })).rejects.toThrow();
    await expect(scanEddRepo("board-1", { ...source, extra: true } as never)).rejects.toThrow();
    await expect(scanEddRepo("board-1", { ...source, role: "unknown" } as never)).rejects.toThrow();
    await expect(generateEddBoard("board-1", { repos: [] })).rejects.toThrow();
    await expect(generateEddBoard("board-1", { repos: [{ ...source, extra: true }] } as never)).rejects.toThrow();
    await expect(generateEddBoard("board-1", { repos: [source], extra: true } as never)).rejects.toThrow();
    expect(vi.mocked(fetch)).not.toHaveBeenCalled();
  });

  it.each([404, 409, 422, 502, 503])("propagates HTTP %s for repository actions", async (status) => {
    const source = { repo_source_id: "12402b0d-41c1-4ceb-8fdc-93ea72337c72" };
    for (const action of [
      () => scanEddRepo("board-1", source),
      () => generateEddBoard("board-1", { repos: [source] }),
      () => removeEddRepo("board-1", "repo"),
    ]) {
      answer(status, { detail: "refused" });
      await expect(action()).rejects.toMatchObject({ name: "DatasetRequestError", status, message: "refused" });
    }
  });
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
