import { QueryClient } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { ModelEndpoint } from "@/contracts";
import { IdentityProvider } from "@/lib/identity";
import { emitChange, installFakeEventSource, LiveQueryProvider, markReady, streamSubjects } from "@/lib/live-events.test-support";
import { StartShSetup } from "./start-sh-setup";
import { collectTeamModelSettings } from "./team-model-settings";
import { TeamSetup } from "./team-planner";

const USER_ID = "owner-1";
const TASK_1 = "11111111-1111-4111-8111-111111111111";
const TASK_2 = "22222222-2222-4222-8222-222222222222";
const GROUP_1 = "33333333-3333-4333-8333-333333333333";
const GROUP_2 = "44444444-4444-4444-8444-444444444444";
const JOB_1 = "66666666-6666-4666-8666-666666666666";
const JOB_2 = "77777777-7777-4777-8777-777777777777";
const CRED_LOGIN = "c44d6bba-372d-4645-be3d-1867299e9067";
const EP_1 = "1a2b3c4d-0000-4000-8000-000000000001";
const EP_2 = "2b3c4d5e-0000-4000-8000-000000000002";
const EP_PLAIN = "3c4d5e6f-0000-4000-8000-000000000003";
const MODEL_ID = "unsloth/Qwen3-8B-GGUF";
const OTHER_MODEL_ID = "unsloth/Qwen3-14B-GGUF";
const ALIAS_1 = "sh-1a2b3c4d-qwen3-8b-gguf";
const ALIAS_1_V2 = "sh-1a2b3c4d-qwen3-8b-gguf-v2";
const ALIAS_1_ALT = "sh-1a2b3c4d-qwen3-14b-gguf";
const ALIAS_2 = "sh-2b3c4d5e-qwen3-8b-gguf";
const ALIAS_PLAIN = "sh-3c4d5e6f-qwen3-8b-gguf";
const NOW = "2026-12-26T12:00:00Z";

const SAMPLING_FIELDS = [
  {
    name: "temperature",
    label: "Temperature",
    description: "Randomness.",
    kind: "float",
    minimum: 0,
    maximum: 2,
    exclusive_minimum: false,
    protocols: ["openai_compatible", "anthropic_compatible"],
  },
  {
    name: "top_p",
    label: "Top-p",
    description: "Nucleus share.",
    kind: "float",
    minimum: 0,
    maximum: 1,
    exclusive_minimum: true,
    protocols: ["openai_compatible", "anthropic_compatible"],
  },
  {
    name: "top_k",
    label: "Top-k",
    description: "Top k tokens; 0 turns it off.",
    kind: "int",
    minimum: 0,
    maximum: 2147483647,
    exclusive_minimum: false,
    protocols: ["openai_compatible"],
  },
  {
    name: "reasoning",
    label: "Reasoning",
    description: "Server thinking switch.",
    kind: "choice",
    minimum: 0,
    maximum: null,
    exclusive_minimum: false,
    protocols: ["openai_compatible", "anthropic_compatible"],
    choices: ["on", "off"],
  },
] as const;

type WireLoadRequest = {
  context_length: number;
  lanes: number;
  gguf_variant: string | null;
  cache_type_kv: string | null;
  speculative_type: string | null;
  gpu_memory_mode: string | null;
  llama_extra_args: string[];
};

type WireModel = {
  model_id: string;
  display_name: string;
  gateway_alias: string;
  harbor_model_name: string;
  supports_tools: boolean | null;
  supports_vision: boolean | null;
  supports_reasoning: boolean | null;
  reasoning_efforts: string[] | null;
  default_reasoning_effort: string | null;
  context_length: number | null;
  loaded: boolean | null;
  model_format: string | null;
  quantization: string | null;
  declared_quantization: string | null;
  quantization_source: "probed" | "declared" | null;
  quantization_unrecognized: boolean;
  training_context_length: number | null;
  parameter_count: number | null;
  size_bytes: number | null;
  parallel_slots: number | null;
  speculative_decoding: boolean | null;
  server_build: string | null;
  judge_certified: boolean;
  judge_certified_at: string | null;
  judge_certification_reason: string | null;
  seen_at: string;
  disappeared_at: string | null;
  load_options: {
    requested: WireLoadRequest | null;
    native_context_length: number | null;
    context_length: number | null;
    parallel_slots: number | null;
    gguf_variant: string | null;
    speculative_decoding: boolean | null;
    server_build: string | null;
    settings: Record<string, string | string[]>;
  } | null;
  sampling: Record<string, number | string> | null;
  sampling_fields: typeof SAMPLING_FIELDS;
};

type WireEndpoint = {
  endpoint_id: string;
  label: string;
  access: "relay" | "public_url";
  server_kind: string | null;
  public_url: string | null;
  relay_port: number | null;
  has_upstream_key: boolean;
  anthropic_dialect: boolean;
  status: "pending" | "connected" | "disconnected" | "revoked" | "unknown";
  created_at: string;
  last_seen_at: string | null;
  last_probe_at: string | null;
  revoked_at: string | null;
  models: WireModel[];
};

type RecordedCall = { method: string; path: string; body: unknown };

/** Create a promise with external resolve and reject handles. */
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

/** Build one production-shaped endpoint model row with Studio load and sampling defaults. */
function makeModel(overrides: Partial<WireModel> & { model_id: string; gateway_alias: string }): WireModel {
  return {
    display_name: overrides.model_id.split("/").at(-1) ?? overrides.model_id,
    harbor_model_name: `openai/${overrides.gateway_alias}`,
    supports_tools: true,
    supports_vision: false,
    supports_reasoning: true,
    reasoning_efforts: ["low", "high"],
    default_reasoning_effort: null,
    context_length: 32768,
    loaded: true,
    model_format: "gguf",
    quantization: "Q4_K_M",
    declared_quantization: null,
    quantization_source: "probed",
    quantization_unrecognized: false,
    training_context_length: 131072,
    parameter_count: null,
    size_bytes: null,
    parallel_slots: 1,
    speculative_decoding: false,
    server_build: "b5000",
    judge_certified: true,
    judge_certified_at: NOW,
    judge_certification_reason: null,
    seen_at: NOW,
    disappeared_at: null,
    load_options: {
      requested: null,
      native_context_length: 131072,
      context_length: 32768,
      parallel_slots: 1,
      gguf_variant: "Q4_K_M",
      speculative_decoding: false,
      server_build: "b5000",
      settings: {},
    },
    sampling: { temperature: 0.7, top_p: 0.9, top_k: 40, reasoning: "on" },
    sampling_fields: SAMPLING_FIELDS,
    ...overrides,
  };
}

/** Build one production-shaped self-hosted endpoint row. */
function makeEndpoint(overrides: Partial<WireEndpoint> & { endpoint_id: string; label: string; models: WireModel[] }): WireEndpoint {
  return {
    access: "public_url",
    server_kind: "unsloth_studio",
    public_url: "https://studio.example.invalid",
    relay_port: null,
    has_upstream_key: true,
    anthropic_dialect: true,
    status: "connected",
    created_at: NOW,
    last_seen_at: NOW,
    last_probe_at: NOW,
    revoked_at: null,
    ...overrides,
  };
}

/** Build the synthetic team roster members for preview responses. */
function makeMembers(includeThird = false) {
  const base = [
    { name: "lead", role: "lead", start: "open", cli: "grok", own_command: false, model_in_command: false, reasoning_in_command: false, model: "grok-4.7", reasoning: "medium" },
    { name: "worker", role: "worker", start: "after", cli: "grok", own_command: false, model_in_command: false, reasoning_in_command: false, model: "grok-4.7", reasoning: "medium" },
  ];
  if (includeThird) {
    base.push({ name: "worker-2", role: "reviewer", start: "after", cli: "claude", own_command: false, model_in_command: false, reasoning_in_command: false, model: "claude-sonnet-5", reasoning: "high" });
  }
  return base;
}

/** Map non-revoked endpoints into agent roster self-hosted model rows. */
function rosterModels(endpoints: readonly WireEndpoint[]) {
  return endpoints.filter((ep) => !ep.revoked_at).flatMap((ep) =>
    ep.models.map((m) => ({
      provider_model_id: m.gateway_alias,
      harbor_model_name: m.harbor_model_name,
      display_name: m.display_name,
      available: ep.status === "connected",
      availability_reason: ep.status === "connected" ? null : "provider_unavailable",
      provider: "self_hosted",
      efforts: m.reasoning_efforts ?? [],
      context_length: m.context_length,
      context_windows: m.context_length ? [m.context_length] : [],
      is_free: true,
    })),
  );
}

