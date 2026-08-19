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
  await page.route("http://localhost:8000/tasks/**", async (route) => {
    const request = route.request();
    await route.fulfill({
      status: 200,
      headers: {
        "access-control-allow-origin": request.headers().origin ?? "*",
        "content-type": "application/json",
      },
      body: JSON.stringify({
        task_id: "a3f9c1d8-4be2-477c-9a1c-3d5e7f9a1b3c",
      }),
    });
  });
  await page.route("http://localhost:8000/trials/**", async (route) => {
    const request = route.request();
    await route.fulfill({
      status: 200,
      headers: {
        "access-control-allow-origin": request.headers().origin ?? "*",
        "content-type": "application/json",
      },
      body: JSON.stringify({
        trial_id: "36af7554-ad7d-4141-b9bb-d31b12933aa0",
        task_id: "11111111-1111-4111-8111-111111111111",
        agent_name: "codex",
        model_name: "gpt-5.2",
        exception_type: null,
        started_at: "2026-08-19T10:00:00Z",
        finished_at: "2026-08-19T10:01:00Z",
        cost_usd: 0.42,
        rewards: [
          { dimension: "reward", value: 1, status: "scored", error: null },
        ],
      }),
    });
  });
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
  await expect(page.getByText("No steps recorded for this trial.")).toBeVisible();
  await expect(page.getByText("gpt-5.2").first()).toBeVisible();
  await expect(page.getByText("environment ready")).toHaveCount(0);
  await expect(page.getByText("anthropic/claude-sonnet-4-5")).toHaveCount(0);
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

  // The paid run association survives a full browser reload. Switching
  // principals must neither display it nor probe its id as the other user.
  await page.reload();
  await expect(page.getByRole("tab", { name: "Transcript" })).toBeVisible();
  await expect(page.getByText("gpt-5.2").first()).toBeVisible();
  expect(apiRequests.at(-1)).toEqual({
    method: "GET",
    body: null,
    devUser: "dev-contributor",
  });
  const requestCountBeforeSwitch = apiRequests.length;
  await page.getByRole("button", { name: "lab", exact: true }).click();
  await expect(page.getByText("No run selected")).toBeVisible();
  expect(apiRequests).toHaveLength(requestCountBeforeSwitch);
  await page.getByRole("button", { name: "contributor", exact: true }).click();
  await expect(page.getByRole("tab", { name: "Transcript" })).toBeVisible();

  // 5. the grade
  await page.getByRole("tab", { name: "Grades" }).click();
  await expect(page.getByText("1.00", { exact: true }).first()).toBeVisible();
  await expect(
    page.getByText("No per-criterion grades recorded", { exact: false }),
  ).toBeVisible();
  await expect(page.getByText("0.75", { exact: true })).toHaveCount(0);

  // Nothing in the path fell back to a host error card.
  await expect(page.getByText("Unsatisfied data requirement")).toHaveCount(0);
  await expect(page.getByText("Unknown module")).toHaveCount(0);

  // Review preserves the API association and never pairs the real trial with
  // the fixture Q3 rubric.
  await page.goto("/trials/36af7554-ad7d-4141-b9bb-d31b12933aa0");
  await expect(page.getByText("Authoritative task rubric is unavailable in this client.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Open task ↗" })).toBeVisible();
  await page.getByRole("button", { name: "Open task ↗" }).click();
  await expect(page).toHaveURL(/\/tasks\/11111111-1111-4111-8111-111111111111$/);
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

test("simultaneous tabs converge on the server-authoritative active job", async ({ context }) => {
  const taskId = "a3f9c1d8-4be2-477c-9a1c-3d5e7f9a1b3c";
  const jobId = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
  let posts = 0;
  let releasePosts!: () => void;
  const postBarrier = new Promise<void>((resolve) => {
    releasePosts = resolve;
  });

  await context.route("http://localhost:8000/tasks/**", async (route) => {
    await route.fulfill({
      status: 200,
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ task_id: taskId }),
    });
  });
  await context.route("http://localhost:8000/jobs**", async (route) => {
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
    if (request.method() === "POST") {
      posts += 1;
      if (posts === 2) releasePosts();
      await postBarrier;
    }
    await route.fulfill({
      status: request.method() === "POST" ? 202 : 200,
      headers: cors,
      body: JSON.stringify({
        job_id: jobId,
        task_id: taskId,
        kind: "harbor_run",
        status: "pending",
        estimated_usd: 1.5,
        trial_ids: [],
      }),
    });
  });

  const first = await context.newPage();
  const second = await context.newPage();
  await Promise.all([first.goto(`/tasks/${taskId}`), second.goto(`/tasks/${taskId}`)]);
  const firstClick = first.getByRole("button", { name: "▸ Run", exact: true }).last().click();
  const secondClick = second.getByRole("button", { name: "▸ Run", exact: true }).last().click();
  await expect.poll(() => posts).toBe(2);
  await Promise.all([firstClick, secondClick]);

  await expect
    .poll(async () =>
      first.evaluate(
        (id) => Object.values(localStorage).some((value) => value.includes(id)),
        jobId,
      ),
    )
    .toBe(true);
  await expect
    .poll(async () =>
      second.evaluate(
        (id) => Object.values(localStorage).some((value) => value.includes(id)),
        jobId,
      ),
    )
    .toBe(true);
});
