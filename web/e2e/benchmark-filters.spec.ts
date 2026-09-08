import { expect, test } from "@playwright/test";

test("benchmark discovery filters, task opt-in, and browser history", async ({ page }) => {
  const requests: URLSearchParams[] = [];
  await page.route("**/datasets?*", async (route) => {
    const params = new URL(route.request().url()).searchParams;
    requests.push(params);
    await route.fulfill({ json: {
      items: [{ dataset_id: "health", org: "tests", name: "health", version: "1",
        task_count: 500, scored_run_count: 2, matching_task_count: params.has("domain") ? 12 : null,
        license_expression: null, source_revision_value: null,
        description: "Clinical conversations", source_published_at: null }],
      total: 1, limit: 500, offset: 0, order_digest: "a".repeat(64), filtering_supported: true,
    } });
  });
  await page.route("**/datasets/facets?*", (route) => route.fulfill({ json: {
    domains: [{ value: "Finance", benchmark_count: 1 }, { value: "Health", benchmark_count: 1 }],
    categories: [{ value: "Research", benchmark_count: 1 }],
  } }));
  await page.goto("/benchmarks");
  const search = page.getByRole("searchbox", { name: "Search benchmarks" });
  await search.fill("health");
  await expect(page).toHaveURL(/q=health/);
  await expect(search).toBeFocused();
  expect(requests.at(-1)?.get("search_tasks")).toBeNull();
  const domain = page.getByRole("combobox", { name: "Domain" });
  await domain.fill("hea");
  await domain.press("Enter");
  await expect(page).toHaveURL(/domain=Health/);
  await expect(page.getByText("12 matching tasks · 500 tasks total")).toBeVisible();
  await page.getByRole("checkbox", { name: /Search within tasks/ }).check();
  await expect(page).toHaveURL(/search_tasks=true/);
  await page.reload();
  await expect(search).toHaveValue("health");
  await expect(domain).toHaveValue("Health");
  await expect(page.getByRole("checkbox", { name: /Search within tasks/ })).toBeChecked();
  await page.getByRole("button", { name: "Clear filters" }).click();
  await expect(page).toHaveURL(/\/benchmarks$/);
  await page.goBack();
  await expect(domain).toHaveValue("Health");
  await expect(search).toHaveValue("health");
  await page.goForward();
  await expect(search).toHaveValue("");
  await page.screenshot({ path: "test-results/benchmark-filters.png", fullPage: true });
});
