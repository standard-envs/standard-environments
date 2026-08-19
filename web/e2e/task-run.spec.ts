import { expect, test } from "@playwright/test";

/**
 * The core path: open a task, launch a platform job, read transcript and grade.
 *
 * One caveat stated plainly, because a test that implies more than it proves
 * is worse than no test. The browser really issues POST /jobs and polls
 * GET /jobs/{id}, but Playwright intercepts that API boundary and returns a
 * finished job. This proves the web integration, not Harbor execution; the
 * Python acceptance suite owns API-to-worker-to-runner behavior.
 */

const TASK = "q3-ledger-reconcile";

test("open a task, start a run, see the transcript and the grade", async ({ page }) => {
  const apiRequests: Array<{ method: string; body: unknown; devUser: string | undefined }> = [];
  await page.route("http://localhost:8000/jobs**", async (route) => {
    const request = route.request();
    const cors = {
      "access-control-allow-origin": request.headers().origin ?? "*",
      "access-control-allow-headers": "content-type,x-dev-user",
      "access-control-allow-methods": "GET,POST,OPTIONS",
      "content-type": "application/json",
    };
    if (request.method() === "OPTIONS") {
      await route.fulfill({ status: 204, headers: cors });
      return;
    }
    apiRequests.push({
      method: request.method(),
      body: request.postDataJSON() ?? null,
      devUser: request.headers()["x-dev-user"],
    });
    const succeeded = request.method() === "GET";
    await route.fulfill({
      status: succeeded ? 200 : 202,
      headers: cors,
      body: JSON.stringify({
        job_id: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
        kind: "harbor_run",
        status: succeeded ? "succeeded" : "pending",
        estimated_usd: 1.5,
        trial_ids: succeeded ? ["36af7554-ad7d-4141-b9bb-d31b12933aa0"] : [],
      }),
    });
  });

  await page.goto("/tasks");

  // 1. the index
  await expect(page.getByText("5 bundles")).toBeVisible();
  await expect(page.getByRole("link", { name: new RegExp(TASK) })).toBeVisible();

  // 2. the workbench, before any run
  await page.getByRole("link", { name: new RegExp(TASK) }).click();
  await expect(page).toHaveURL(
    /\/tasks\/a3f9c1d8-4be2-477c-9a1c-3d5e7f9a1b3c$/,
  );
  await expect(page.getByText("No run selected")).toBeVisible();

  // The authoring pane is modules, lazily loaded, projected by the host.
  await expect(
    page.getByText("Reconciled balance ties to the bank statement to the cent"),
  ).toBeVisible();

  // 3. launch the selected agent through the real HTTP client seam
  await page.getByRole("button", { name: "▸ Run", exact: true }).last().click();

  // 4. the transcript renders
  await expect(page.getByRole("tab", { name: "Transcript" })).toBeVisible();
  await expect(page.getByText("environment ready")).toBeVisible();
  await expect(page.getByText("final answer")).toBeVisible();
  await expect(page.getByText("anthropic/claude-sonnet-4-5").first()).toBeVisible();
  expect(apiRequests).toEqual([
    {
      method: "POST",
      body: {
        task_id: "a3f9c1d8-4be2-477c-9a1c-3d5e7f9a1b3c",
        agents: ["claude-code"],
      },
      devUser: "dev-contributor",
    },
    { method: "GET", body: null, devUser: "dev-contributor" },
  ]);

  // A tool payload expands in place.
  await page.getByText("query_ledger").click();
  await expect(page.getByText("142 rows · 8 accounts", { exact: false })).toBeVisible();

  // 5. the grade
  await page.getByRole("tab", { name: "Grades" }).click();
  await expect(page.getByText("0.75", { exact: true }).first()).toBeVisible();
  // The panel header states the aggregation and the pass count for the run.
  await expect(page.getByText("4 of 5 criteria")).toBeVisible();
  await expect(
    page.getByText("3 rows have a blank `status`", { exact: false }),
  ).toBeVisible();

  // Nothing in the path fell back to a host error card.
  await expect(page.getByText("Unsatisfied data requirement")).toHaveCount(0);
  await expect(page.getByText("Unknown module")).toHaveCount(0);
});

test("a read-only identity loses the write affordances", async ({ page }) => {
  await page.goto("/tasks");

  await expect(page.getByText("Read-only identity")).toHaveCount(0);

  // The dev identity switcher (SPEC D2) flips capabilities live.
  await page.getByRole("button", { name: "lab", exact: true }).click();
  await expect(page.getByText("Read-only identity")).toBeVisible();

  await page.getByRole("link", { name: new RegExp(TASK) }).click();
  await expect(page.getByRole("button", { name: "Submit" })).toBeDisabled();

  // And it survives a reload: the identity lives in localStorage.
  await page.reload();
  await expect(page.getByRole("button", { name: "Submit" })).toBeDisabled();
});
