import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as api from "@/data/skill2env-client";
import * as benchmarks from "@/data/custom-benchmarks-client";
import { Skill2EnvTaskHistory } from "./skill2env-task-history";

/** Renders owner history with independent query state and no automatic retries. */
function renderHistory() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  return render(
    <QueryClientProvider client={client}>
      <Skill2EnvTaskHistory taskId="current" userId="owner" />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.spyOn(benchmarks, "fetchCustomBenchmarks").mockResolvedValue([]);
  vi.spyOn(api, "fetchSkillSharingRequests").mockResolvedValue([]);
  vi.spyOn(api, "fetchSkillTaskHistory").mockResolvedValue({
    versions: [
      { task_id: "old", digest: "old-digest", version: 1, current: false },
      { task_id: "current", digest: "new-digest", version: 2, current: true },
    ],
    runs: [
      {
        job_id: "old-run",
        task_id: "old",
        status: "succeeded",
        earlier_task_version: true,
        created_at: "2026-10-01T12:00:00Z",
      },
      {
        job_id: "active-run",
        task_id: "current",
        status: "running",
        earlier_task_version: false,
        created_at: "2026-10-01T13:00:00Z",
      },
    ],
  });
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("Skill2Env task history", () => {
  it("keeps earlier version runs visible and protects active runs from selection", async () => {
    const user = userEvent.setup();
    renderHistory();
    await user.click(
      await screen.findByText("Skill2Env portfolio and run history"),
    );
    expect(screen.getByRole("link", { name: "Version 1" })).toHaveAttribute(
      "href",
      "/tasks/old",
    );
    expect(
      screen.getByRole("link", { name: "Version 1" }).closest("li"),
    ).toHaveTextContent("Earlier task version");
    expect(screen.getAllByRole("checkbox")[0].closest("li")).toHaveTextContent(
      "Earlier task version",
    );
    expect(screen.getAllByRole("checkbox")[1]).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Preview selected run deletion" }),
    ).toBeDisabled();
  });

  it("previews exactly the owner's selected terminal run and requires a separate delete confirmation", async () => {
    const preview = vi.spyOn(api, "previewOwnerRunDeletion").mockResolvedValue({
      preview_token: "guarded-token",
      job_ids: ["old-run"],
      expires_at: "2099-10-01T12:00:00Z",
    });
    const remove = vi.spyOn(api, "deleteOwnerRuns").mockResolvedValue({
      purge_id: "purge",
      deleted_job_ids: ["old-run"],
      failed_job_ids: [],
    });
    const user = userEvent.setup();
    renderHistory();
    await user.click(
      await screen.findByText("Skill2Env portfolio and run history"),
    );
    await user.click(screen.getAllByRole("checkbox")[0]);
    await user.click(
      screen.getByRole("button", { name: "Preview selected run deletion" }),
    );
    expect(preview).toHaveBeenCalledWith(["old-run"]);
    expect(await screen.findByRole("alertdialog")).toHaveTextContent(
      "Delete 1 selected runs and their results, traces, and artifacts?",
    );
    expect(remove).not.toHaveBeenCalled();
    await user.click(
      screen.getByRole("button", { name: "Delete selected runs" }),
    );
    expect(remove).toHaveBeenCalledWith("guarded-token");
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Deleted 1 selected runs.",
    );
    expect(screen.getByText("Skill2Env portfolio and run history").closest("details")).toHaveAttribute("open");
  });

  it("revalidates the displayed exact version without changing history", async () => {
    const generation: api.SkillGeneration = {
        generation_id: "validation", job_id: "validation-job", status: "pending", stage: "queued",
        source: { source_id: "source", source_kind: "upload", source_url: null, source_revision: null,
          skill_path: "review", name: "review", description: "", license: "unknown",
          manifest_digest: "a".repeat(64), bundle_digest: "b".repeat(64), file_count: 1, size_bytes: 10 },
        options: { model: "gpt-5.6-sol", reasoning_effort: "high", max_tasks_per_skill: 1 },
        candidates: [], created_at: "2026-10-01T12:00:00Z", updated_at: "2026-10-01T12:00:00Z", error: null,
    };
    const validate = vi.spyOn(api, "revalidateSkillTask").mockResolvedValue(generation);
    vi.spyOn(api, "fetchSkillGeneration").mockResolvedValue({
      ...generation, status: "succeeded", stage: "completed",
    });
    const user = userEvent.setup();
    renderHistory();
    await user.click(
      await screen.findByText("Skill2Env portfolio and run history"),
    );
    await user.click(
      screen.getByRole("button", { name: "Revalidate this version" }),
    );
    expect(validate).toHaveBeenCalledWith("current");
    expect(await screen.findByText("Validation queued for this task version.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Version 1" })).toBeVisible();
  });
});
