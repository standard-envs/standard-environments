import { expect, test, type BrowserContext, type Page } from "@playwright/test";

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
const TASK_ID = "a3f9c1d8-4be2-477c-9a1c-3d5e7f9a1b3c";
const DRAFT_ID = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
const REVISION_ID = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
const TASK_DIGEST = `sha256:${"a".repeat(64)}`;
const MANIFEST_DIGEST = `sha256:${"b".repeat(64)}`;
const HARBOR_DIGEST = `sha256:${"c".repeat(64)}`;

/**
 * The browser no longer sends X-Dev-User (ticket 403) -- the /api/ge bridge
 * attaches it server-side from this cookie, defaulting to dev-contributor
 * exactly like route.ts does, so mocks read the cookie the same way.
 */
function devUserFromCookie(request: { headers(): Record<string, string> }): string {
  const cookie = request.headers().cookie ?? "";
  return cookie.match(/(?:^|;\s*)ge-dev-user=([^;]+)/)?.[1] ?? "dev-contributor";
}

function corsHeaders(request: { headers(): Record<string, string> }) {
  return {
    "access-control-allow-origin": request.headers().origin ?? "*",
    "access-control-allow-headers": "content-type,x-dev-user",
    "access-control-allow-methods": "GET,POST,PUT,PATCH,DELETE,OPTIONS",
    "content-type": "application/json",
  };
}

async function routeAuthoringWorkspace(target: BrowserContext | Page) {
  await target.route("**/api/ge/judges/models", async (route) => {
    const request = route.request();
    const headers = corsHeaders(request);
    if (request.method() === "OPTIONS") {
      await route.fulfill({ status: 204, headers });
      return;
    }
    await route.fulfill({
      status: 200,
      headers,
      body: JSON.stringify({ sources: [] }),
    });
  });
  await target.route(/\/api\/ge\/tasks\?.*/, async (route) => {
    const request = route.request();
    const headers = corsHeaders(request);
    if (request.method() === "OPTIONS") {
      await route.fulfill({ status: 204, headers });
      return;
    }
    const taskIds = [
      TASK_ID,
      "11b47f89-39c4-43bc-86d8-f65877709f65",
      "38bad4c6-daf3-456b-8ff3-c8495b578207",
      "c4685490-9b42-44c1-8ed5-2a29dfcc5809",
      "d3ec77ba-c7f7-4fc1-a04d-1940b5800605",
    ];
    await route.fulfill({
      status: 200,
      headers,
      body: JSON.stringify({
        items: taskIds.map((taskId, index) => ({
          task_id: taskId,
          org: index === 0 ? "bookkeeping" : "fixtures",
          name: index === 0 ? TASK : `fixture-${index}`,
          version: index + 1,
          digest: `sha256:${String(index + 1).repeat(64)}`,
          archive_digest: `sha256:${(index + 6).toString(16).repeat(64)}`,
          state: index === 0 ? "draft" : "accepted",
          provenance: "benchmark_reference",
          visibility: "benchmark",
          contributor_id: "dev-contributor",
          forked_from_digest: null,
          title:
            index === 0 ? "Q3 ledger reconciliation" : `Fixture task ${index}`,
          summary: null,
          domain: index === 0 ? "accounting" : "testing",
          category: null,
          difficulty: null,
          tags: [],
          profile_version: "0.21.0",
          task_format_version: "0.21.0",
          has_structured_prompt: false,
          has_golden_trajectory: false,
          app_slugs: [],
          created_at: "2026-08-19T09:00:00Z",
          superseded_by_task_id: null,
        })),
        total: 5,
        limit: 50,
        offset: 0,
      }),
    });
  });
  await target.route("**/api/ge/tasks/**", async (route) => {
    const request = route.request();
    const headers = corsHeaders(request);
    if (request.method() === "OPTIONS") {
      await route.fulfill({ status: 204, headers });
      return;
    }
    const isDraftCreate = request.url().endsWith(`/tasks/${TASK_ID}/drafts`);
    await route.fulfill({
      status: 200,
      headers,
      body: JSON.stringify(
        isDraftCreate
          ? {
              draft_id: DRAFT_ID,
              base_task_id: TASK_ID,
              org: "bookkeeping",
              name: TASK,
              current: {
                revision_id: REVISION_ID,
                sequence: 1,
                manifest_digest: MANIFEST_DIGEST,
                harbor_digest: HARBOR_DIGEST,
              },
            }
          : {
              task_id: TASK_ID,
              org: "bookkeeping",
              name: TASK,
              version: 3,
              digest: TASK_DIGEST,
              state: "draft",
              contributor_id: "dev-contributor",
              title: "Q3 ledger reconciliation",
              domain: "accounting",
              category: null,
              task_format_version: "0.21.0",
              profile_version: "0.21.0",
              app_slugs: ["filesystem", "sheets", "ledger"],
              created_at: "2026-08-19T09:00:00Z",
              validity_gate: null,
            },
      ),
    });
  });
  await target.route("**/api/ge/drafts/**", async (route) => {
    const request = route.request();
    const headers = corsHeaders(request);
    if (request.method() === "OPTIONS") {
      await route.fulfill({ status: 204, headers });
      return;
    }
    const url = request.url();
    let body: unknown;
    if (url.endsWith("/files/instruction.md")) {
      body = {
        revision_id: REVISION_ID,
        path: "instruction.md",
        content:
          "Reconcile the Q3 general ledger against the bank statement and explain every variance.",
      };
    } else if (url.endsWith("/criteria")) {
      body = {
        revision_id: REVISION_ID,
        aggregation: "weighted_mean",
        criteria: [
          {
            id: "balance_ties",
            statement:
              "Reconciled balance ties to the bank statement to the cent",
            kind: "programmatic",
            path: "tests/ledger/balance_ties.py",
            dimension: "ledger",
            function: "rk.spreadsheet_cell_equals",
            config: {
              target: "reconciliation.xlsx!B42",
              compare: "final",
              tolerance: "0.00",
            },
            weight: 2,
            rubric: null,
            shared: false,
          },
        ],
      };
    } else {
      body = {
        draft_id: DRAFT_ID,
        revision_id: REVISION_ID,
        sequence: 1,
        manifest_digest: MANIFEST_DIGEST,
        harbor_digest: HARBOR_DIGEST,
        validity_gate: null,
      };
    }
    await route.fulfill({ status: 200, headers, body: JSON.stringify(body) });
  });
}

