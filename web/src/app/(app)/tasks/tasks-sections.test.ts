import { describe, expect, it } from "vitest";

import {
  BENCHMARK_SUBTABS,
  CORE_TASKS_SECTIONS,
  benchmarksTabFrom,
  composeTasksSections,
  DEFAULT_BENCHMARKS_TAB,
  DEFAULT_TASKS_SECTION,
  DEFAULT_TASKS_TAB,
  TASKS_SECTIONS,
  TASKS_SUBTABS,
  tasksSectionFrom,
  tasksSectionHref,
  tasksTabFrom,
  tasksTabHref,
  verifyTasksSectionBodies,
  type TasksSectionMeta,
} from "./tasks-sections";

describe("tasks sections", () => {
  it("resolves every registered section from the URL and falls back to benchmarks", () => {
    for (const section of TASKS_SECTIONS) {
      expect(tasksSectionFrom(section.id)).toBe(section.id);
    }
    expect(tasksSectionFrom("eval-planner")).toBe("eval-planner");
    expect(tasksSectionFrom("refinement-sessions")).toBe("refinements");
    expect(tasksSectionFrom(undefined)).toBe(DEFAULT_TASKS_SECTION);
    expect(tasksSectionFrom("unknown")).toBe("benchmarks");
  });

  it("places the Eval library and EDD core sections directly after Evals with their target hrefs", () => {
    expect(CORE_TASKS_SECTIONS.map((section) => section.id)).toEqual([
      "benchmarks",
      "tasks",
      "evals",
      "eval-library",
      "edd",
      "eval-planner",
      "workflows",
      "refinements",
    ]);
    expect(CORE_TASKS_SECTIONS.find((section) => section.id === "eval-library")?.label).toBe("Eval library");
    expect(tasksSectionFrom("eval-library")).toBe("eval-library");
    expect(tasksSectionHref("eval-library")).toBe("/tasks?section=eval-library");
    expect(CORE_TASKS_SECTIONS.find((section) => section.id === "edd")?.label).toBe("EDD");
    expect(tasksSectionFrom("edd")).toBe("edd");
    expect(tasksSectionHref("edd")).toBe("/tasks?section=edd");
    expect(tasksSectionHref("eval-planner")).toBe("/tasks?section=eval-planner");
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
    expect(tasksSectionHref("refinements")).toBe("/tasks?section=refinements");
    expect(tasksSectionHref("refinements", "shared")).toBe("/tasks?section=refinements");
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

  it("keeps core sections first, appends extra sections after core, and rejects duplicates", () => {
    expect(TASKS_SECTIONS.slice(0, CORE_TASKS_SECTIONS.length)).toEqual(CORE_TASKS_SECTIONS);

    const extra = [
      { id: "probe", label: "Probe" },
      { id: "restricted", label: "Restricted", audience: "owner" },
    ] as const;
    const composed = composeTasksSections(extra);
    expect(composed).toEqual([...CORE_TASKS_SECTIONS, ...extra]);
    expect(tasksSectionHref("probe" as never, "tab-1")).toBe("/tasks?section=probe&tab=tab-1");
    expect(tasksTabHref("/tasks", "docs=tasks&section=probe", "probe" as never, "sub-x")).toBe(
      "/tasks?docs=tasks&section=probe&tab=sub-x",
    );

    const coreCollision: readonly TasksSectionMeta[] = [{ id: "tasks", label: "Shadow tasks" }];
    expect(() => composeTasksSections(coreCollision)).toThrow("Duplicate tasks section id: tasks");

    const extraDuplicate: readonly TasksSectionMeta[] = [
      { id: "dup", label: "First" },
      { id: "dup", label: "Second" },
    ];
    expect(() => composeTasksSections(extraDuplicate)).toThrow("Duplicate tasks section id: dup");
  });

  it("verifies extension section bodies and rejects missing, orphan, or core-colliding bodies", () => {
    const composed = composeTasksSections([{ id: "probe", label: "Probe" }] as const);
    expect(() => verifyTasksSectionBodies(CORE_TASKS_SECTIONS, {})).not.toThrow();
    expect(() => verifyTasksSectionBodies(composed, { probe: () => null })).not.toThrow();

    expect(() => verifyTasksSectionBodies(composed, {})).toThrow("Missing tasks section body: probe");
    expect(() => verifyTasksSectionBodies(composed, { probe: undefined })).toThrow(
      "Missing tasks section body: probe",
    );
    expect(() => verifyTasksSectionBodies(CORE_TASKS_SECTIONS, { orphan: () => null })).toThrow(
      "Unexpected tasks section body: orphan",
    );
    expect(() => verifyTasksSectionBodies(CORE_TASKS_SECTIONS, { tasks: () => null })).toThrow(
      "Unexpected tasks section body: tasks",
    );
  });
});
