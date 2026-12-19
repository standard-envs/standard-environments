import { beforeEach, expect, it, vi } from "vitest";
import { loadExport, verifyExport } from "./source";
import reviewed from "./reviewed.json";

const api = vi.hoisted(() => ({
  tasks: vi.fn(), runs: vi.fn(), trial: vi.fn(), file: vi.fn(), group: vi.fn(),
}));
vi.mock("@/data/campaigns-client", () => ({ fetchCampaignTasks: vi.fn() }));
vi.mock("@/data/custom-benchmarks-client", () => ({ fetchCustomBenchmarkMembers: vi.fn() }));
vi.mock("@/data/dataset-client", () => ({ fetchPublicationTaskPage: api.tasks }));
vi.mock("@/data/runs-client", () => ({ fetchTaskRunBatch: api.runs }));
vi.mock("@/data/client", () => ({ fetchApiTrial: api.trial }));
vi.mock("@/data/trial-stream", () => ({ fetchTrialFileDownload: api.file }));
vi.mock("@/data/run-groups-client", () => ({ fetchRunGroup: api.group }));

const scope = { id: "dataset", viewer: "owner", name: "Demo", custom: false, total: 2 };
const source = { kind: "all", id: "" } as const;
const signal = new AbortController().signal;
const task = { id: "task", digest: reviewed[0].digest, name: "Travel" };
const trial = {
  task_id: task.id, task_digest: task.digest, submitted_by: "owner", trial_id: "success",
  job_id: "job", trial_name: "travel__1", finished_at: "2026-12-01T12:00:00Z", can_analyze: true,
  solved: true, reward: 1, reward_dimension: "reward", judge: { backend: "judge" },
  rewards: [{ dimension: "reward", status: "scored", value: 1 }], model_name: "teacher", agent_name: "agent",
};

beforeEach(() => {
  vi.resetAllMocks();
  api.tasks.mockImplementation((_, { offset }) => ({
    total: 2, items: [offset ? task : { ...task, id: "other", digest: "unreviewed" }],
  }));
  api.runs.mockImplementation((_, __, ___, offset) => new Map([[task.id, {
    items: [{ jobId: "job", submittedBy: "owner", trialIds: offset ? ["success"] : ["failed"] }],
    hasMore: !offset, limit: 1,
  }]]));
  api.trial.mockImplementation((id) => id === "failed"
    ? { ...trial, trial_id: id, attempt_outcome: "failed" } : trial);
  api.file.mockResolvedValue({ blob: { text: async () => JSON.stringify({
    schema_version: "ATIF-v1.7", steps: [
      { step_id: 1, source: "user", message: "Pick a train." },
      { step_id: 2, source: "agent", message: "The noon train." },
    ],
  }) } });
});

it("reads later task and attempt pages without fetching unreviewed tasks or failed artifacts", async () => {
  const result = await loadExport(scope, undefined, source, signal);
  expect(result).toMatchObject({ tasks: 2, trials: 2, attempts: [{ trial: "success" }] });
  expect(result.issues.map((i) => i.reason)).toEqual(["Task version outside reviewed scope", "Failed or incomplete grade"]);
  expect(api.file).toHaveBeenCalledExactlyOnceWith("success", "travel__1/agent/trajectory.json");
});

it("does not read trials outside the selection or current group jobs", async () => {
  await loadExport(scope, ["other"], source, signal);
  expect(api.runs).not.toHaveBeenCalled();
  api.group.mockResolvedValue({ children: [{ jobId: "job", currentJobId: "replacement" }] });
  const result = await loadExport(scope, [task.id], { kind: "group", id: "11111111-1111-4111-8111-111111111111" }, signal);
  expect(result.trials).toBe(0);
  expect(api.trial).not.toHaveBeenCalled();
});

it("checks evidence again without adding new attempts and refuses lost access", async () => {
  const { attempts } = await loadExport(scope, [task.id], source, signal);
  expect(api.runs).toHaveBeenCalledTimes(2);
  expect(await verifyExport(scope, attempts, source, signal)).toBe(true);
  expect(api.runs).toHaveBeenLastCalledWith([task.id], 1, expect.any(AbortSignal), 0);
  expect(api.trial.mock.calls.map(([id]) => id)).toEqual(["failed", "success", "success"]);
  api.trial.mockResolvedValue({ ...trial, can_analyze: false });
  await expect(verifyExport(scope, attempts, source, signal)).rejects.toThrow(/Unavailable/);
  expect(api.file).toHaveBeenCalledTimes(2);
});

it("keeps missing files and inconsistent grades out of the preview", async () => {
  api.file.mockRejectedValueOnce(new TypeError("internal"));
  expect((await loadExport(scope, [task.id], source, signal)).attempts).toHaveLength(0);
  api.trial.mockResolvedValue({ ...trial, reward: 0 });
  const result = await loadExport(scope, [task.id], source, signal);
  expect(result.issues.at(-1)?.reason).toBe("Inconsistent reward");
  expect(api.file).toHaveBeenCalledTimes(1);
});

it.each(["scoresUpdating", "scoresStale"])("invalidates a download when %s changes but the trial grade does not", async (flag) => {
  const { attempts } = await loadExport(scope, [task.id], source, signal);
  api.runs.mockResolvedValue(new Map([[task.id, { items: [], [flag]: true }]]));
  await expect(verifyExport(scope, attempts, source, signal)).rejects.toThrow(/Grades/);
});

it("reports progress as each trial finishes, including failed attempts", async () => {
  const report = vi.fn();
  await loadExport(scope, [task.id], source, signal, report);
  expect(report.mock.calls).toEqual([[1], [2]]);
});