async function routeAgentRoster(target: BrowserContext | Page) {
  await target.route("**/api/ge/agents", async (route) => {
    const request = route.request();
    const headers = {
      "access-control-allow-origin": request.headers().origin ?? "*",
      "access-control-allow-headers": "x-dev-user",
      "access-control-allow-methods": "GET,OPTIONS",
      "content-type": "application/json",
    };
    if (request.method() === "OPTIONS") {
      await route.fulfill({ status: 204, headers });
      return;
    }
    await route.fulfill({
      status: 200,
      headers,
      body: JSON.stringify({
        items: [
          {
            name: "claude-code",
            state: "available",
            credential_provider: "anthropic",
            credential_kinds: ["oauth_subscription", "api_key"],
            satisfying_credential_id: "9a9e3327-38ae-451e-a486-cebc7ce60ff5",
            satisfying_credential_source: "platform",
            reason: null,
            routing: {
              classification: "subscription-cli",
              routing_mechanism: "external_cli",
              accepted_providers: ["anthropic"],
              model_name_separator: "/",
              credential_channel: "model_connection",
              source_sha256: "claude-code-fixture-proof",
              gateway_blocker: null,
              gateway_smoke_proven: false,
              gateway_smoke_model: null,
              evidence_freshness: "fresh",
              evidence_error: null,
            },
            model_catalog: {
              state: "credential_derived",
              choices: [
                "anthropic/claude-sonnet-4-6",
                "anthropic/claude-opus-4-6",
              ],
            },
          },
        ],
        total: 1,
        limit: 50,
        offset: 0,
      }),
    });
  });
}

