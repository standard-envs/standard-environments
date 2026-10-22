import { describe, expect, it, vi } from "vitest";

const redirect = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ redirect }));

import TaskInspectPage from "./page";

const TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";

describe("the old inspect route", () => {
  it("sends a cited file to the task page's Files section", async () => {
    await TaskInspectPage({ params: Promise.resolve({ id: TASK_ID }), searchParams: Promise.resolve({ file: "a/b.md" }) });

    expect(redirect).toHaveBeenCalledWith(`/tasks/${TASK_ID}?view=files&file=a%2Fb.md`);
  });

  it("sends a bare link to the task page's Files section", async () => {
    await TaskInspectPage({ params: Promise.resolve({ id: TASK_ID }), searchParams: Promise.resolve({}) });

    expect(redirect).toHaveBeenLastCalledWith(`/tasks/${TASK_ID}?view=files`);
  });
});
