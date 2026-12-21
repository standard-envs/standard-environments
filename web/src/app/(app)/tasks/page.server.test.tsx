import { expect, it, vi } from "vitest";

import TasksPage from "./page";

vi.mock("./tasks-surface", () => ({ TasksSurface: () => null }));

it.each([
  [{}, "benchmarks", undefined],
  [{ section: "benchmarks", tab: "shared" }, "benchmarks", "shared"],
  [{ section: "tasks" }, "tasks", undefined],
  [{ section: "evals" }, "evals", undefined],
  [{ section: "workflows" }, "workflows", undefined],
  [{ section: "unknown", tab: "organization" }, "benchmarks", "organization"],
] as const)("resolves searchParams=%j to section=%s tab=%j", async (params, section, tab) => {
  const page = await TasksPage({ searchParams: Promise.resolve(params) });
  expect(page.props).toMatchObject({ section, tab });
});
