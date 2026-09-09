import { expect, test } from "@playwright/test";

const DATASET_ID = "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11";
const TASK_ID = "a3f9c1d8-4be2-477c-9a1c-3d5e7f9a1b3c";
const TRIAL_ID = "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f";

// Browser wiring at the HTTP boundary; API integration tests prove grade eligibility.
test("benchmark tasks show individual completed grades and retain zero scores", async ({ page }) => {
  const task = {
    task_id: TASK_ID, org: "fixtures", name: "graded-task", version: 1,
    digest: `sha256:${"a".repeat(64)}`, archive_digest: null,
    state: "accepted", provenance: "benchmark_reference", visibility: "benchmark",
    contributor_id: "dev-contributor", forked_from_digest: null,
    title: "Completed grade example", summary: null, domain: null, category: null,
    difficulty: null, tags: [], profile_version: null, task_format_version: null,
    has_structured_prompt: false, has_golden_trajectory: false, app_slugs: [],
    created_at: "2026-09-07T10:00:00Z", superseded_by_task_id: null,
  };
  const requestedGrades: string[] = [];
  await page.route("**/api/ge/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.startsWith("/api/ge") ? url.pathname.slice("/api/ge".length) : url.pathname;
    const headers = {
      "access-control-allow-origin": request.headers().origin ?? "*",
      "access-control-allow-headers": "content-type,x-dev-user",
      "access-control-allow-methods": "GET,OPTIONS",
      "content-type": "application/json",
    };
    if (request.method() === "OPTIONS") {
      await route.fulfill({ status: 204, headers });
      return;
    }
    let body: unknown;
    if (path === `/datasets/${DATASET_ID}`) {
      body = {
        dataset_id: DATASET_ID, org: "fixtures", name: "Grade examples", version: "1",
        task_count: 1, scored_run_count: 2, description: null,
        license_expression: "MIT", source_revision_value: "fixture",
        source_published_at: null, source_upstream: "fixture", source_revision_kind: "tag",
        source_digest: null, converter_name: "fixture", converter_version: "1",
        harbor_version: "1", license_source: null, notices: [], created_at: "2026-09-07T10:00:00Z",
      };
    } else if (path === "/tasks/facets") {
      body = { field: url.searchParams.get("field"), values: [], total: 1 };
    } else if (path === "/tasks") {
      body = { items: [task], total: 1, limit: 50, offset: 0 };
    } else if (path === `/datasets/${DATASET_ID}/tasks`) {
      body = { items: [{ task, run_count: 2 }], total: 1, limit: 200, offset: 0 };
    } else if (path === "/runs") {
      requestedGrades.push(url.searchParams.get("graded_only") ?? "");
      body = {
        items: [1, 0].map((reward, index) => ({
          job_id: `4990fc52-2a51-4a02-9a8a-0b4f4f3e2c1${index}`,
          task_id: TASK_ID, task_name: task.name, task_org: task.org,
          agents: ["codex"], models: ["gpt-6-astra"], status: "succeeded",
          best_reward: reward, cost_usd: index === 0 ? 1.25 : null,
          submitted_at: "2026-09-07T10:00:00Z", trial_ids: [TRIAL_ID],
        })), total: 2, limit: 20, offset: 0,
      };
    } else {
      await route.fulfill({ status: 404, headers, body: "{}" });
      return;
    }
    await route.fulfill({ status: 200, headers, body: JSON.stringify(body) });
  });
  await page.goto(`/benchmarks/${DATASET_ID}`);
  await page.getByRole("button", { name: "2 graded runs" }).click();
  const table = page.getByRole("table", { name: "Completed graded runs", exact: true });
  await expect(table.getByRole("row")).toHaveCount(3);
  await expect(table.getByText("0.00", { exact: true })).toBeVisible();
  await expect(table.getByText("1.00", { exact: true })).toBeVisible();
  await expect(table.getByText("$1.25", { exact: true })).toBeVisible();
  await expect(table.getByRole("link", { name: "View run" }).first()).toHaveAttribute("href", `/trials/${TRIAL_ID}`);
  await expect(page.getByText("recent activity", { exact: true })).toHaveCount(0);
  await expect(page.getByText("leaderboard", { exact: true })).toHaveCount(0);
  expect(requestedGrades).toEqual(["true"]);
  await page.screenshot({ path: "test-results/benchmark-graded-results.png", fullPage: true });
});