/** Build harness routing metadata for the synthetic roster entries. */
function makeRouting(protocol: string) {
  return {
    classification: "shared-routing",
    routing_mechanism: "direct_litellm",
    accepted_providers: protocol === "anthropic_compatible" ? ["anthropic"] : ["openai"],
    model_name_separator: "/",
    credential_channel: "harbor_env",
    source_sha256: "abc123",
    gateway_blocker: null,
    gateway_smoke_proven: true,
    gateway_smoke_model: "openrouter/demo",
    self_hosted_smoke_proven: true,
    self_hosted_smoke_model: ALIAS_1,
    evidence_freshness: "fresh",
    evidence_error: null,
  };
}

/** Build a `GET /agents` page exposing `grok-build` and `claude-code` on the given endpoints. */
function makeAgentsPayload(endpoints: readonly WireEndpoint[]) {
  const models = rosterModels(endpoints);
  const choices = models.map((m) => m.provider_model_id);
  const selfHosted = {
    state: "gateway_proven",
    freshness: "fresh",
    choices,
    models,
  };
  return {
    items: [
      {
        name: "grok-build",
        state: "available",
        credential_provider: "xai",
        credential_kinds: ["oauth_subscription"],
        satisfying_credential_id: CRED_LOGIN,
        satisfying_credential_source: "byo_oauth",
        credential_choices: [],
        credential_choice_required: false,
        reason: null,
        routing: makeRouting("openai_compatible"),
        model_catalog: {
          state: "credential_derived",
          freshness: "fresh",
          user_listed: true,
          choices: ["grok-4.7"],
          models: [{ provider_model_id: "grok-4.7", harbor_model_name: "grok-4.7", display_name: "grok-4.7", is_free: false, available: true, efforts: ["low", "high"] }],
        },
        self_hosted_models: selfHosted,
        launch_options: [
          { name: "reasoning_effort", kind: "enum", source: "cli_flag", catalog_field: "efforts", choices: ["low", "high"], gateway_providers: ["self_hosted"] },
        ],
      },
      {
        name: "claude-code",
        state: "available",
        credential_provider: "anthropic",
        credential_kinds: ["oauth_subscription"],
        satisfying_credential_id: CRED_LOGIN,
        satisfying_credential_source: "byo_oauth",
        credential_choices: [],
        credential_choice_required: false,
        reason: null,
        routing: makeRouting("anthropic_compatible"),
        model_catalog: {
          state: "credential_derived",
          freshness: "fresh",
          user_listed: true,
          choices: ["claude-sonnet-5"],
          models: [{ provider_model_id: "claude-sonnet-5", harbor_model_name: "claude-sonnet-5", display_name: "claude-sonnet-5", is_free: false, available: true, efforts: ["high"] }],
        },
        self_hosted_models: selfHosted,
        launch_options: [
          { name: "reasoning_effort", kind: "enum", source: "cli_flag", catalog_field: "efforts", choices: ["low", "high"], gateway_providers: ["self_hosted"] },
        ],
      },
    ],
    total: 2,
    limit: 500,
    offset: 0,
    shared_models: {},
  };
}

/** Build one `POST /run-groups` wire response matching `groupWireSchema`. */
function makeGroupResponse(groupId: string, taskId: string, jobId: string) {
  return {
    group_id: groupId,
    dataset_id: null,
    custom_benchmark_id: "55555555-5555-4555-8555-555555555555",
    dataset_manifest_digest: "sha256:manifest",
    task_set_digest: "sha256:tasks",
    comparison_fingerprint: null,
    selected_task_count: 1,
    total_task_count: 1,
    target_count: 1,
    n_attempts: 1,
    planned_trial_count: 1,
    submitted_by: USER_ID,
    created_at: NOW,
    environment: "docker",
    root_error: null,
    targets: [],
    children: [],
    progress: {
      queued_count: 1,
      running_count: 0,
      terminal_count: 0,
      succeeded_count: 0,
      failed_count: 0,
      cancelled_count: 0,
    },
    attempts: { complete_count: 0, scored_count: 0, void_count: 0, unscored_count: 0, total_count: 1 },
    elapsed_seconds: null,
    cost_usd: null,
    harbor_aggregates: [{ task_id: taskId, job_id: jobId, eval_name: "team", metrics: [], pass_at_k: {} }],
  };
}

