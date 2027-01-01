import { expect, it, vi } from "vitest";

import TasksPage from "./page";

const redirect = vi.hoisted(() => vi.fn((url: string) => {
  throw new Error(`NEXT_REDIRECT:${url}`);
}));
vi.mock("next/navigation", () => ({ redirect }));
vi.mock("./tasks-surface", () => ({ TasksSurface: () => null }));

it.each([
  [{}, "benchmarks", undefined],
  [{ section: "benchmarks", tab: "shared" }, "benchmarks", "shared"],
  [{ section: "tasks" }, "tasks", undefined],
  [{ section: "evals" }, "evals", undefined],
  [{ section: "eval-library" }, "eval-library", undefined],
  [{ section: "edd" }, "edd", undefined],
  [{ section: "eval-planner" }, "eval-planner", undefined],
  [{ section: "workflows" }, "workflows", undefined],
  [{ section: "refinements" }, "refinements", undefined],
  [{ section: "unknown", tab: "organization" }, "benchmarks", "organization"],
] as const)("resolves searchParams=%j to section=%s tab=%j", async (params, section, tab) => {
  const page = await TasksPage({ searchParams: Promise.resolve(params) });
  expect(page.props).toMatchObject({ section, tab });
});

it("redirects legacy section=refinement-sessions to /tasks?section=refinements", async () => {
  await expect(
    TasksPage({ searchParams: Promise.resolve({ section: "refinement-sessions" }) }),
  ).rejects.toThrow("NEXT_REDIRECT:/tasks?section=refinements");
  expect(redirect).toHaveBeenCalledWith("/tasks?section=refinements");
});
