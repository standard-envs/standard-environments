import { expect, test } from "@playwright/test";

const DATASET_ID = "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11";
const TASK_ID = "a3f9c1d8-4be2-477c-9a1c-3d5e7f9a1b3c";


// Exercises selection in the benchmark launcher without submitting a run.
test("model selection stays explicit while browsing other results", async ({ page }) => {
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
  const models = [
    { id: "inclusionai/ling-3.0-flash-sante:free", name: "inclusionAI: Ling 3.0 Flash Sante (free)" },
    { id: "nvidia/nemotron-3-super:free", name: "NVIDIA: Nemotron 3 Super (free)" },
  ].map(({ id, name }) => ({ provider_model_id: id, harbor_model_name: `openrouter/${id}`,
    display_name: name, context_length: 262144, input_modalities: ["text"], output_modalities: ["text"],
    supported_parameters: ["tools"], price: { input_usd_per_token: "0", output_usd_per_token: "0", request_usd: null,
      image_usd: null, web_search_usd: null, internal_reasoning_usd: null,
      input_cache_read_usd_per_token: null, input_cache_write_usd_per_token: null,
      currency: "USD", token_unit: "token", request_unit: "request", image_unit: "image",
      observed_at: "2026-09-08T16:00:00Z" }, efforts: [], is_free: true, available: true,
  }));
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
    } else if (path === "/agents") {
      body = { items: [{ name: "pi", state: "available", credential_provider: "openrouter",
        credential_kinds: ["api_key"], satisfying_credential_id: "9a9e3327-38ae-451e-a486-cebc7ce60ff5",
        satisfying_credential_source: "byo_api_key", reason: null,
        routing: { classification: "shared-routing", accepted_providers: ["openrouter"],
          credential_channel: "model_connection", evidence_freshness: "fresh",
          routing_mechanism: "resolved_model_connection", model_name_separator: "/",
          source_sha256: "fixture-proof", gateway_blocker: null, gateway_smoke_proven: false,
          gateway_smoke_model: null, evidence_error: null },
        model_catalog: { state: "credential_derived", choices: [models[1].provider_model_id],
          freshness: "fresh", models: [models[1]], reason: null, provider_total: 2, truncated: true,
          observed_at: "2026-09-08T16:00:00Z", fresh_until: "2026-09-15T16:00:00Z", stale_until: "2026-09-16T16:00:00Z" },
      }], total: 1, limit: 50, offset: 0 };
    } else if (path === "/agents/openrouter/models") {
      const needle = (url.searchParams.get("q") ?? "").toLowerCase();
      const matches = models.filter((model) => `${model.display_name} ${model.provider_model_id}`.toLowerCase().includes(needle));
      body = { items: matches, total: matches.length, provider_total: 2, limit: 20, offset: 0, freshness: "fresh" };
    } else {
      await route.fulfill({ status: 404, headers, body: "{}" });
      return;
    }
    await route.fulfill({ status: 200, headers, body: JSON.stringify(body) });
  });
  await page.goto(`/benchmarks/${DATASET_ID}`);
  await page.getByRole("checkbox", { name: "Select Completed grade example" }).check();
  await page.getByRole("combobox", { name: "Harness", exact: true }).selectOption("pi");
  const input = page.getByRole("combobox", { name: "pi model" });
  await expect(input).toBeVisible();
  await page.getByRole("checkbox", { name: "Free only" }).check();
  const ling = page.getByRole("option", { name: /inclusionAI: Ling/ });
  const other = page.getByRole("option", { name: /NVIDIA: Nemotron/ });
  await ling.click();
  const selection = page.getByRole("status", { name: "pi model selection" });
  await expect(selection).toContainText(models[0].provider_model_id);
  await expect(ling.getByText("✓ Selected", { exact: true })).toBeVisible();
  await input.fill("Nemotron");
  await expect(page.getByText("showing 1 of 1", { exact: true })).toBeVisible();
  await expect(selection).toContainText("inclusionAI: Ling 3.0 Flash Sante (free)");
  await other.hover();
  await expect(selection).toContainText(models[0].provider_model_id);
  await expect(other).toHaveAttribute("aria-selected", "false");
  await expect(page.getByText(/searching…/)).toHaveCount(0);
  await page.getByRole("group", { name: "Ordered run targets", exact: true }).screenshot({ path: "test-results/model-selection.png" });
  await input.press("Enter");
  await expect(selection).toContainText(models[1].provider_model_id);
  await expect(other.getByText("✓ Selected", { exact: true })).toBeVisible();
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(selection).toBeVisible();
  const fits = await selection.evaluate((element) => element.scrollWidth <= element.clientWidth);
  expect(fits).toBe(true);
});