/** Mount a stateful in-memory `/api/ge/` stub keyed by `(endpoint_id, model_id)`. */
function createServer(initialEndpoints: WireEndpoint[], opts: { includeThird?: boolean; includeJudge?: boolean } = {}) {
  const endpoints = structuredClone(initialEndpoints);
  const calls: RecordedCall[] = [];
  const members = makeMembers(opts.includeThird);
  const hooks: {
    onSampling?: (epId: string, alias: string, body: { sampling: Record<string, number | string | null> }) => Promise<Response> | Response | undefined;
    onLoad?: (epId: string, alias: string, body: WireLoadRequest) => Promise<Response> | Response | undefined;
    onLoadProgress?: (epId: string, alias: string) => Promise<Response> | Response | undefined;
    onListEndpoints?: () => Promise<Response> | Response | undefined;
  } = {};

  /** Look up one active model row by endpoint ID and current gateway alias. */
  function findRow(epId: string, alias: string) {
    const ep = endpoints.find((candidate) => candidate.endpoint_id === epId);
    const model = ep?.models.find((candidate) => candidate.gateway_alias === alias && candidate.disappeared_at === null);
    return ep && model ? { ep, model } : undefined;
  }

  /** Rotate one model's current gateway alias in place on the fake server. */
  function rotateAlias(epId: string, modelId: string, newAlias: string) {
    const ep = endpoints.find((candidate) => candidate.endpoint_id === epId);
    const model = ep?.models.find((candidate) => candidate.model_id === modelId);
    if (!model) throw new Error(`Missing model ${epId}:${modelId}`);
    model.gateway_alias = newAlias;
    model.harbor_model_name = `openai/${newAlias}`;
  }

  let groupSeq = 0;
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const raw = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
    if (!raw.startsWith("/api/ge/")) throw new Error(`Blocked external URL: ${raw}`);
    const url = new URL(raw, "http://localhost");
    const method = (init?.method ?? "GET").toUpperCase();
    const path = url.pathname.replace(/^\/api\/ge/, "");
    const body = typeof init?.body === "string" ? JSON.parse(init.body) : undefined;
    calls.push({ method, path, body });

    if (method === "GET" && path === "/settings/credentials/options") {
      return Response.json([]);
    }
    if (method === "GET" && path === "/settings/credentials/usage") {
      return Response.json([]);
    }
    if (method === "GET" && path === "/settings/credentials") {
      return Response.json([{
        credential_id: CRED_LOGIN,
        provider: "anthropic",
        kind: "oauth_subscription",
        label: "My Anthropic",
        fingerprint: "fp-1",
        hint: "sk-...1",
        credential_source: "byo_oauth",
        health: "valid",
        usable: true,
        is_default: true,
        unusable_reason: null,
        created_at: NOW,
        last_used_at: null,
        expires_at: null,
        revoked_at: null,
      }]);
    }
    if (method === "GET" && path === "/settings/endpoints") {
      const custom = await hooks.onListEndpoints?.();
      if (custom) return custom;
      return Response.json(structuredClone(endpoints));
    }
    const detailMatch = path.match(/^\/settings\/endpoints\/([^/]+)$/);
    if (method === "GET" && detailMatch) {
      const ep = endpoints.find((candidate) => candidate.endpoint_id === decodeURIComponent(detailMatch[1]));
      if (!ep) return Response.json({ detail: "endpoint not found" }, { status: 404 });
      return Response.json(structuredClone(ep));
    }
    const samplingMatch = path.match(/^\/settings\/endpoints\/([^/]+)\/models\/([^/]+)\/sampling$/);
    if (method === "PUT" && samplingMatch) {
      const epId = decodeURIComponent(samplingMatch[1]);
      const alias = decodeURIComponent(samplingMatch[2]);
      const custom = await hooks.onSampling?.(epId, alias, body);
      if (custom) return custom;
      const found = findRow(epId, alias);
      if (!found) return Response.json({ detail: "model not found" }, { status: 404 });
      const next: Record<string, number | string> = {};
      for (const [k, v] of Object.entries((body as { sampling: Record<string, number | string | null> }).sampling)) {
        if (v !== null) next[k] = v;
      }
      found.model.sampling = Object.keys(next).length ? next : null;
      return Response.json(structuredClone(found.model));
    }
    const loadMatch = path.match(/^\/settings\/endpoints\/([^/]+)\/models\/([^/]+)\/load$/);
    if (method === "POST" && loadMatch) {
      const epId = decodeURIComponent(loadMatch[1]);
      const alias = decodeURIComponent(loadMatch[2]);
      const custom = await hooks.onLoad?.(epId, alias, body);
      if (custom) return custom;
      const found = findRow(epId, alias);
      if (!found) return Response.json({ detail: "model not found" }, { status: 404 });
      if (!found.model.load_options) return Response.json({ detail: "only Studio supports load" }, { status: 409 });
      const req = body as WireLoadRequest;
      found.model.loaded = true;
      found.model.context_length = req.context_length;
      found.model.parallel_slots = req.lanes;
      found.model.load_options = {
        ...found.model.load_options,
        requested: structuredClone(req),
        context_length: req.context_length,
        parallel_slots: req.lanes,
        gguf_variant: req.gguf_variant,
      };
      return Response.json({ state: "loaded" });
    }
    const progressMatch = path.match(/^\/settings\/endpoints\/([^/]+)\/models\/([^/]+)\/load-progress$/);
    if (method === "GET" && progressMatch) {
      const epId = decodeURIComponent(progressMatch[1]);
      const alias = decodeURIComponent(progressMatch[2]);
      const custom = await hooks.onLoadProgress?.(epId, alias);
      if (custom) return custom;
      const found = findRow(epId, alias);
      if (!found) return Response.json({ detail: "model not found" }, { status: 404 });
      return Response.json({ state: found.model.loaded ? "loaded" : "idle" });
    }
    if (method === "GET" && path === "/agents") {
      const payload = makeAgentsPayload(endpoints);
      const wanted = url.searchParams.get("agent");
      if (wanted) {
        const filtered = payload.items.filter((item) => item.name === wanted);
        return Response.json({ ...payload, items: filtered, total: filtered.length });
      }
      return Response.json(payload);
    }
    if (method === "GET" && path === "/agents/catalog") {
      return Response.json({ items: [] });
    }
    if (method === "GET" && path === "/judges/models") {
      const judgeModels = opts.includeJudge
        ? endpoints.filter((ep) => !ep.revoked_at).flatMap((ep) =>
            ep.models.map((m) => ({ slug: m.gateway_alias, efforts: m.reasoning_efforts ?? [] })),
          )
        : [];
      return Response.json({
        sources: opts.includeJudge
          ? [{
              id: "self-hosted",
              state: "live",
              label: "Self-hosted",
              credential_provider: "self-hosted",
              credential_required: false,
              judge_route_prefix: "self-hosted",
              credential_kinds: [],
              models: judgeModels,
            }]
          : [],
      });
    }
    if (method === "GET" && path === "/run-groups/readiness") {
      return Response.json({
        lanes: [{
          provider: "docker",
          label: "Local Docker",
          description: "Local runner",
          accepts_drafts: true,
          sizes_boot_disk: false,
          takes_provisioning_model: false,
          supports_team_harness: true,
          ready: true,
          can_prepare: false,
          reason: null,
        }],
      });
    }
    if (method === "POST" && path === "/tasks/team-plans") {
      const tasks = Object.fromEntries(
        Object.keys((body as { tasks: Record<string, unknown> }).tasks).map((taskId) => [
          taskId,
          {
            members,
            has_start_sh: false,
            trials: "1",
            lineups: "1",
            experiment: "authored = true",
            compute: null,
            pricing: null,
            seat_keys: {},
          },
        ]),
      );
      return Response.json({ tasks, trials: String(Object.keys(tasks).length) });
    }
    if (method === "POST" && path === "/run-groups") {
      groupSeq += 1;
      const [taskId] = (body as { selection: { task_ids: string[] } }).selection.task_ids;
      if (!taskId) throw new Error("Missing selection.task_ids[0]");
      return Response.json(
        makeGroupResponse(
          groupSeq === 1 ? GROUP_1 : GROUP_2,
          taskId,
          groupSeq === 1 ? JOB_1 : JOB_2,
        ),
      );
    }
    if (method === "GET" && path.endsWith("/start-env")) {
      return Response.json({
        names: [],
        logins: [],
        judge_logins: [],
        agent_logins: [],
      });
    }
    throw new Error(`Unhandled request: ${method} ${path}`);
  });

  vi.stubGlobal("fetch", fetchMock);
  return { endpoints, calls, hooks, rotateAlias, findRow };
}

const OWNER_IDENTITY = { userId: USER_ID, displayName: "Owner", role: "dev" as const, canReview: false };

/** Render `TeamSetup` inside a fresh `LiveQueryProvider` for the given team tasks. */
function renderTeam(tasks = [{ id: TASK_1, title: "Team One", version: 1, tags: ["team-harness"] }]) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  render(
    <IdentityProvider initialIdentity={OWNER_IDENTITY}>
      <LiveQueryProvider client={client}>
        <TeamSetup tasks={tasks} devUserId={USER_ID} source={{ kind: "custom", id: "55555555-5555-4555-8555-555555555555" }}>
          <button>Ordinary</button>
        </TeamSetup>
      </LiveQueryProvider>
    </IdentityProvider>,
  );
  return client;
}

/** Open *seat* and select `grok-build` on the given self-hosted route and alias. */
async function pickSeatModel(seat: string, routeLabel: string, modelAlias: string) {
  fireEvent.click(await screen.findByRole("button", { name: `Configure ${seat}` }));
  fireEvent.click(screen.getByText("Change harness or model"));
  const harness = await screen.findByRole("combobox", { name: "Harness" });
  fireEvent.change(harness, { target: { value: "grok-build" } });
  const route = await screen.findByRole("combobox", { name: "grok-build route" });
  const option = within(route).getAllByRole("option").find((opt) => opt.textContent?.includes(routeLabel));
  if (!option) throw new Error(`Route option ${routeLabel} not found`);
  fireEvent.change(route, { target: { value: (option as HTMLOptionElement).value } });
  const modelSelect = await screen.findByRole("combobox", { name: "grok-build model" });
  fireEvent.change(modelSelect, { target: { value: modelAlias } });
}

/** Verify `POST /run-groups` parsed cleanly, rendered each group link, and unlocked `TeamLaunch`. */
async function expectSubmittedGroups(expected: readonly { title: string; groupId: string }[]) {
  await waitFor(() => expect(screen.queryByRole("button", { name: "Submitting…" })).toBeNull());
  expect(screen.queryByRole("alert")).toBeNull();
  for (const { title, groupId } of expected) {
    const link = await screen.findByRole("link", { name: groupId });
    expect(link).toHaveAttribute("href", `/benchmarks/custom/55555555-5555-4555-8555-555555555555?view=runs&group=${groupId}`);
    expect(link.closest("p")).toHaveTextContent(`${title}: ${groupId}`);
  }
  expect(screen.getByRole("button", { name: "Launch" })).toBeEnabled();
  expect(screen.queryByRole("button", { name: "Edit setup" })).toBeNull();
  expect(screen.getByRole("combobox", { name: "Execution lane" })).toBeEnabled();
}

