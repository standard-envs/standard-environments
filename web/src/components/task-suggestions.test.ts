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

it("finds this task's own report when two task names share a slug", () => {
  const files = [
    file("SUMMARY.md"),
    file("sections/tool_api_use/tasks/gws-email-triage-extra.md"),
    file("sections/tool_api_use/tasks/gws-email-triage.md"),
    file("sections/tool_api_use/tasks/gws-email-triage-0a1b2c3d.md"),
  ];

  // The plugin keeps the plain slug for the first task and suffixes the next with its id.
  expect(taskReportPath(files, "gws-email-triage", "0a1b2c3d-1111-4222-8333-944445555666")).toBe(
    "sections/tool_api_use/tasks/gws-email-triage-0a1b2c3d.md",
  );
  expect(taskReportPath(files, "gws-email-triage", "ffffeeee-1111-4222-8333-944445555666")).toBe(
    "sections/tool_api_use/tasks/gws-email-triage.md",
  );
  expect(taskReportPath([file("SUMMARY.md")], "gws-email-triage", "0a1b2c3d")).toBeNull();
});
