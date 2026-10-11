import { expect, it } from "vitest";

import { taskReportPath, taskSlug } from "./task-suggestions";

/** A manifest file entry at *path*. */
function file(path: string) {
  return { path, directory: false, sizeBytes: 10, digest: null, mode: null };
}

it("slugs a task name the way the plugin names its report", () => {
  expect(taskSlug("gws email/triage v2")).toBe("gws-email-triage-v2");
  expect(taskSlug("..odd..")).toBe("odd");
  expect(taskSlug("///")).toBe("unnamed");
});

it("finds the task's report, also under a clash suffix, and not a longer name", () => {
  const files = [
    file("SUMMARY.md"),
    file("sections/tool_api_use/tasks/gws-email-triage-extra.md"),
    file("sections/tool_api_use/tasks/gws-email-triage-0a1b2c3d.md"),
  ];

  expect(taskReportPath(files, "gws-email-triage")).toBe(
    "sections/tool_api_use/tasks/gws-email-triage-0a1b2c3d.md",
  );
  expect(taskReportPath([file("SUMMARY.md")], "gws-email-triage")).toBeNull();
});
