import { expect, test } from "@playwright/test";

/**
 * The browser owns the report interaction; the Python acceptance tests own
 * selecting the latest durable analyze trial and projecting its evidence.
 * Intercepting the HTTP boundary makes the completed-report state repeatable
 * without fabricating a row in a developer's database.
 */

const TASK_ID = "d720b1c4-c701-4f75-8422-978ac2231974";
const CHECK_JOB_ID = "c579388d-50fd-4807-a500-fe1fc6c94f56";
const CHECK_TRIAL_ID = "8ed21fd9-34f9-46c7-95ce-c9cdaaf551a3";
const DIGEST = `sha256:${"d".repeat(64)}`;

function corsHeaders(origin: string | undefined) {
  return {
    "access-control-allow-origin": origin ?? "*",
    "access-control-allow-headers": "content-type,x-dev-user",
    "access-control-allow-methods": "GET,POST,PUT,PATCH,DELETE,OPTIONS",
    "content-type": "application/json",
  };
}

test("opens the retained Harbor analyze report from the completed gate rung", async ({
  page,
}) => {
  await page.route("**/api/ge/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.startsWith("/api/ge") ? url.pathname.slice("/api/ge".length) : url.pathname;
    const headers = corsHeaders(request.headers().origin);
    if (request.method() === "OPTIONS") {
      await route.fulfill({ status: 204, headers });
      return;
    }

    let status = 200;
    let body: unknown;
    if (path === `/tasks/${TASK_ID}/workspace`) {
      body = {
        task: {
          task_id: TASK_ID,
          org: "quality-lab",
          name: "completed-analyze",
          version: 1,
          digest: DIGEST,
          state: "validated",
          provenance: "contributed",
          contributor_id: "dev-contributor",
          title: "Completed analyze evidence",
          domain: "quality",
          task_format_version: "0.21.0",
          profile_version: "0.21.0",
          app_slugs: ["filesystem"],
          created_at: "2026-08-28T12:00:00Z",
          validity_gate: null,
        },
        validity_gate: {
          nop_reward: 0,
          oracle_reward: 1,
          nop_exceptions: 0,
          oracle_exceptions: 0,
          gate_error: null,
          canary_present: true,
          schema_valid: true,
          quality_check_passed: false,
          checked_at: "2026-08-28T12:05:00Z",
          passed: false,
          outcome: "checks_failed",
          rungs: [
            { rung: "nop", status: "pass", job_id: null, trial_id: null },
            { rung: "oracle", status: "pass", job_id: null, trial_id: null },
            {
              rung: "check",
              status: "fail",
              job_id: CHECK_JOB_ID,
              trial_id: CHECK_TRIAL_ID,
            },
          ],
          quality_report: {
            trial_id: CHECK_TRIAL_ID,
            agent: "harbor-analyze",
            model: "quality-checker-v1",
            criteria: [
              {
                id: "task_is_self_contained",
                outcome: "pass",
                explanation: "All required inputs are present in the bundle.",
              },
              {
                id: "reference_answer_is_valid",
                outcome: "not_applicable",
                explanation: null,
              },
            ],
          },
        },
        instruction: "Inspect the supplied task bundle.",
        criteria: { aggregation: "all_pass", criteria: [] },
        can_edit: true,
      };
    } else if (path === `/tasks/${TASK_ID}`) {
      body = { task_id: TASK_ID };
    } else if (path === "/trials") {
      body = { items: [], total: 0, limit: 50, offset: 0 };
    } else if (path === "/agents") {
      body = { items: [], total: 0, limit: 50, offset: 0 };
    } else if (path === "/judges/models") {
      body = { sources: [] };
    } else if (path === "/settings/credentials") {
      body = [];
    } else if (path === "/jobs/active") {
      status = 404;
      body = { detail: "No active job" };
    } else {
      status = 404;
      body = { detail: `Unhandled browser fixture: ${path}` };
    }

    await route.fulfill({ status, headers, body: JSON.stringify(body) });
  });

  await page.goto(`/tasks/${TASK_ID}`);

  await expect(page.getByText("completed-analyze", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "View task quality report" }).click();

  const report = page.getByRole("dialog", { name: "Task quality report" });
  await expect(report).toBeVisible();
  await expect(report).toContainText("harbor-analyze · quality-checker-v1");
  await expect(report).toContainText("task_is_self_contained");
  await expect(report).toContainText("All required inputs are present");
  await expect(report).toContainText("reference_answer_is_valid");
  await expect(report).toContainText("No explanation retained.");
});