beforeEach(() => {
  installFakeEventSource();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("shares one settings form across two seats on one alias", async () => {
  createServer([
    makeEndpoint({ endpoint_id: EP_1, label: "Studio Box A", models: [makeModel({ model_id: MODEL_ID, gateway_alias: ALIAS_1 })] }),
  ]);
  renderTeam();
  await pickSeatModel("lead", "Unsloth Studio · Studio Box A", ALIAS_1);
  await pickSeatModel("worker", "Unsloth Studio · Studio Box A", ALIAS_1);

  const panel = await screen.findByRole("region", { name: "Shared model settings" });
  expect(within(panel).getAllByRole("button", { name: "Save settings" })).toHaveLength(1);
  expect(panel).toHaveTextContent("Shared by lead, worker");
  expect(panel).toHaveTextContent(ALIAS_1);
});

it("persists shared settings edits and untouched defaults for one alias", async () => {
  const server = createServer([
    makeEndpoint({ endpoint_id: EP_1, label: "Studio Box A", models: [makeModel({ model_id: MODEL_ID, gateway_alias: ALIAS_1 })] }),
  ]);
  renderTeam();
  await pickSeatModel("lead", "Unsloth Studio · Studio Box A", ALIAS_1);

  const panel = await screen.findByRole("region", { name: "Shared model settings" });
  const saveButton = within(panel).getByRole("button", { name: "Save settings" });
  fireEvent.change(within(panel).getByLabelText("Temperature"), { target: { value: "0.3" } });
  fireEvent.change(within(panel).getByLabelText("Top-k"), { target: { value: "0" } });
  fireEvent.change(within(panel).getByLabelText("Context length"), { target: { value: "65536" } });
  fireEvent.change(within(panel).getByLabelText("Lanes"), { target: { value: "2" } });
  fireEvent.click(saveButton);

  await waitFor(() => {
    expect(server.findRow(EP_1, ALIAS_1)?.model.sampling).toEqual({ temperature: 0.3, top_p: 0.9, top_k: 0, reasoning: "on" });
    expect(server.findRow(EP_1, ALIAS_1)?.model.load_options?.requested).toMatchObject({ context_length: 65536, lanes: 2, gguf_variant: "Q4_K_M" });
    expect(saveButton).toBeDisabled();
  }, { interval: 10 });
  const samplingPuts = server.calls.filter((c) => c.method === "PUT" && c.path.endsWith("/sampling"));
  expect(samplingPuts.length).toBeGreaterThanOrEqual(1);
  for (const put of samplingPuts) {
    expect((put.body as { sampling: Record<string, unknown> }).sampling).toEqual({
      temperature: 0.3, top_p: 0.9, top_k: 0, reasoning: "on",
    });
  }
});

it("keeps shared saved settings open when resetting one seat and submits only the remaining seat", async () => {
  const savedRequest: WireLoadRequest = {
    context_length: 65536,
    lanes: 2,
    gguf_variant: "Q4_K_M",
    cache_type_kv: null,
    speculative_type: null,
    gpu_memory_mode: null,
    llama_extra_args: [],
  };
  const server = createServer([
    makeEndpoint({
      endpoint_id: EP_1,
      label: "Studio Box A",
      models: [makeModel({
        model_id: MODEL_ID,
        gateway_alias: ALIAS_1,
        context_length: 65536,
        parallel_slots: 2,
        sampling: { temperature: 0.3, top_p: 0.9, top_k: 0, reasoning: "on" },
        load_options: {
          requested: savedRequest,
          native_context_length: 131072,
          context_length: 65536,
          parallel_slots: 2,
          gguf_variant: "Q4_K_M",
          speculative_decoding: false,
          server_build: "b5000",
          settings: {},
        },
      })],
    }),
  ]);
  renderTeam();
  await pickSeatModel("lead", "Unsloth Studio · Studio Box A", ALIAS_1);
  await pickSeatModel("worker", "Unsloth Studio · Studio Box A", ALIAS_1);

  const panel = await screen.findByRole("region", { name: "Shared model settings" });
  fireEvent.click(screen.getByRole("button", { name: "Configure lead" }));
  fireEvent.click(screen.getByRole("button", { name: "Use task default" }));
  expect(panel).toHaveTextContent("Shared by worker");
  expect(within(panel).getByLabelText("Temperature")).toHaveValue("0.3");
  expect(within(panel).getByLabelText("Top-k")).toHaveValue("0");

  fireEvent.click(screen.getByRole("button", { name: "Show details" }));
  await screen.findByRole("region", { name: "Run details" });
  fireEvent.click(screen.getByRole("button", { name: "Launch" }));
  await waitFor(() => expect(server.calls.some((c) => c.method === "POST" && c.path === "/run-groups")).toBe(true));
  const submit = server.calls.find((c) => c.method === "POST" && c.path === "/run-groups")!.body as {
    selection: { task_ids: string[] };
    run: { team_lineup: { seats: Record<string, unknown> } };
  };
  expect(submit.selection.task_ids).toEqual([TASK_1]);
  expect(submit.run.team_lineup.seats).toEqual({
    worker: { harness: "grok-build", provider_model_id: ALIAS_1, gateway: "litellm" },
  });
  await expectSubmittedGroups([{ title: "Team One", groupId: GROUP_1 }]);
  const samplingPuts = server.calls.filter((c) => c.method === "PUT" && c.path.endsWith("/sampling"));
  expect(samplingPuts.length).toBeGreaterThanOrEqual(1);
  for (const put of samplingPuts) {
    expect((put.body as { sampling: Record<string, unknown> }).sampling).toEqual({
      temperature: 0.3, top_p: 0.9, top_k: 0, reasoning: "on",
    });
  }
});

it("keeps two endpoints sharing one raw model and an untouched login seat completely isolated", async () => {
  const server = createServer([
    makeEndpoint({ endpoint_id: EP_1, label: "Studio Box A", models: [makeModel({ model_id: MODEL_ID, gateway_alias: ALIAS_1 })] }),
    makeEndpoint({
      endpoint_id: EP_2,
      label: "Studio Box B",
      models: [makeModel({
        model_id: MODEL_ID,
        gateway_alias: ALIAS_2,
        context_length: 16384,
        sampling: { temperature: 0.5, top_p: 0.85, top_k: 20, reasoning: "on" },
        load_options: {
          requested: null,
          native_context_length: 131072,
          context_length: 16384,
          parallel_slots: 1,
          gguf_variant: "Q4_K_M",
          speculative_decoding: false,
          server_build: "b5000",
          settings: {},
        },
      })],
    }),
  ], { includeThird: true });
  renderTeam();
  await pickSeatModel("lead", "Unsloth Studio · Studio Box A", ALIAS_1);
  await pickSeatModel("worker", "Unsloth Studio · Studio Box B", ALIAS_2);

  const panel = await screen.findByRole("region", { name: "Shared model settings" });
  const forms = within(panel).getAllByRole("form");
  expect(forms).toHaveLength(2);
  fireEvent.change(within(forms[0]).getByLabelText("Temperature"), { target: { value: "0.3" } });
  fireEvent.change(within(forms[0]).getByLabelText("Top-k"), { target: { value: "0" } });
  fireEvent.click(within(forms[0]).getByRole("button", { name: "Save settings" }));
  await waitFor(() => {
    expect(server.findRow(EP_1, ALIAS_1)?.model.sampling).toEqual({ temperature: 0.3, top_p: 0.9, top_k: 0, reasoning: "on" });
    expect(within(forms[0]).getByRole("button", { name: "Save settings" })).toBeDisabled();
  });

  expect(within(forms[1]).getByLabelText("Temperature")).toHaveValue("0.5");
  expect(within(forms[1]).getByLabelText("Top-k")).toHaveValue("20");
  expect(server.findRow(EP_2, ALIAS_2)?.model.sampling).toEqual({ temperature: 0.5, top_p: 0.85, top_k: 20, reasoning: "on" });

  fireEvent.click(screen.getByRole("button", { name: "Show details" }));
  await screen.findByRole("region", { name: "Run details" });
  fireEvent.click(screen.getByRole("button", { name: "Launch" }));
  await waitFor(() => expect(server.calls.some((c) => c.method === "POST" && c.path === "/run-groups")).toBe(true));
  const submit = server.calls.find((c) => c.method === "POST" && c.path === "/run-groups")!.body as {
    selection: { task_ids: string[] };
    run: { team_lineup: { seats: Record<string, unknown> } };
  };
  expect(submit.selection.task_ids).toEqual([TASK_1]);
  expect(submit.run.team_lineup.seats).toEqual({
    lead: { harness: "grok-build", provider_model_id: ALIAS_1, gateway: "litellm" },
    worker: { harness: "grok-build", provider_model_id: ALIAS_2, gateway: "litellm" },
  });
  expect(submit.run.team_lineup.seats).not.toHaveProperty("worker-2");
  await expectSubmittedGroups([{ title: "Team One", groupId: GROUP_1 }]);
});

it("preserves unsaved edits across seat switches and joins an in-flight save on submit", async () => {
  const heldList = deferred<Response>();
  const server = createServer([
    makeEndpoint({ endpoint_id: EP_1, label: "Studio Box A", models: [makeModel({ model_id: MODEL_ID, gateway_alias: ALIAS_1 })] }),
  ]);
  let holdNextList = false;
  server.hooks.onSampling = () => {
    holdNextList = true;
    return undefined;
  };
  server.hooks.onListEndpoints = () => {
    if (!holdNextList) return undefined;
    holdNextList = false;
    return heldList.promise;
  };
  renderTeam();
  await pickSeatModel("lead", "Unsloth Studio · Studio Box A", ALIAS_1);
  const panel = await screen.findByRole("region", { name: "Shared model settings" });
  fireEvent.change(within(panel).getByLabelText("Temperature"), { target: { value: "0.3" } });
  fireEvent.change(within(panel).getByLabelText("Top-k"), { target: { value: "0" } });

  fireEvent.click(screen.getByRole("button", { name: "Configure worker" }));
  expect(within(screen.getByRole("region", { name: "Shared model settings" })).getByLabelText("Temperature")).toHaveValue("0.3");
  expect(within(screen.getByRole("region", { name: "Shared model settings" })).getByLabelText("Top-k")).toHaveValue("0");

  fireEvent.click(screen.getByRole("button", { name: "Show details" }));
  await screen.findByRole("region", { name: "Run details" });
  fireEvent.click(within(panel).getByRole("button", { name: "Save settings" }));
  await waitFor(() => expect(server.calls.some((c) => c.method === "PUT")).toBe(true));
  expect(within(panel).getByRole("button", { name: "Saving…" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Launch" }));
  await act(async () => heldList.resolve(Response.json(structuredClone(server.endpoints))));

  await waitFor(() => expect(server.calls.some((c) => c.method === "POST" && c.path === "/run-groups")).toBe(true));
  expect(server.calls.filter((c) => c.method === "POST" && c.path.endsWith("/load"))).toHaveLength(0);
  expect(server.calls.filter((c) => c.method === "PUT")).toHaveLength(1);
  const submit = server.calls.find((c) => c.method === "POST" && c.path === "/run-groups")!.body as {
    selection: { task_ids: string[] };
  };
  expect(submit.selection.task_ids).toEqual([TASK_1]);
  await expectSubmittedGroups([{ title: "Team One", groupId: GROUP_1 }]);
});

it("refuses competing Studio models on one endpoint within one task, but allows them across separate tasks", async () => {
  const server = createServer([
    makeEndpoint({
      endpoint_id: EP_1,
      label: "Studio Box A",
      models: [
        makeModel({ model_id: MODEL_ID, gateway_alias: ALIAS_1 }),
        makeModel({ model_id: OTHER_MODEL_ID, gateway_alias: ALIAS_1_ALT, loaded: false }),
      ],
    }),
  ]);
  renderTeam();
  await pickSeatModel("lead", "Unsloth Studio · Studio Box A", ALIAS_1);
  await pickSeatModel("worker", "Unsloth Studio · Studio Box A", ALIAS_1_ALT);
  fireEvent.click(screen.getByRole("button", { name: "Show details" }));
  await screen.findByRole("region", { name: "Run details" });
  fireEvent.click(screen.getByRole("button", { name: "Launch" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("one model at a time");
  expect(server.calls.some((c) => c.method === "PUT" || (c.method === "POST" && c.path === "/run-groups"))).toBe(false);

  cleanup();
  server.calls.length = 0;
  renderTeam([
    { id: TASK_1, title: "Task One", version: 1, tags: ["team-harness"] },
    { id: TASK_2, title: "Task Two", version: 1, tags: ["team-harness"] },
  ]);
  await pickSeatModel("lead", "Unsloth Studio · Studio Box A", ALIAS_1);
  fireEvent.click(screen.getByRole("button", { name: "Task Two · v1" }));
  await pickSeatModel("lead", "Unsloth Studio · Studio Box A", ALIAS_1_ALT);
  fireEvent.click(screen.getByRole("button", { name: "Show details" }));
  await screen.findByRole("region", { name: "Run details" });
  fireEvent.click(screen.getByRole("button", { name: "Launch" }));

  await waitFor(() => expect(server.calls.filter((c) => c.method === "POST" && c.path === "/run-groups")).toHaveLength(2));
  const submits = server.calls.filter((c) => c.method === "POST" && c.path === "/run-groups");
  expect(submits.map((c) => (c.body as { selection: { task_ids: string[] } }).selection.task_ids)).toEqual([[TASK_1], [TASK_2]]);
  await expectSubmittedGroups([
    { title: "Task One", groupId: GROUP_1 },
    { title: "Task Two", groupId: GROUP_2 },
  ]);
});

it("keeps edits and blocks submission on sampling 500, 409 hold, load 500, and failed load state", async () => {
  const server = createServer([
    makeEndpoint({ endpoint_id: EP_1, label: "Studio Box A", models: [makeModel({ model_id: MODEL_ID, gateway_alias: ALIAS_1 })] }),
  ]);
  renderTeam();
  await pickSeatModel("lead", "Unsloth Studio · Studio Box A", ALIAS_1);
  const panel = await screen.findByRole("region", { name: "Shared model settings" });
  fireEvent.change(within(panel).getByLabelText("Temperature"), { target: { value: "0.3" } });
  fireEvent.change(within(panel).getByLabelText("Context length"), { target: { value: "65536" } });
  fireEvent.click(screen.getByRole("button", { name: "Show details" }));
  await screen.findByRole("region", { name: "Run details" });

  server.hooks.onSampling = () => Response.json({ detail: "Synthetic sampling failure" }, { status: 500 });
  fireEvent.click(screen.getByRole("button", { name: "Launch" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Model settings were not applied");
  expect(within(panel).getByLabelText("Temperature")).toHaveValue("0.3");
  expect(server.calls.some((c) => c.method === "POST" && c.path === "/run-groups")).toBe(false);

  server.hooks.onSampling = () => Response.json({ detail: "1 unfinished run(s) froze current sampling" }, { status: 409 });
  fireEvent.click(within(panel).getByRole("button", { name: "Save settings" }));
  await waitFor(() => expect(within(panel).getByRole("status")).toHaveTextContent("unfinished run(s)"));

  server.hooks.onSampling = undefined;
  server.hooks.onLoad = () => Response.json({ detail: "Synthetic load failure" }, { status: 500 });
  fireEvent.click(screen.getByRole("button", { name: "Launch" }));
  await waitFor(() => expect(within(panel).getByRole("status")).toHaveTextContent("Synthetic load failure"));
  expect(within(panel).getByLabelText("Context length")).toHaveValue(65536);

  server.hooks.onLoad = () => Response.json({ state: "failed", error: "OOM during load" });
  fireEvent.click(screen.getByRole("button", { name: "Launch" }));
  await waitFor(() => expect(within(panel).getByRole("status")).toHaveTextContent("OOM during load"));
  expect(server.calls.some((c) => c.method === "POST" && c.path === "/run-groups")).toBe(false);
});

/** A new Launch click after a rotation must never send the old alias. */
async function launchRefreshedTeam(server: ReturnType<typeof createServer>) {
  expect(screen.queryByRole("region", { name: "Run details" })).toBeNull();
  const launch = screen.getByRole("button", { name: "Launch" });
  expect(launch).toBeEnabled();
  fireEvent.click(launch);
  expect(launch).toBeDisabled();
  await expectSubmittedGroups([{ title: "Team One", groupId: GROUP_1 }]);
  const groups = server.calls.filter((call) => call.method === "POST" && call.path === "/run-groups");
  expect(groups.map((call) => call.body)).toMatchObject([{
    run: { team_lineup: { seats: { lead: { provider_model_id: ALIAS_1_V2 } } } },
  }]);
}

it("rekeys a rotated alias during launch, stops the stale launch, and sends the refreshed model on retry", async () => {
  const server = createServer([
    makeEndpoint({ endpoint_id: EP_1, label: "Studio Box A", models: [makeModel({ model_id: MODEL_ID, gateway_alias: ALIAS_1 })] }),
  ], { includeThird: true });
  server.hooks.onLoad = (epId, alias, body) => {
    const row = server.findRow(epId, alias);
    if (row?.model.load_options) {
      row.model.loaded = true;
      row.model.context_length = body.context_length;
      row.model.parallel_slots = body.lanes;
      row.model.load_options.requested = structuredClone(body);
    }
    return Response.json({ state: "loading" });
  };
  server.hooks.onLoadProgress = () => {
    server.rotateAlias(EP_1, MODEL_ID, ALIAS_1_V2);
    return Response.json({ state: "loaded" });
  };
  renderTeam();
  await pickSeatModel("lead", "Unsloth Studio · Studio Box A", ALIAS_1);
  const panel = await screen.findByRole("region", { name: "Shared model settings" });
  fireEvent.change(within(panel).getByLabelText("Context length"), { target: { value: "65536" } });
  fireEvent.click(screen.getByRole("button", { name: "Show details" }));
  await screen.findByRole("region", { name: "Run details" });
  fireEvent.click(screen.getByRole("button", { name: "Launch" }));
  await waitFor(() => {
    expect(server.calls.some((c) => c.method === "POST" && c.path.endsWith("/load"))).toBe(true);
    expect(streamSubjects()).toContain(`endpoints:${USER_ID}`);
    expect(screen.getByText("A self-hosted model is reloading; wait for it to finish before launching.")).toBeVisible();
  });
  await act(async () => {
    markReady();
    emitChange([`endpoints:${USER_ID}`]);
  });

  expect(await screen.findByRole("alert")).toHaveTextContent("Model variant updated. Review the refreshed selection and retry launch.");
  expect(server.calls.some((c) => c.method === "POST" && c.path === "/run-groups")).toBe(false);
  expect(screen.getByRole("region", { name: "Shared model settings" })).toHaveTextContent(ALIAS_1_V2);
  expect(screen.getByRole("region", { name: "Shared model settings" })).not.toHaveTextContent(new RegExp(`\\b${ALIAS_1}\\b(?!-v2)`));
  await launchRefreshedTeam(server);
});

it("includes a selected self-hosted judge in shared controls and keeps its alias rotation isolated from seats", async () => {
  const server = createServer([
    makeEndpoint({ endpoint_id: EP_1, label: "Studio Box A", models: [
      makeModel({ model_id: MODEL_ID, gateway_alias: ALIAS_1 }),
      makeModel({ model_id: OTHER_MODEL_ID, gateway_alias: ALIAS_1_ALT, loaded: false }),
    ] }),
    makeEndpoint({ endpoint_id: EP_2, label: "Studio Box B", models: [makeModel({ model_id: MODEL_ID, gateway_alias: ALIAS_2 })] }),
  ], { includeJudge: true });
  renderTeam();
  await pickSeatModel("lead", "Unsloth Studio · Studio Box A", ALIAS_1);
  const judgeSelect = await screen.findByRole("combobox", { name: /^judge\b(?! model)/ });
  fireEvent.change(judgeSelect, { target: { value: "self-hosted" } });
  const judgeModel = await screen.findByRole("combobox", { name: /^judge model/ });
  fireEvent.change(judgeModel, { target: { value: ALIAS_2 } });

  const panel = await screen.findByRole("region", { name: "Shared model settings" });
  expect(within(panel).getAllByRole("form")).toHaveLength(2);
  expect(panel).toHaveTextContent("Shared by lead");
  expect(panel).toHaveTextContent("Shared by judge");

  // Competing Studio models between seat and judge on EP_1 are refused before saving either.
  fireEvent.change(judgeModel, { target: { value: ALIAS_1_ALT } });
  fireEvent.click(screen.getByRole("button", { name: "Show details" }));
  await screen.findByRole("region", { name: "Run details" });
  fireEvent.click(screen.getByRole("button", { name: "Launch" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("one model at a time");
  expect(server.calls.some((c) => c.method === "PUT" || (c.method === "POST" && c.path === "/run-groups"))).toBe(false);

  // Rotating the judge's alias on EP_2 updates judge only, leaving lead on EP_1 untouched.
  fireEvent.change(judgeModel, { target: { value: ALIAS_2 } });
  fireEvent.click(screen.getByRole("button", { name: "Show details" }));
  await screen.findByRole("region", { name: "Run details" });
  server.hooks.onLoad = (epId, alias, body) => {
    const row = server.findRow(epId, alias);
    if (epId === EP_2 && row?.model.load_options) {
      row.model.loaded = true;
      row.model.context_length = body.context_length;
      row.model.parallel_slots = body.lanes;
      row.model.load_options.requested = structuredClone(body);
      return Response.json({ state: "loading" });
    }
    return undefined;
  };
  server.hooks.onLoadProgress = (epId) => {
    if (epId === EP_2) server.rotateAlias(EP_2, MODEL_ID, `${ALIAS_2}-v2`);
    return Response.json({ state: "loaded" });
  };
  const judgeForm = within(panel).getAllByRole("form")[1];
  fireEvent.change(within(judgeForm).getByLabelText("Context length"), { target: { value: "65536" } });
  fireEvent.click(screen.getByRole("button", { name: "Launch" }));
  await waitFor(() => {
    expect(server.calls.some((c) => c.method === "POST" && c.path === `/settings/endpoints/${EP_2}/models/${ALIAS_2}/load`)).toBe(true);
    expect(streamSubjects()).toContain(`endpoints:${USER_ID}`);
    expect(screen.getByText("A self-hosted model is reloading; wait for it to finish before launching.")).toBeVisible();
  });
  await act(async () => {
    markReady();
    emitChange([`endpoints:${USER_ID}`]);
  });
  expect(await screen.findByRole("alert")).toHaveTextContent("Model variant updated");
  expect(server.calls.some((c) => c.method === "POST" && c.path === "/run-groups")).toBe(false);
  expect(screen.getByRole("region", { name: "Shared model settings" })).toHaveTextContent(`${ALIAS_2}-v2`);
  expect(screen.getByRole("button", { name: "Configure lead" })).toHaveTextContent("Unsloth Studio · Studio Box A");
  expect(server.findRow(EP_1, ALIAS_1)?.model.gateway_alias).toBe(ALIAS_1);

  fireEvent.change(judgeModel, { target: { value: ALIAS_1 } });
  await waitFor(() => expect(within(panel).getAllByRole("form")).toHaveLength(1));
  expect(panel).toHaveTextContent("Shared by lead, judge");
  expect(server.findRow(EP_2, `${ALIAS_2}-v2`)?.model.sampling).toEqual({ temperature: 0.7, top_p: 0.9, top_k: 40, reasoning: "on" });
});

it("gates non-Studio sampling edits until saved and hides shared settings in start.sh mode", async () => {
  createServer([
    makeEndpoint({
      endpoint_id: EP_PLAIN,
      label: "Tunnel Box",
      server_kind: "vllm",
      models: [makeModel({ model_id: MODEL_ID, gateway_alias: ALIAS_PLAIN, load_options: null })],
    }),
  ]);
  /** Wrap TeamSetup in StartShSetup to test switching into and out of start.sh mode. */
  function Page() {
    const [on, setOn] = useState(false);
    return (
      <StartShSetup taskId={TASK_1} contributorId={USER_ID} devUserId={USER_ID} on={on} onToggle={setOn}
        start={vi.fn(async () => {})} disabled={false} refusal={null}>
        {(startSh) => (
          <TeamSetup devUserId={USER_ID} startSh={startSh} source={{ kind: "custom", id: "55555555-5555-4555-8555-555555555555" }}
            tasks={[{ id: TASK_1, title: "Team One", version: 1, tags: ["team-harness"] }]}>
            <button>Ordinary</button>
          </TeamSetup>
        )}
      </StartShSetup>
    );
  }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  render(<LiveQueryProvider client={client}><Page /></LiveQueryProvider>);
  await pickSeatModel("lead", "vLLM · Tunnel Box", ALIAS_PLAIN);

  const panel = await screen.findByRole("region", { name: "Shared model settings" });
  expect(within(panel).getByRole("button", { name: "Save sampling" })).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Show details" }));
  await screen.findByRole("region", { name: "Run details" });
  fireEvent.change(within(panel).getByLabelText("Temperature"), { target: { value: "0.4" } });
  expect(screen.getByRole("button", { name: "Launch" })).toBeDisabled();
  expect(screen.getByText(/has an unsaved edit/i)).toBeVisible();

  fireEvent.click(await screen.findByRole("checkbox", { name: "Run the package's start.sh" }));
  expect(screen.queryByRole("region", { name: "Shared model settings" })).toBeNull();
  fireEvent.click(screen.getByRole("checkbox", { name: "Run the package's start.sh" }));
  expect(await screen.findByRole("region", { name: "Shared model settings" })).toHaveTextContent(ALIAS_PLAIN);
});

it("shows disconnected badge without inventing a client gate and hides revoked Studio load controls", async () => {
  const server = createServer([
    makeEndpoint({
      endpoint_id: EP_1,
      label: "Down Box",
      status: "connected",
      models: [makeModel({ model_id: MODEL_ID, gateway_alias: ALIAS_1 })],
    }),
    makeEndpoint({
      endpoint_id: EP_2,
      label: "Revoked Box",
      status: "revoked",
      revoked_at: NOW,
      models: [makeModel({ model_id: MODEL_ID, gateway_alias: ALIAS_2 })],
    }),
  ]);
  const client = renderTeam();
  await pickSeatModel("lead", "Unsloth Studio · Down Box", ALIAS_1);
  expect(await screen.findByRole("region", { name: "Shared model settings" })).toBeVisible();
  expect(screen.queryByText("Revoked Box")).toBeNull();

  server.endpoints[0].status = "disconnected";
  await act(async () => {
    await client.invalidateQueries();
  });
  expect(await screen.findByText("disconnected")).toBeVisible();
});

it("recovers a rotated alias on 3a-i manual save without showing an owner key, retrying writes, or touching worker", async () => {
  const credOr = "d55e7ccb-483e-4756-bf4e-2978300f0178";
  const server = createServer([
    makeEndpoint({ endpoint_id: EP_1, label: "Studio Box A", models: [makeModel({ model_id: MODEL_ID, gateway_alias: ALIAS_1 })] }),
    makeEndpoint({ endpoint_id: EP_2, label: "Studio Box B", models: [makeModel({ model_id: MODEL_ID, gateway_alias: ALIAS_2 })] }),
  ]);
  const origFetch = globalThis.fetch;
  let detailCalls = 0;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const raw = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
    if (raw.includes(`/settings/endpoints/${EP_1}`) && (init?.method ?? "GET").toUpperCase() === "GET") {
      detailCalls += 1;
    }
    const res = await origFetch(input, init);
    if (raw.includes("/agents") && !raw.includes("/catalog")) {
      const payload = await res.json();
      payload.items = payload.items.map((item: Record<string, unknown>) => ({
        ...item,
        model_routes: [{
          provider: "openrouter",
          credential_id: credOr,
          credential_label: "Lab OR",
          gateway: "litellm",
          catalog: { state: "gateway_proven", freshness: "fresh", choices: ["vendor/or-model"], models: [{ provider_model_id: "vendor/or-model", harbor_model_name: "openrouter/vendor/or-model", display_name: "OR Model", is_free: false, available: true, efforts: [] }] },
        }],
      }));
      return Response.json(payload);
    }
    return res;
  }));
  server.hooks.onSampling = (epId, alias, body) => {
    const row = server.findRow(epId, alias);
    if (!row) return Response.json({ detail: `Model alias ${alias} not found` }, { status: 404 });
    const next: Record<string, number | string> = {};
    for (const [k, v] of Object.entries(body.sampling)) if (v !== null) next[k] = v;
    row.model.sampling = next;
    server.rotateAlias(EP_1, MODEL_ID, ALIAS_1_V2);
    return Response.json(structuredClone(row.model));
  };
  renderTeam();
  await pickSeatModel("lead", "Unsloth Studio · Studio Box A", ALIAS_1);
  const panel = await screen.findByRole("region", { name: "Shared model settings" });
  fireEvent.change(within(panel).getByLabelText("Temperature"), { target: { value: "0.3" } });
  fireEvent.change(within(panel).getByLabelText("Top-k"), { target: { value: "0" } });
  fireEvent.change(within(panel).getByLabelText("Context length"), { target: { value: "65536" } });
  fireEvent.change(within(panel).getByLabelText("Lanes"), { target: { value: "2" } });
  fireEvent.click(screen.getByRole("button", { name: "Show details" }));
  await screen.findByRole("region", { name: "Run details" });

  fireEvent.click(within(panel).getByRole("button", { name: "Save settings" }));
  await waitFor(() => {
    expect(within(panel).getByRole("status")).toHaveTextContent("model not found");
    expect(panel).toHaveTextContent(ALIAS_1_V2);
    expect(screen.queryByRole("region", { name: "Run details" })).toBeNull();
  });
  const route = screen.getByRole("combobox", { name: "grok-build route" }) as HTMLSelectElement;
  expect(route.value).toBe(`self-hosted:endpoint:${EP_1}`);
  expect(route.selectedOptions[0]?.textContent).not.toMatch(/OpenRouter|owner's key/i);
  expect(within(panel).getByLabelText("Temperature")).toHaveValue("0.3");
  expect(within(panel).getByLabelText("Top-k")).toHaveValue("0");
  expect(within(panel).getByLabelText("Context length")).toHaveValue(65536);
  expect(within(panel).getByLabelText("Lanes")).toHaveValue(2);
  expect(screen.getByRole("button", { name: "Configure worker" })).toHaveTextContent("Task default");
  expect(server.findRow(EP_2, ALIAS_2)?.model.gateway_alias).toBe(ALIAS_2);
  expect(server.calls.filter((c) => c.method === "PUT")).toHaveLength(1);
  expect(server.calls.filter((c) => c.method === "POST" && c.path.endsWith("/load"))).toHaveLength(1);
  expect(server.calls.some((c) => c.method === "POST" && c.path === "/run-groups")).toBe(false);
  expect(detailCalls).toBeLessThanOrEqual(1);
  await launchRefreshedTeam(server);
});

it("keeps bound server route during 3a-iv manual load rotation, refreshes once on live event, and drops stale run details", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    const server = createServer([
      makeEndpoint({ endpoint_id: EP_1, label: "Studio Box A", models: [makeModel({ model_id: MODEL_ID, gateway_alias: ALIAS_1 })] }),
      makeEndpoint({ endpoint_id: EP_2, label: "Studio Box B", models: [makeModel({ model_id: MODEL_ID, gateway_alias: ALIAS_2 })] }),
    ]);
    let progressCalls = 0;
    server.hooks.onLoad = (epId, alias, body) => {
      const row = server.findRow(epId, alias);
      if (row?.model.load_options) {
        row.model.loaded = true;
        row.model.context_length = body.context_length;
        row.model.parallel_slots = body.lanes;
        row.model.load_options.requested = structuredClone(body);
      }
      server.rotateAlias(EP_1, MODEL_ID, ALIAS_1_V2);
      return Response.json({ state: "loading" }, { status: 202 });
    };
    server.hooks.onLoadProgress = () => {
      progressCalls += 1;
      return Response.json({ detail: `Model alias ${ALIAS_1} not found` }, { status: 404 });
    };
    const origFetch = globalThis.fetch;
    let detailCalls = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const raw = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (raw.includes(`/settings/endpoints/${EP_1}`) && !raw.includes("/models/") && (init?.method ?? "GET").toUpperCase() === "GET") {
        detailCalls += 1;
      }
      return origFetch(input, init);
    }));
    renderTeam();
    await pickSeatModel("lead", "Unsloth Studio · Studio Box A", ALIAS_1);
    const panel = await screen.findByRole("region", { name: "Shared model settings" });
    fireEvent.change(within(panel).getByLabelText("Temperature"), { target: { value: "0.3" } });
    fireEvent.change(within(panel).getByLabelText("Top-k"), { target: { value: "0" } });
    fireEvent.change(within(panel).getByLabelText("Context length"), { target: { value: "65536" } });
    fireEvent.change(within(panel).getByLabelText("Lanes"), { target: { value: "2" } });
    fireEvent.click(screen.getByRole("button", { name: "Show details" }));
    await screen.findByRole("region", { name: "Run details" });

    fireEvent.click(within(panel).getByRole("button", { name: "Save settings" }));
    await waitFor(() => {
      expect(server.calls.some((c) => c.method === "POST" && c.path.endsWith("/load"))).toBe(true);
      expect(streamSubjects()).toContain(`endpoints:${USER_ID}`);
      expect((panel.querySelector("button[type='submit']") as HTMLButtonElement | null)?.textContent).toBe("Saving…");
    });
    const duringRoute = screen.getByRole("combobox", { name: "grok-build route" }) as HTMLSelectElement;
    expect(duringRoute.value).toBe(`self-hosted:endpoint:${EP_1}`);
    expect(duringRoute.selectedOptions[0]?.textContent).not.toMatch(/OpenRouter|owner's key/i);

    await act(async () => {
      markReady();
      emitChange([`endpoints:${USER_ID}`]);
    });
    await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    await act(async () => { await vi.advanceTimersByTimeAsync(2_000); });
    await act(async () => { await vi.advanceTimersByTimeAsync(4_000); });
    await waitFor(() => {
      expect(within(panel).getByRole("status")).toHaveTextContent(`Model alias ${ALIAS_1} not found`);
      expect(panel).toHaveTextContent(ALIAS_1_V2);
      expect(screen.queryByRole("region", { name: "Run details" })).toBeNull();
    });
    expect(progressCalls).toBe(4);
    expect(detailCalls).toBeLessThanOrEqual(1);
    expect(server.calls.filter((c) => c.method === "PUT")).toHaveLength(1);
    expect(server.calls.filter((c) => c.method === "POST" && c.path.endsWith("/load"))).toHaveLength(1);
    expect(server.calls.some((c) => c.method === "POST" && c.path === "/run-groups")).toBe(false);
    expect(server.findRow(EP_2, ALIAS_2)?.model.gateway_alias).toBe(ALIAS_2);
    expect(screen.getByRole("button", { name: "Configure worker" })).toHaveTextContent("Task default");
    expect(within(panel).getByLabelText("Temperature")).toHaveValue("0.3");
    expect(within(panel).getByLabelText("Top-k")).toHaveValue("0");
    expect(within(panel).getByLabelText("Context length")).toHaveValue(65536);
    expect(within(panel).getByLabelText("Lanes")).toHaveValue(2);
    // Only the superseded alias failed. A fresh request can load the new variant.
    delete server.hooks.onLoad;
    delete server.hooks.onLoadProgress;
    await launchRefreshedTeam(server);
  } finally {
    vi.useRealTimers();
  }
});

it("prefers the active alias and retains superseded aliases when grouping one Studio row", () => {
  const activeModel = makeModel({ model_id: MODEL_ID, gateway_alias: ALIAS_1_V2 });
  const endpoints: readonly ModelEndpoint[] = [
    {
      id: EP_1,
      label: "Studio Box A",
      access: "public_url",
      serverKind: "unsloth_studio",
      publicUrl: "https://studio.example.invalid",
      hasUpstreamKey: true,
      anthropicDialect: true,
      status: "connected",
      createdAt: NOW,
      lastSeenAt: NOW,
      lastProbeAt: NOW,
      models: [{
        modelId: activeModel.model_id,
        displayName: activeModel.display_name,
        gatewayAlias: activeModel.gateway_alias,
        harborModelName: activeModel.harbor_model_name,
        supportsTools: true,
        supportsVision: false,
        supportsReasoning: true,
        reasoningEfforts: ["low", "high"],
        defaultReasoningEffort: null,
        contextLength: 32768,
        loaded: true,
        modelFormat: "gguf",
        quantization: "Q4_K_M",
        declaredQuantization: null,
        quantizationSource: "probed",
        quantizationUnrecognized: false,
        trainingContextLength: 131072,
        parameterCount: null,
        sizeBytes: null,
        parallelSlots: 1,
        speculativeDecoding: false,
        serverBuild: "b5000",
        judgeCertified: true,
        judgeCertifiedAt: NOW,
        seenAt: NOW,
        loadOptions: {
          requested: null,
          nativeContextLength: 131072,
          contextLength: 32768,
          parallelSlots: 1,
          ggufVariant: "Q4_K_M",
          speculativeDecoding: false,
          serverBuild: "b5000",
          settings: {},
        },
        sampling: { temperature: 0.7, top_p: 0.9, top_k: 40, reasoning: "on" },
        samplingFields: SAMPLING_FIELDS.map((field) => ({
          name: field.name,
          label: field.label,
          description: field.description,
          kind: field.kind,
          minimum: field.minimum,
          maximum: field.maximum,
          exclusiveMinimum: field.exclusive_minimum,
          protocols: [...field.protocols],
          ...("choices" in field ? { choices: [...field.choices] } : {}),
        })),
      }],
    },
  ];
  const liveModel = endpoints[0].models[0];
  const studioBindings = new Map([
    [ALIAS_1, { endpointId: EP_1, model: { ...liveModel, gatewayAlias: ALIAS_1 } }],
    [ALIAS_1_V2, { endpointId: EP_1, model: liveModel }],
  ]);
  const actions = {
    setSampling: vi.fn(async () => {}),
    load: vi.fn(async () => undefined),
    unload: vi.fn(async () => {}),
    loadProgress: vi.fn(async () => undefined),
  };
  const supersededFirst = collectTeamModelSettings({
    teams: [{ id: TASK_1, title: "Team One" }],
    draft: {
      tasks: {
        [TASK_1]: {
          seats: {
            lead: { harness: "grok-build", providerModelId: ALIAS_1, gateway: "litellm" },
            worker: { harness: "grok-build", providerModelId: ALIAS_1_V2, gateway: "litellm" },
          },
        },
      },
      rounds: 1,
      concurrency: 1,
    },
    judgeBackend: "",
    judgeModel: "",
    endpoints,
    studioBindings,
    actions,
    disabled: false,
  });
  expect(supersededFirst).toHaveLength(1);
  expect(supersededFirst[0].model.gatewayAlias).toBe(ALIAS_1_V2);
  expect(supersededFirst[0].aliases).toEqual([ALIAS_1, ALIAS_1_V2]);
  expect(supersededFirst[0].seats).toEqual(["lead", "worker"]);

  const activeFirst = collectTeamModelSettings({
    teams: [{ id: TASK_1, title: "Team One" }],
    draft: {
      tasks: {
        [TASK_1]: {
          seats: {
            lead: { harness: "grok-build", providerModelId: ALIAS_1_V2, gateway: "litellm" },
            worker: { harness: "grok-build", providerModelId: ALIAS_1, gateway: "litellm" },
          },
        },
      },
      rounds: 1,
      concurrency: 1,
    },
    judgeBackend: "",
    judgeModel: "",
    endpoints,
    studioBindings,
    actions,
    disabled: false,
  });
  expect(activeFirst).toHaveLength(1);
  expect(activeFirst[0].model.gatewayAlias).toBe(ALIAS_1_V2);
  expect(activeFirst[0].aliases).toEqual([ALIAS_1_V2, ALIAS_1]);
  expect(activeFirst[0].seats).toEqual(["lead", "worker"]);
});

it("saves and reconciles through the active alias when a superseded alias and current alias share one Studio row", async () => {
  const server = createServer([
    makeEndpoint({ endpoint_id: EP_1, label: "Studio Box A", models: [makeModel({ model_id: MODEL_ID, gateway_alias: ALIAS_1 })] }),
  ]);
  server.hooks.onLoad = (epId, alias, body) => {
    const row = server.findRow(epId, alias);
    if (!row?.model.load_options) return Response.json({ detail: `Model alias ${alias} not found` }, { status: 404 });
    row.model.loaded = true;
    row.model.context_length = body.context_length;
    row.model.parallel_slots = body.lanes;
    row.model.load_options.requested = structuredClone(body);
    return Response.json({ state: "loading" }, { status: 202 });
  };
  server.hooks.onLoadProgress = () => Response.json({ state: "loaded" });
  const client = renderTeam();
  await pickSeatModel("lead", "Unsloth Studio · Studio Box A", ALIAS_1);

  // Rotate the feed row to ALIAS_1_V2 while lead still retains ALIAS_1.
  server.rotateAlias(EP_1, MODEL_ID, ALIAS_1_V2);
  await act(async () => {
    await client.invalidateQueries();
  });
  await pickSeatModel("worker", "Unsloth Studio · Studio Box A", ALIAS_1_V2);

  const panel = await screen.findByRole("region", { name: "Shared model settings" });
  expect(within(panel).getAllByRole("form")).toHaveLength(1);
  expect(panel).toHaveTextContent("Shared by lead, worker");
  expect(panel).toHaveTextContent(ALIAS_1_V2);
  expect(panel).not.toHaveTextContent(new RegExp(`\\b${ALIAS_1}\\b(?!-v2)`));

  fireEvent.change(within(panel).getByLabelText("Temperature"), { target: { value: "0.3" } });
  fireEvent.change(within(panel).getByLabelText("Context length"), { target: { value: "65536" } });
  fireEvent.click(within(panel).getByRole("button", { name: "Save settings" }));

  await waitFor(() => {
    expect(server.calls.some((c) => c.method === "POST" && c.path.endsWith(`/${ALIAS_1_V2}/load`))).toBe(true);
    expect(streamSubjects()).toContain(`endpoints:${USER_ID}`);
    expect(screen.getByText("A self-hosted model is reloading; wait for it to finish before launching.")).toBeVisible();
  });
  await act(async () => {
    markReady();
    emitChange([`endpoints:${USER_ID}`]);
  });

  await waitFor(() => {
    expect(server.findRow(EP_1, ALIAS_1_V2)?.model.sampling).toMatchObject({ temperature: 0.3 });
    expect(screen.getByRole("region", { name: "Shared model settings" })).toHaveTextContent(ALIAS_1_V2);
  });
  expect(server.calls.filter((c) => c.method === "PUT" && c.path.endsWith(`/${ALIAS_1}/sampling`))).toHaveLength(0);
  expect(server.calls.filter((c) => c.method === "PUT" && c.path.endsWith(`/${ALIAS_1_V2}/sampling`))).toHaveLength(1);
  expect(server.calls.filter((c) => c.method === "POST" && c.path.endsWith(`/${ALIAS_1}/load`))).toHaveLength(0);
  expect(server.calls.filter((c) => c.method === "POST" && c.path.endsWith(`/${ALIAS_1_V2}/load`))).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "Configure lead" }));
  await waitFor(() =>
    expect(screen.getByRole("combobox", { name: "grok-build model" })).toHaveValue(ALIAS_1_V2),
  );
  fireEvent.click(screen.getByRole("button", { name: "Configure worker" }));
  await waitFor(() =>
    expect(screen.getByRole("combobox", { name: "grok-build model" })).toHaveValue(ALIAS_1_V2),
  );
});