test("open a task, start a run, see the transcript and the grade", async ({ page }) => {
  await routeAgentRoster(page);
  await routeAuthoringWorkspace(page);
  const apiRequests: Array<{ method: string; body: unknown; devUser: string }> = [];
  let launched = false;
  let terminal = false;
  await page.route(
    "**/api/ge/trials/36af7554-ad7d-4141-b9bb-d31b12933aa0",
    async (route) => {
      const request = route.request();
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
      await route.fulfill({
        status: 200,
        headers,
        body: JSON.stringify({
          trial_id: "36af7554-ad7d-4141-b9bb-d31b12933aa0",
          task_id: "11111111-1111-4111-8111-111111111111",
          agent_name: "codex",
          model_name: "gpt-5.2",
          model_provider: "openai",
          exception_type: null,
          started_at: "2026-08-19T10:00:00Z",
          finished_at: "2026-08-19T10:01:00Z",
          cost_usd: 0.42,
          cost_measurement_source: "harbor_context",
          n_input_tokens: 120,
          n_cache_tokens: 40,
          n_output_tokens: 30,
          rewards: [
            { dimension: "reward", value: 1, status: "scored", error: null },
          ],
          criterion_results: [],
        }),
      });
    },
  );
  await page.route(
    "**/api/ge/trials/36af7554-ad7d-4141-b9bb-d31b12933aa0/{stream,artifacts/**}",
    async (route) => {
      const request = route.request();
      await route.fulfill({
        status: 404,
        headers: corsHeaders(request),
        body: JSON.stringify({ detail: "no retained trajectory" }),
      });
    },
  );
  await page.route("**/api/ge/jobs**", async (route) => {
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
      devUser: devUserFromCookie(request),
    });
    const activeRead = request.url().includes("/jobs/active?");
    if (activeRead && (!launched || terminal)) {
      await route.fulfill({
        status: 404,
        headers: cors,
        body: JSON.stringify({ detail: "no active job" }),
      });
      return;
    }
    if (request.method() === "POST") launched = true;
    const succeeded = request.method() === "GET" && !activeRead;
    if (succeeded) terminal = true;
    await route.fulfill({
      status: succeeded ? 200 : 202,
      headers: cors,
      body: JSON.stringify({
        job_id: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
        submitted_at: "2026-08-19T09:00:00Z",
        kind: "harbor_run",
        status: succeeded ? "succeeded" : "pending",
        estimated_usd: 1.5,
        trial_ids: succeeded ? ["36af7554-ad7d-4141-b9bb-d31b12933aa0"] : [],
      }),
    });
  });

  await page.goto("/tasks");

  // 1. the index
  await expect(page.getByText("5 tasks")).toBeVisible();
  await expect(page.getByRole("link", { name: new RegExp(TASK) })).toBeVisible();

  // 2. the workbench, before any run
  await page.getByRole("link", { name: new RegExp(TASK) }).click();
  await expect(page).toHaveURL(
    /\/tasks\/a3f9c1d8-4be2-477c-9a1c-3d5e7f9a1b3c$/,
  );
  await expect(page.getByRole("heading", { name: "Set up a run" })).toBeVisible();

  // The authoring pane is modules, lazily loaded, projected by the host.
  await expect(
    page.getByText("Reconciled balance ties to the bank statement to the cent"),
  ).toBeVisible();

  // 3. launch the selected agent through the real HTTP client seam
  await page.getByRole("combobox", { name: "agent" }).selectOption("claude-code");
  await page
    .getByRole("combobox", { name: "model" })
    .selectOption("anthropic/claude-opus-4-6");
  await page.getByRole("button", { name: "▸ Run", exact: true }).last().click();

  // 4. the transcript renders
  await expect(page.getByRole("tab", { name: "Transcript" })).toBeVisible();
  await expect(page.getByText("No steps recorded for this trial.")).toBeVisible();
  await expect(page.getByText("gpt-5.2").first()).toBeVisible();
  await expect(page.getByText("environment ready")).toHaveCount(0);
  await expect(page.getByText("anthropic/claude-sonnet-4-5")).toHaveCount(0);
  expect(apiRequests.filter((request) => request.method === "POST")).toEqual([
    {
      method: "POST",
      body: {
        task_id: "a3f9c1d8-4be2-477c-9a1c-3d5e7f9a1b3c",
        agents: ["claude-code"],
        models: ["anthropic/claude-opus-4-6"],
        credential_id: "9a9e3327-38ae-451e-a486-cebc7ce60ff5",
      },
      devUser: "dev-contributor",
    },
  ]);
  expect(
    apiRequests.filter((request) => request.method === "GET").length,
  ).toBeGreaterThanOrEqual(3);

  // 5. the grade
  await page.getByRole("tab", { name: "Grades" }).click();
  await expect(page.getByText("1.00", { exact: true }).first()).toBeVisible();
  await expect(
    page.getByText("No per-criterion grades recorded", { exact: false }),
  ).toBeVisible();
  await expect(page.getByText("0.75", { exact: true })).toHaveCount(0);

  // The terminal job is no longer active after reload; no browser-owned
  // pointer resurrects it or exposes it to another principal.
  await page.reload();
  await expect(page.getByRole("heading", { name: "Set up a run" })).toBeVisible();
  const requestCountBeforeSwitch = apiRequests.length;
  await page.getByRole("button", { name: "lab", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Set up a run" })).toBeVisible();
  expect(apiRequests.length).toBeGreaterThan(requestCountBeforeSwitch);
  await page.getByRole("button", { name: "contributor", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Set up a run" })).toBeVisible();

  // Nothing in the path fell back to a host error card.
  await expect(page.getByText("Unsatisfied data requirement")).toHaveCount(0);
  await expect(page.getByText("Unknown module")).toHaveCount(0);

  // Review preserves the API association and renders retained provenance.
  await page.goto("/trials/36af7554-ad7d-4141-b9bb-d31b12933aa0");
  await expect(page.getByText("Harbor context")).toBeVisible();
  await expect(page.getByText("120 input")).toBeVisible();
  await expect(page.getByRole("button", { name: "Open task ↗" })).toBeVisible();
  await page.getByRole("button", { name: "Open task ↗" }).click();
  await expect(page).toHaveURL(/\/tasks\/11111111-1111-4111-8111-111111111111$/);
});

test("renders a server-only live model canary and disables stale metadata", async ({ page }) => {
  await routeAuthoringWorkspace(page);
  const serverOnlyModel = `server-only/${Date.now()}-${Math.random().toString(36).slice(2)}`;
  const credentialId = "d13b3791-bba3-4ba8-a328-ad21f0696510";
  await page.route("**/api/ge/agents", async (route) => {
    const request = route.request();
    const headers = corsHeaders(request);
    if (request.method() === "OPTIONS") {
      await route.fulfill({ status: 204, headers });
      return;
    }
    const payload = {
      items: [
          {
            name: "aider",
            state: "available",
            credential_provider: "openrouter",
            credential_kinds: ["api_key"],
            satisfying_credential_id: credentialId,
            satisfying_credential_source: "byo_api_key",
            reason: null,
            routing: {
              classification: "shared-routing",
              routing_mechanism: "resolved_model_connection",
              accepted_providers: ["openrouter"],
              model_name_separator: "/",
              credential_channel: "model_connection",
              source_sha256: "aider-fixture-proof",
              gateway_blocker: null,
              gateway_smoke_proven: false,
              gateway_smoke_model: null,
              evidence_freshness: "fresh",
              evidence_error: null,
            },
            model_catalog: {
              state: "credential_derived",
              choices: [serverOnlyModel],
              freshness: "fresh",
              reason: null,
              models: [
                {
                  provider_model_id: serverOnlyModel,
                  harbor_model_name: `openrouter/${serverOnlyModel}`,
                  display_name: "Canary from server response",
                  context_length: 65536,
                  input_modalities: ["text"],
                  output_modalities: ["text"],
                  supported_parameters: ["tools"],
                  price: {
                    input_usd_per_token: "0",
                    output_usd_per_token: "0",
                    request_usd: null,
                    image_usd: null,
                    web_search_usd: null,
                    internal_reasoning_usd: null,
                    input_cache_read_usd_per_token: null,
                    input_cache_write_usd_per_token: null,
                    currency: "USD",
                    token_unit: "token",
                    request_unit: "request",
                    image_unit: "image",
                    observed_at: "2026-08-24T12:00:00Z",
                  },
                  is_free: true,
                  available: true,
                  availability_reason: null,
                },
                {
                  provider_model_id: "provider/stale-visible",
                  harbor_model_name: "openrouter/provider/stale-visible",
                  display_name: "Stale visible model",
                  context_length: 32768,
                  input_modalities: ["text"],
                  output_modalities: ["text"],
                  supported_parameters: [],
                  price: {
                    input_usd_per_token: "0.000001",
                    output_usd_per_token: "0.000002",
                    request_usd: null,
                    image_usd: null,
                    web_search_usd: null,
                    internal_reasoning_usd: null,
                    input_cache_read_usd_per_token: null,
                    input_cache_write_usd_per_token: null,
                    currency: "USD",
                    token_unit: "token",
                    request_unit: "request",
                    image_unit: "image",
                    observed_at: "2026-08-24T11:00:00Z",
                  },
                  is_free: false,
                  available: false,
                  availability_reason: "cache_expired",
                },
              ],
              observed_at: "2026-08-24T12:00:00Z",
              fresh_until: "2026-08-24T12:05:00Z",
              stale_until: "2026-08-24T12:30:00Z",
              provider_total: 2,
              truncated: false,
            },
          },
      ],
      total: 1,
      limit: 50,
      offset: 0,
    };
    payload.items.push({ ...payload.items[0], name: "goose" });
    payload.total = 2;
    await route.fulfill({
      status: 200,
      headers,
      body: JSON.stringify(payload),
    });
  });
  let submitted: unknown = null;
  await page.route("**/api/ge/jobs**", async (route) => {
    const request = route.request();
    const headers = corsHeaders(request);
    if (request.method() === "OPTIONS") {
      await route.fulfill({ status: 204, headers });
      return;
    }
    if (request.method() === "POST") {
      submitted = request.postDataJSON();
      await route.fulfill({
        status: 202,
        headers,
        body: JSON.stringify({
          job_id: "7db115b0-5575-4d8a-a6f1-dd2481988ceb",
          submitted_at: "2026-08-24T12:00:00Z",
          kind: "harbor_run",
          status: "pending",
          trial_ids: [],
        }),
      });
      return;
    }
    await route.fulfill({
      status: 404,
      headers,
      body: JSON.stringify({ detail: "no active job" }),
    });
  });

  await page.goto(`/tasks/${TASK_ID}`);

  await page.getByRole("combobox", { name: "agent" }).selectOption("aider");
  const selector = page.getByRole("combobox", { name: "model" });
  await expect(selector.getByRole("option", { name: new RegExp(serverOnlyModel) })).toBeAttached();
  await selector.selectOption(serverOnlyModel);
  await expect(selector.getByRole("option", { name: serverOnlyModel })).toBeEnabled();
  const stale = selector.getByRole("option", { name: /provider\/stale-visible.*cache_expired/ });
  await expect(stale).toHaveAttribute("disabled", "");
  await expect(page.getByRole("textbox", { name: /model/i })).toHaveCount(0);

  await page.getByRole("button", { name: "▸ Run", exact: true }).first().click();
  await expect.poll(() => submitted).toEqual({
    task_id: TASK_ID,
    targets: [
      { harness: "aider", provider_model_id: serverOnlyModel },
    ],
    credential_id: credentialId,
  });
});

test("a read-only identity loses the write affordances", async ({ page }) => {
  await routeAgentRoster(page);
  await routeAuthoringWorkspace(page);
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
  await routeAgentRoster(context);
  await routeAuthoringWorkspace(context);
  const taskId = TASK_ID;
  const jobId = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
  let posts = 0;
  let launched = false;
  let releasePosts!: () => void;
  const postBarrier = new Promise<void>((resolve) => {
    releasePosts = resolve;
  });

  await context.route("**/api/ge/jobs**", async (route) => {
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
      launched = true;
    }
    if (
      request.url().includes("/jobs/active?") &&
      (!launched || devUserFromCookie(request) !== "dev-contributor")
    ) {
      await route.fulfill({
        status: 404,
        headers: cors,
        body: JSON.stringify({ detail: "no active job" }),
      });
      return;
    }
    await route.fulfill({
      status: request.method() === "POST" ? 202 : 200,
      headers: cors,
      body: JSON.stringify({
        job_id: jobId,
        submitted_at: "2026-08-19T09:00:00Z",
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
  await Promise.all(
    [first, second].map(async (page) => {
      await page.getByRole("combobox", { name: "agent" }).selectOption("claude-code");
      await page
        .getByRole("combobox", { name: "model" })
        .selectOption("anthropic/claude-opus-4-6");
    }),
  );
  const firstClick = first.getByRole("button", { name: "▸ Run", exact: true }).last().click();
  const secondClick = second.getByRole("button", { name: "▸ Run", exact: true }).last().click();
  await expect.poll(() => posts).toBe(2);
  await Promise.all([firstClick, secondClick]);

  await expect(first.getByRole("button", { name: /Running/ }).first()).toBeDisabled();
  await expect(second.getByRole("button", { name: /Running/ }).first()).toBeDisabled();
  await first.reload();
  await expect(first.getByRole("button", { name: /Running/ }).first()).toBeDisabled();
  await first.getByRole("button", { name: "lab", exact: true }).click();
  await expect(first.getByRole("heading", { name: "Set up a run" })).toBeVisible();
  await first.getByRole("button", { name: "contributor", exact: true }).click();
  await expect(first.getByRole("button", { name: /Running/ }).first()).toBeDisabled();
  expect(
    await first.evaluate(() =>
      Object.keys(localStorage).some((key) => key.startsWith("ge.platform-run")),
    ),
  ).toBe(false);
  expect(
    await second.evaluate(() =>
      Object.keys(localStorage).some((key) => key.startsWith("ge.platform-run")),
    ),
  ).toBe(false);
});
