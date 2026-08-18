import { expect, test } from "@playwright/test";

/**
 * The core path: open a task, start a run, read the transcript, read the grade.
 *
 * One caveat stated plainly, because a test that implies more than it proves
 * is worse than no test. "Start a run" is a *UI* seam today: the Run button in
 * `workbench.tsx` selects the newest existing trial and reveals the run pane
 * (its own comment says it stands in for `POST /tasks/{id}/trials`). No agent
 * executes, because `src/data/client.ts` issues no HTTP at all. What this
 * suite proves is the front end's whole path -- routing, lazy module chunks,
 * the host's projection and capability gating, and what a reviewer sees -- on
 * fixture data. It proves nothing about the API.
 */

const TASK = "q3-ledger-reconcile";

test("open a task, start a run, see the transcript and the grade", async ({ page }) => {
  await page.goto("/tasks");

  // 1. the index
  await expect(page.getByText("5 bundles")).toBeVisible();
  await expect(page.getByRole("link", { name: new RegExp(TASK) })).toBeVisible();

  // 2. the workbench, before any run
  await page.getByRole("link", { name: new RegExp(TASK) }).click();
  await expect(page).toHaveURL(/\/tasks\/tsk_q3_ledger_reconcile$/);
  await expect(page.getByText("No run yet")).toBeVisible();

  // The authoring pane is modules, lazily loaded, projected by the host.
  await expect(
    page.getByText("Reconciled balance ties to the bank statement to the cent"),
  ).toBeVisible();

  // 3. start a run
  await page.getByRole("button", { name: "▸ Run agent" }).click();

  // 4. the transcript renders
  await expect(page.getByRole("tab", { name: "Transcript" })).toBeVisible();
  await expect(page.getByText("environment ready")).toBeVisible();
  await expect(page.getByText("final answer")).toBeVisible();
  await expect(page.getByText("anthropic/claude-sonnet-4-5").first()).toBeVisible();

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
