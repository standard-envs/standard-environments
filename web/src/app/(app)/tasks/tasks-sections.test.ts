import { describe, expect, it } from "vitest";

import {
  BENCHMARK_SUBTABS,
  benchmarksTabFrom,
  DEFAULT_BENCHMARKS_TAB,
  DEFAULT_TASKS_SECTION,
  DEFAULT_TASKS_TAB,
  TASKS_SECTIONS,
  TASKS_SUBTABS,
  tasksSectionFrom,
  tasksSectionHref,
  tasksTabFrom,
  tasksTabHref,
} from "./tasks-sections";

describe("tasks sections", () => {
  it("resolves every registered section from the URL and falls back to benchmarks", () => {
    for (const section of TASKS_SECTIONS) {
      expect(tasksSectionFrom(section.id)).toBe(section.id);
    }
    expect(tasksSectionFrom(undefined)).toBe(DEFAULT_TASKS_SECTION);
    expect(tasksSectionFrom("unknown")).toBe("benchmarks");
  });

  it("resolves every registered benchmarks sub-tab and falls back to mine", () => {
    for (const tab of BENCHMARK_SUBTABS) {
      expect(benchmarksTabFrom(tab.id)).toBe(tab.id);
    }
    expect(benchmarksTabFrom(undefined)).toBe(DEFAULT_BENCHMARKS_TAB);
    expect(benchmarksTabFrom("unknown")).toBe("mine");
  });

  it("resolves every registered tasks sub-tab and falls back to tasks", () => {
    for (const tab of TASKS_SUBTABS) {
      expect(tasksTabFrom(tab.id)).toBe(tab.id);
    }
    expect(tasksTabFrom(undefined)).toBe(DEFAULT_TASKS_TAB);
    expect(tasksTabFrom("unknown")).toBe("tasks");
  });

  it("builds canonical section and tab hrefs while omitting defaults", () => {
    expect(tasksSectionHref("benchmarks")).toBe("/tasks");
    expect(tasksSectionHref("benchmarks", "mine")).toBe("/tasks");
    expect(tasksSectionHref("benchmarks", "shared")).toBe("/tasks?tab=shared");
    expect(tasksSectionHref("benchmarks", "organization")).toBe("/tasks?tab=organization");
    expect(tasksSectionHref("benchmarks", "invalid")).toBe("/tasks");
    expect(tasksSectionHref("tasks")).toBe("/tasks?section=tasks");
    expect(tasksSectionHref("tasks", "tasks")).toBe("/tasks?section=tasks");
    expect(tasksSectionHref("tasks", "drafts")).toBe("/tasks?section=tasks&tab=drafts");
    expect(tasksSectionHref("tasks", "forks")).toBe("/tasks?section=tasks&tab=forks");
    expect(tasksSectionHref("tasks", "organization")).toBe("/tasks?section=tasks&tab=organization");
    expect(tasksSectionHref("tasks", "shared")).toBe("/tasks?section=tasks");
    expect(tasksSectionHref("evals")).toBe("/tasks?section=evals");
    expect(tasksSectionHref("evals", "drafts")).toBe("/tasks?section=evals");
    expect(tasksSectionHref("workflows")).toBe("/tasks?section=workflows");
    expect(tasksSectionHref("workflows", "shared")).toBe("/tasks?section=workflows");
  });

  it("preserves unrelated query parameters when mirroring sub-tab switches in the URL", () => {
    expect(tasksTabHref("/tasks", "docs=tasks&docsBlock=", "benchmarks", "shared")).toBe(
      "/tasks?docs=tasks&docsBlock=&tab=shared",
    );
    expect(tasksTabHref("/tasks", "docs=tasks&tab=shared", "benchmarks", "mine")).toBe(
      "/tasks?docs=tasks",
    );
    expect(tasksTabHref("/tasks", "section=benchmarks&tab=organization", "benchmarks", "mine")).toBe(
      "/tasks",
    );
    expect(tasksTabHref("/tasks", "docs=tasks&tab=shared", "tasks", "forks")).toBe(
      "/tasks?docs=tasks&tab=forks&section=tasks",
    );
    expect(tasksTabHref("/tasks", "docs=tasks&section=tasks&tab=forks", "tasks", "tasks")).toBe(
      "/tasks?docs=tasks&section=tasks",
    );
    expect(tasksTabHref("/tasks", "docs=tasks&tab=shared", "tasks", "mine")).toBe(
      "/tasks?docs=tasks&section=tasks",
    );
    expect(tasksTabHref("/tasks", "docs=tasks&tab=shared", "workflows", "shared")).toBe(
      "/tasks?docs=tasks&section=workflows",
    );
  });
});
