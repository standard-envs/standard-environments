import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ComponentProps, ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { AgentRosterEntry, Credential } from "@/contracts";
import type { JudgeSourceCatalog } from "@/data/client";
import { JUDGE_SOURCE_LEVELS } from "@/data/judge-source-levels.fixture";
import type { CorpusTask, CorpusTaskPage } from "@/data/dataset-client";
import * as datasetApi from "@/data/dataset-client";
import * as agentCatalogApi from "@/data/agent-catalog-client";
import * as api from "@/data/client";
import { queryKeys } from "@/data/hooks";
import { useRunGroup } from "@/data/run-groups-hooks";
import aiderTwoKeysRow from "@/data/__fixtures__/aider-two-openrouter-keys-row.json";
import junieDeferredRow from "@/data/__fixtures__/junie-deferred-row.json";
import { stubAgentRoster } from "@/data/roster.test-support";
import { datasetSource, sourceKey, type RunGroup } from "@/data/run-groups-client";
import * as runGroupsApi from "@/data/run-groups-client";
import * as personNamesApi from "@/data/person-names-client";
import * as skillOverlaysApi from "@/data/skill-overlays-client";
import { launchDraftSlot, readLaunchDraft, writeLaunchDraft } from "@/lib/launch-draft";
import * as zeroReads from "@/lib/zero-reads";

import { BenchmarkRunLauncher, MAX_SUBSET_TASKS, asPickedCards } from "./benchmark-run-launcher";

const DATASET_ID = "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11";
const OTHER_DATASET_ID = "7c2a5b3d-5b2f-5b0f-9a3c-3a1a1c7eab22";
const CREDENTIAL_ID = "d13b3791-bba3-4ba8-a328-ad21f0696510";
const JUDGE_CREDENTIAL_ID = "8b5d42ab-2692-4787-8f92-1bc591dff778";
const EMPTY_GROUP_DETAIL = {
  customBenchmarkId: null,
  trialDataVisible: true,
  totalTaskCount: 1,
  comparisonFingerprint: null,
  comparisonId: null,
  attempts: {
    completeCount: 0,
    scoredCount: 0,
    voidCount: 0,
    unscoredCount: 0,
    failedCount: 0,
    noAnswerCount: 0,
    refusalCount: 0,
    totalCount: 1,
  },
  elapsedSeconds: null,
  costUsd: null,
  harborAggregates: [],
  quotaPaced: null,
  stockout: null,
} as const;

function runGroup(overrides: Partial<RunGroup> = {}): RunGroup {
  return {
    ...EMPTY_GROUP_DETAIL,
    groupId: "63e9790c-66c5-489b-90de-09fe18ed07fa",
    datasetId: DATASET_ID,
    datasetManifestDigest: `sha256:${"a".repeat(64)}`,
    taskSetDigest: `sha256:${"b".repeat(64)}`,
    selectedTaskCount: 1,
    targetCount: 1,
    nAttempts: 1,
    plannedTrialCount: 1,
    submittedBy: "dev-contributor",
    createdAt: "2026-08-31T15:00:00Z",
    environment: "docker",
    targets: [{ harness: "aider", modelName: "openrouter/vendor/model", reasoningEffort: null, modelProvider: null, credentialSource: null, judge: null }],
    children: [],
    progress: {
      queuedCount: 1,
      runningCount: 0,
      placingCount: 0,
      acquiringCapacityCount: 0,
      bootingCount: 0,
      gradingCount: 0,
      agentPlacingCount: 0,
      agentAcquiringCapacityCount: 0,
      agentBootingCount: 0,
      agentRunningCount: 0,
      graderPlacingCount: 0,
      graderAcquiringCapacityCount: 0,
      graderBootingCount: 0,
      graderRunningCount: 0,
      terminalCount: 0,
      succeededCount: 0,
      failedCount: 0,
      cancelledCount: 0,
    },
    ...overrides,
  };
}

const JUDGE_SOURCES: readonly JudgeSourceCatalog[] = [
  {
    id: "codex",
    ...JUDGE_SOURCE_LEVELS["codex"],
    state: "live",
    models: [
      {
        slug: "gpt-5.6-sol",
        efforts: ["low", "ultra"],
        defaultEffort: "low",
      },
    ],
    label: "codex — Codex CLI",
    credentialProvider: "openai",
    credentialKinds: ["oauth_subscription", "api_key"],
    credentialRequired: true,
  },
];

const OPENROUTER_JUDGE_SOURCES: readonly JudgeSourceCatalog[] = [
  {
    id: "openrouter",
    ...JUDGE_SOURCE_LEVELS["openrouter"],
    state: "static",
    models: [{ slug: "openai/gpt-5", efforts: [] }],
    label: "OpenRouter",
    credentialProvider: "openrouter",
    credentialKinds: ["api_key"],
    credentialRequired: true,
  },
];

function judgeCredential(id: string, label: string): Credential {
  return {
    id,
    provider: "openai",
    kind: "oauth_subscription",
    label,
    fingerprint: `sha256:${id}`,
    hint: "auth.json",
    credentialSource: "byo_oauth",
    health: "valid",
    usable: true,
    isDefault: false,
    createdAt: "2026-08-31T12:00:00Z",
    // As routers/settings.py `_read` serves every subscription row (442).
    defaultMaxConcurrency: 2,
  };
}

function runCredential(
  provider: Credential["provider"] = "openrouter",
): Credential {
  return {
    id: CREDENTIAL_ID,
    provider,
    kind: "api_key",
    label: "run credential",
    fingerprint: `sha256:${CREDENTIAL_ID}`,
    hint: "sk-or-…live",
    credentialSource: "byo_api_key",
    health: "valid",
    usable: true,
    isDefault: true,
    createdAt: "2026-08-31T12:00:00Z",
  };
}

function task(index: number): CorpusTask {
  return {
    id: `${String(index).padStart(8, "0")}-ccea-4887-b7f7-d8e53cd0d2f3`,
    org: "apex-agents",
    name: `apex-${index}`,
    title: `Task ${index}`,
    domain: "finance",
    category: null,
    difficulty: "hard",
    state: "accepted",
    version: 1,
    digest: `sha256:${String(index).repeat(64).slice(0, 64)}`,
    tags: [],
    appSlugs: [],
    createdAt: "2026-08-21T12:00:00Z",
    provenance: "benchmark_reference",
  };
}

/** Edit the version field and move focus to commit the pin. */
async function typeHarnessVersion(user: ReturnType<typeof userEvent.setup>, input: HTMLElement, version: string) {
  await user.clear(input);
  await user.type(input, version);
  await user.tab();
}

function rosterEntry(): AgentRosterEntry {
  return {
    name: "aider",
    state: "available",
    credentialProvider: "openrouter",
    credentialKinds: ["api_key"],
    satisfyingCredentialId: CREDENTIAL_ID,
    satisfyingCredentialSource: "byo_api_key",
    routing: {
      classification: "shared-routing",
      routingMechanism: "resolved_model_connection",
      acceptedProviders: ["openrouter"],
      modelNameSeparator: "/",
      credentialChannel: "model_connection",
      sourceSha256: "fixture-proof",
      evidenceFreshness: "fresh",
    },
    modelCatalog: {
      state: "credential_derived",
      choices: ["vendor/model"],
      freshness: "fresh",
      models: [
        {
          providerModelId: "vendor/model",
          harborModelName: "openrouter/vendor/model",
          displayName: "Vendor model",
          contextLength: 32_000,
          efforts: [],
          inputModalities: ["text"],
          outputModalities: ["text"],
          supportedParameters: [],
          price: null,
          isFree: false,
          available: true,
        },
      ],
      providerTotal: 1,
      truncated: false,
    },
  };
}

/** Serve a versioned Codex card on a native sign-in, with the standard judges. */
function stubCodexVersionRoster() {
  const base = rosterEntry();
  const row: AgentRosterEntry = {
    ...base,
    name: "codex",
    credentialProvider: "openai",
    credentialKinds: ["oauth_subscription"],
    satisfyingCredentialSource: "byo_oauth",
    routing: { ...base.routing!, classification: "subscription-cli", acceptedProviders: ["openai"] },
    modelCatalog: {
      ...base.modelCatalog,
      choices: ["openai/gpt-6-luna"],
      models: [{
        ...base.modelCatalog.models![0]!,
        providerModelId: "gpt-6-luna",
        harborModelName: "openai/gpt-6-luna",
        displayName: "GPT-6 Luna",
      }],
      userListed: true,
    },
    harnessVersions: {
      versions: ["0.156.1", "0.155.0"],
      newestVersion: "0.156.1",
      syncedAt: "2026-09-23T20:00:00Z",
    },
  };
  vi.mocked(api.fetchCredentials).mockResolvedValue([
    { ...runCredential("openai"), kind: "oauth_subscription", credentialSource: "byo_oauth" },
    judgeCredential("f170263d-a7da-4471-9eb4-97d1972ba455", "first judge"),
    judgeCredential(JUDGE_CREDENTIAL_ID, "chosen judge"),
  ]);
  return { ...stubAgentRoster({ items: [row] }), row };
}

async function renderLauncher(
  datasetId = DATASET_ID,
  devUserId = "dev-contributor",
  selectLocalDocker = true,
  extra: Partial<ComponentProps<typeof BenchmarkRunLauncher>> = {},
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const view = render(
    <BenchmarkRunLauncher
      source={datasetSource(datasetId)}
      devUserId={devUserId}
      {...extra}
    />,
    { wrapper: Wrapper },
  );
  if (selectLocalDocker) {
    // Lanes come from the server registry, so the radios render after the
    // readiness query resolves (PR 248).
    fireEvent.click(await view.findByRole("radio", { name: "Local Docker" }));
  }
  return { ...view, client };
}


/** Mirrors the API's `RunGroupLaneReadinessRead` (services/api/.../routers/run_groups.py). */
function laneReadiness(
  overrides: Partial<Record<"docker" | "gcpbatch", string | null>> = {},
) {
  const rows = [
    ["docker", "Local Docker", "this worker (docker or gke)"],
    ["gcpbatch", "GCP Batch", "GCP Batch (private VM pair)"],
  ] as const;
  return {
    lanes: rows.map(([provider, label, description]) => {
      const reason = overrides[provider] ?? null;
      return {
        provider,
        label,
        description,
        acceptsDrafts: true,
        ready: reason === null,
        reason,
      };
    }),
  };
}

beforeEach(() => {
  vi.spyOn(runGroupsApi, "fetchRunGroupLaneReadiness").mockResolvedValue(
    laneReadiness(),
  );
  vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue(JUDGE_SOURCES);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([
    runCredential(),
    judgeCredential("f170263d-a7da-4471-9eb4-97d1972ba455", "first judge"),
    judgeCredential(JUDGE_CREDENTIAL_ID, "chosen judge"),
  ]);
  // The vault's endpoint list, for the studio load/unload controls.
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  vi.spyOn(skillOverlaysApi, "fetchSkillOverlays").mockResolvedValue([]);
  vi.spyOn(personNamesApi, "fetchPersonNames").mockResolvedValue(new Map());
});

afterEach(() => {
  vi.restoreAllMocks();
  window.localStorage.clear();
});

const comparisonOf = (count: number) => ({
  comparisonId: "c0ffee00-0000-4000-8000-000000000001",
  groups: Array.from({ length: count }, () => runGroup()),
});

/** Deferred placeholders as `_deferred_catalog` writes them (services/agents.py). */
function deferredRow(row: typeof aiderTwoKeysRow) {
  const placeholder = { state: row.model_catalog.state, choices: [] };
  return {
    ...row,
    model_catalog: placeholder,
    credential_choices: row.credential_choices.map((choice) => ({
      ...choice,
      model_catalog: placeholder,
    })),
  };
}

/** `GET /agents` as the API answers it: the deferred list, or one full row per `agent=`. */
function serveAgents(list: readonly unknown[], full: readonly { name: string }[]) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      const query = new URL(url, "http://api.test");
      if (!query.pathname.endsWith("/agents")) return Response.json({}, { status: 404 });
      const agent = query.searchParams.get("agent");
      const items = agent ? full.filter((row) => row.name === agent) : list;
      return Response.json({
        items,
        total: items.length,
        limit: 500,
        offset: 0,
        ...(agent ? {} : { models_deferred: true }),
      });
    }),
  );
}

describe("BenchmarkRunLauncher", () => {
  it("lists every readable harness when one served row is unreadable, junie among them", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    const future = {
      ...junieDeferredRow,
      name: "future-agent",
      routing: { ...junieDeferredRow.routing, classification: "federated" },
    };
    serveAgents([junieDeferredRow, future, deferredRow(aiderTwoKeysRow)], [aiderTwoKeysRow]);
    await renderLauncher();

    expect(await screen.findByRole("option", { name: /^aider/ })).toBeEnabled();
    expect(screen.getByRole("option", { name: /^junie/ })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: /^future-agent — roster row unreadable/ })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Retry harnesses" })).toBeNull();
    expect(screen.queryByText(/OpenRouter requires complete live catalog metadata/)).toBeNull();
  });

  it("offers the credential choice when aider has two OpenRouter keys and no default", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    vi.spyOn(api, "fetchCredentials").mockResolvedValue(
      aiderTwoKeysRow.credential_choices.map((choice) => ({
        ...runCredential(),
        id: choice.credential_id,
        label: choice.label,
        fingerprint: `sha256:${choice.credential_id}`,
        isDefault: false,
      })),
    );
    serveAgents([deferredRow(aiderTwoKeysRow)], [aiderTwoKeysRow]);
    const user = userEvent.setup();
    await renderLauncher();

    await screen.findByRole("option", { name: /^aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");

    const route = await screen.findByRole("combobox", { name: "aider route" });
    expect(within(route).getByRole("option", { name: "choose a credential…" })).toBeDisabled();
    expect(within(route).getByRole("option", { name: /key-5/ })).toBeEnabled();
    expect(within(route).getByRole("option", { name: /key-4/ })).toBeEnabled();
    expect(screen.queryByText(/OpenRouter requires complete live catalog metadata/)).toBeNull();
  });

  it("keeps the retained gateway canary launchable outside the live proxy list", async () => {
    const gateway = {
      ...rosterEntry(),
      name: "grok-build",
      credentialProvider: undefined,
      credentialKinds: [],
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      routing: {
        ...rosterEntry().routing,
        classification: "adapter-routing" as const,
        routingMechanism: "agent_env" as const,
        gatewaySmokeProven: true,
        gatewaySmokeModel: "openrouter/inclusionai/ling-3.0-flash-fin:free",
      },
      modelCatalog: {
        state: "gateway_proven" as const,
        choices: ["openai/gpt-5-mini"],
      },
      gatewayModels: {
        state: "gateway_proven" as const,
        choices: ["openai/gpt-5-mini"],
      },
    } satisfies AgentRosterEntry;
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [gateway],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const user = userEvent.setup();
    await renderLauncher();

    await screen.findByRole("option", { name: /grok-build/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "grok-build",
    );
    // A gateway-only row (no BYO credential path) now uses the same
    // live-searchable combobox junie's credential path does (193).
    await user.click(screen.getByRole("combobox", { name: "grok-build model" }));
    await user.click(
      await screen.findByRole("option", {
        name: /inclusionai\/ling-3\.0-flash-fin:free/,
      }),
    );

    expect(screen.getByRole("button", { name: "Launch run group" })).toBeEnabled();
    expect(screen.queryByText(/no longer in the server roster/i)).toBeNull();
  });

  it("says the gateway lacks a keyless pick, not that the key the roster fills in has no route (PR 2707 r2)", async () => {
    const slot = launchDraftSlot("dev-contributor", sourceKey(datasetSource(DATASET_ID)), "tasks");
    writeLaunchDraft(slot, {
      targets: [{ harness: "aider", providerModelId: "vendor/gone", gateway: "litellm" }],
      rounds: 1, maxConcurrency: null, useActiveSkill: false,
      skillOverlay: { overlayId: "", compare: false }, automaticRetries: 1, runLane: "docker",
      judge: { backend: "", model: "", effort: "", credentialId: "" },
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: [task(1)], total: 1, limit: 500, offset: 0 });
    const list = { ...rosterEntry().modelCatalog, state: "gateway_proven" as const };
    // Review finding shown invalid (PR 2707 r4): retained smoke proof is checked on the server,
    // which sends the platform route only while it holds (agents.py `model_routes`); the client
    // contract carries just `gateway` and this gateway_proven list, beside the sign-in's own routes.
    const row = {
      ...rosterEntry(),
      modelRoutes: [...(rosterEntry().modelRoutes ?? []), { gateway: "litellm" as const, catalog: list }],
      gatewayModels: list,
    } satisfies AgentRosterEntry;
    stubAgentRoster({ items: [row], total: 1, limit: 100, offset: 0 });
    try {
      await renderLauncher();

      expect(
        await screen.findByText("The platform gateway does not offer vendor/gone; pick a model it lists or another key."),
      ).toBeVisible();
      expect(screen.queryByText(/no route for the selected key/)).toBeNull();
    } finally {
      window.sessionStorage.clear();
    }
  });

  it("keeps a card keyless after another card is removed, though the roster filled its key (PR 2707 r4)", async () => {
    const slot = launchDraftSlot("dev-contributor", sourceKey(datasetSource(DATASET_ID)), "tasks");
    const gone = { harness: "aider", providerModelId: "vendor/gone", gateway: "litellm" as const };
    writeLaunchDraft(slot, {
      targets: [gone, gone],
      rounds: 1, maxConcurrency: null, useActiveSkill: false,
      skillOverlay: { overlayId: "", compare: false }, automaticRetries: 1, runLane: "docker",
      judge: { backend: "", model: "", effort: "", credentialId: "" },
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: [task(1)], total: 1, limit: 500, offset: 0 });
    const list = { ...rosterEntry().modelCatalog, state: "gateway_proven" as const };
    const row = {
      ...rosterEntry(),
      modelRoutes: [...(rosterEntry().modelRoutes ?? []), { gateway: "litellm" as const, catalog: list }],
      gatewayModels: list,
    } satisfies AgentRosterEntry;
    stubAgentRoster({ items: [row], total: 1, limit: 100, offset: 0 });
    try {
      await renderLauncher();
      const user = userEvent.setup();
      const removes = await screen.findAllByRole("button", { name: "Remove aider target" });
      await user.click(removes[1]);

      expect(screen.getAllByRole("button", { name: "Remove aider target" })).toHaveLength(1);
      expect(
        await screen.findByText("The platform gateway does not offer vendor/gone; pick a model it lists or another key."),
      ).toBeVisible();
      expect(screen.queryByText(/no route for the selected key/)).toBeNull();
    } finally {
      window.sessionStorage.clear();
    }
  });

  it("saves the filled key a user switches a keyless gateway card to in the draft (PR 2707 r5)", async () => {
    const slot = launchDraftSlot("dev-contributor", sourceKey(datasetSource(DATASET_ID)), "tasks");
    writeLaunchDraft(slot, {
      targets: [{ harness: "aider", providerModelId: "vendor/gone", gateway: "litellm" }],
      rounds: 1, maxConcurrency: null, useActiveSkill: false,
      skillOverlay: { overlayId: "", compare: false }, automaticRetries: 1, runLane: "docker",
      judge: { backend: "", model: "", effort: "", credentialId: "" },
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: [task(1)], total: 1, limit: 500, offset: 0 });
    const list = { ...rosterEntry().modelCatalog, state: "gateway_proven" as const };
    const row = {
      ...rosterEntry(),
      modelRoutes: [...(rosterEntry().modelRoutes ?? []), { gateway: "litellm" as const, catalog: list }],
      gatewayModels: list,
    } satisfies AgentRosterEntry;
    stubAgentRoster({ items: [row], total: 1, limit: 100, offset: 0 });
    try {
      await renderLauncher();
      const user = userEvent.setup();
      await user.selectOptions(await screen.findByRole("combobox", { name: "aider route" }), CREDENTIAL_ID);

      // The roster's fill named this key too, but the user chose it, so the draft keeps it.
      await waitFor(() => expect(readLaunchDraft(slot)?.targets[0]).toMatchObject({ credentialId: CREDENTIAL_ID }));
      expect(readLaunchDraft(slot)?.targets[0]?.gateway).toBeUndefined();
    } finally {
      window.sessionStorage.clear();
    }
  });

  /** A click in the first enabled render launched on no judge, so Launch must wait for the kept judge. */
  it("keeps Launch disabled until the draft's judge is back on the form", async () => {
    const slot = launchDraftSlot("dev-contributor", sourceKey(datasetSource(DATASET_ID)), "tasks");
    writeLaunchDraft(slot, {
      targets: [{ harness: "aider", providerModelId: "vendor/model", credentialId: CREDENTIAL_ID }],
      rounds: 1, maxConcurrency: null, useActiveSkill: false,
      skillOverlay: { overlayId: "", compare: false }, automaticRetries: 1, runLane: "docker",
      judge: { backend: "codex", model: "gpt-5.6-sol", effort: "low", credentialId: JUDGE_CREDENTIAL_ID },
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: [task(1)], total: 1, limit: 500, offset: 0 });
    stubAgentRoster({ items: [rosterEntry()], total: 1, limit: 100, offset: 0 });
    let releaseCatalog: (sources: readonly JudgeSourceCatalog[]) => void = () => undefined;
    vi.mocked(api.fetchJudgeCatalog).mockReturnValue(new Promise((resolve) => { releaseCatalog = resolve; }));
    let credentialWhenEnabled: string | undefined;
    try {
      await renderLauncher();
      const launch = await screen.findByRole("button", { name: "Launch run group" });
      await screen.findByRole("option", { name: /aider/ });
      expect(launch).toBeDisabled();
      releaseCatalog(JUDGE_SOURCES);

      await waitFor(() => {
        expect(launch).toBeEnabled();
        credentialWhenEnabled = (screen.queryByRole("combobox", { name: "judge credential" }) as HTMLSelectElement | null)?.value;
      });

      expect(credentialWhenEnabled).toBe(JUDGE_CREDENTIAL_ID);
    } finally {
      window.sessionStorage.clear();
    }
  });

  it("saves the key a sign-in switch gives a card the roster had filled with it (PR 2707 IkB-)", async () => {
    const keyA = "5f1c2e7a-9b3d-4c8e-a1f0-6d2b7e9c4a13";
    const slot = launchDraftSlot("dev-contributor", sourceKey(datasetSource(DATASET_ID)), "tasks");
    writeLaunchDraft(slot, {
      targets: [
        { harness: "aider", providerModelId: "vendor/model", credentialId: keyA },
        { harness: "aider", providerModelId: "vendor/model" },
      ],
      rounds: 1, maxConcurrency: null, useActiveSkill: false,
      skillOverlay: { overlayId: "", compare: false }, automaticRetries: 1, runLane: "docker",
      judge: { backend: "", model: "", effort: "", credentialId: "" },
    });
    vi.mocked(api.fetchCredentials).mockResolvedValue([
      runCredential(),
      { ...runCredential(), id: keyA, label: "key A", fingerprint: `sha256:${keyA}`, isDefault: false },
    ]);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: [task(1)], total: 1, limit: 500, offset: 0 });
    stubAgentRoster({ items: [rosterEntry()], total: 1, limit: 100, offset: 0 });
    try {
      await renderLauncher();
      const user = userEvent.setup();
      const [route] = await screen.findAllByRole("combobox", { name: "aider route" });
      await user.selectOptions(route!, CREDENTIAL_ID);

      // The second card showed this default key as a fill, but the switch chose it for every card.
      await waitFor(() =>
        expect(readLaunchDraft(slot)?.targets.map((target) => target.credentialId)).toEqual([CREDENTIAL_ID, CREDENTIAL_ID]));
    } finally {
      window.sessionStorage.clear();
    }
  });

  it("keeps only the keys a switch moved, so a card edited while it read keeps its fill out of the draft (PR 2707 review)", () => {
    const filled = { harness: "aider", providerModelId: "vendor/a", gateway: "litellm" as const, credentialId: CREDENTIAL_ID };
    const shown = [filled, { ...filled, harness: "goose" }];
    const picked = shown.map((card) => ({ harness: card.harness, providerModelId: card.providerModelId, gateway: card.gateway }));
    const next = [{ ...shown[0]! }, { ...shown[1]!, harnessVersion: "1.2.0" }];
    expect(asPickedCards(next, shown, picked, [0]).map((card) => card.credentialId)).toEqual([CREDENTIAL_ID, undefined]);
  });

  // Review finding shown invalid: Hsts asked for this test of the existing r5 branch, not a fix, so it
  // fails only when the `keptFill` branch of `asPickedCards` returns an edited card unchanged.
  it("keeps a keyless card keyless when its model changes, though the roster filled its key (PR 2707 Hsts)", async () => {
    const slot = launchDraftSlot("dev-contributor", sourceKey(datasetSource(DATASET_ID)), "tasks");
    writeLaunchDraft(slot, {
      targets: [{ harness: "aider", providerModelId: "vendor/model" }],
      rounds: 1, maxConcurrency: null, useActiveSkill: false,
      skillOverlay: { overlayId: "", compare: false }, automaticRetries: 1, runLane: "docker",
      judge: { backend: "", model: "", effort: "", credentialId: "" },
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: [task(1)], total: 1, limit: 500, offset: 0 });
    stubAgentRoster({ items: [rosterEntry()], total: 1, limit: 100, offset: 0 });
    vi.spyOn(api, "fetchOpenRouterModelSearch").mockResolvedValue({
      items: [{
        providerModelId: "vendor/live-only",
        harborModelName: "openrouter/vendor/live-only",
        displayName: "Vendor live-only model",
        contextLength: 16_000,
        efforts: [],
        inputModalities: ["text"],
        outputModalities: ["text"],
        supportedParameters: [],
        price: null,
        isFree: false,
        available: true,
      }],
      total: 1, limit: 20, offset: 0, providerTotal: 1, freshness: "fresh",
    });
    try {
      await renderLauncher();
      const user = userEvent.setup();
      await user.type(await screen.findByRole("combobox", { name: "aider model" }), "live-only");
      await user.click(await screen.findByRole("option", { name: /Vendor live-only model/ }));

      await waitFor(() =>
        expect(readLaunchDraft(slot)?.targets[0]).toMatchObject({ providerModelId: "vendor/live-only" }));
      expect(readLaunchDraft(slot)?.targets[0]?.credentialId).toBeUndefined();
    } finally {
      window.sessionStorage.clear();
    }
  });

  it("marks a keyless gateway pick a whole list lacks as not offered, though the roster filled its key (PR 2707 Hstw)", async () => {
    const slot = launchDraftSlot("dev-contributor", sourceKey(datasetSource(DATASET_ID)), "tasks");
    writeLaunchDraft(slot, {
      targets: [{ harness: "aider", providerModelId: "vendor/gone", gateway: "litellm" }],
      rounds: 1, maxConcurrency: null, useActiveSkill: false,
      skillOverlay: { overlayId: "", compare: false }, automaticRetries: 1, runLane: "docker",
      judge: { backend: "", model: "", effort: "", credentialId: "" },
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: [task(1)], total: 1, limit: 500, offset: 0 });
    const list = { ...rosterEntry().modelCatalog, state: "gateway_proven" as const };
    const row = {
      ...rosterEntry(),
      modelRoutes: [...(rosterEntry().modelRoutes ?? []), { gateway: "litellm" as const, catalog: list }],
      gatewayModels: list,
    } satisfies AgentRosterEntry;
    stubAgentRoster({ items: [row], total: 1, limit: 100, offset: 0 });
    try {
      await renderLauncher();

      expect(await screen.findByRole("status", { name: "aider model selection" })).toHaveTextContent(
        "Selected model — not offered");
    } finally {
      window.sessionStorage.clear();
    }
  });

  it("accepts a live-search pick outside the embedded roster page as a launch-acceptable target (ticket 169 §2)", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    vi.spyOn(api, "fetchOpenRouterModelSearch").mockResolvedValue({
      items: [
        {
          providerModelId: "vendor/live-only",
          harborModelName: "openrouter/vendor/live-only",
          displayName: "Vendor live-only model",
          contextLength: 16_000,
          efforts: [],
          inputModalities: ["text"],
          outputModalities: ["text"],
          supportedParameters: [],
          price: null,
          isFree: false,
          available: true,
        },
      ],
      total: 1,
      limit: 20,
      offset: 0,
      providerTotal: 1,
      freshness: "fresh",
    });
    const submit = vi
      .spyOn(runGroupsApi, "submitRunGroup")
      .mockResolvedValue(runGroup());
    const user = userEvent.setup();
    await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    await user.type(
      screen.getByRole("combobox", { name: "aider model" }),
      "live-only",
    );
    await user.click(
      await screen.findByRole("option", { name: /Vendor live-only model/ }),
    );

    expect(screen.getByRole("button", { name: "Launch run group" })).toBeEnabled();
    expect(screen.queryByText(/no longer in the server roster/i)).toBeNull();
    expect(screen.queryByText(/^unavailable$/i)).toBeNull();

    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0].run.targets).toEqual([
      { harness: "aider", providerModelId: "vendor/live-only" },
    ]);
  });

  it("looks a delisted target up once per roster refresh, not once per render, after a listing loads (Codex r7)", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [
        {
          ...rosterEntry(),
          modelRoutes: [
            {
              provider: "cheaperinference",
              credentialId: CREDENTIAL_ID,
              credentialLabel: "Personal CI",
              gateway: "litellm",
              catalog: {
                state: "gateway_proven",
                choices: ["cheaperinference/acme-model"],
                freshness: "fresh",
              },
            },
          ],
        },
      ],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const liveOnly = {
      providerModelId: "vendor/live-only",
      harborModelName: "openrouter/vendor/live-only",
      displayName: "Vendor live-only model",
      contextLength: 16_000,
      efforts: [],
      inputModalities: ["text"],
      outputModalities: ["text"],
      supportedParameters: [],
      price: null,
      isFree: false,
      available: true,
    };
    const listing = vi.spyOn(api, "fetchCredentialModels").mockResolvedValue({
      items: [{ ...liveOnly, providerModelId: "acme-model", harborModelName: "cheaperinference/acme-model", displayName: "Acme Model" }],
      total: 1,
      freshness: "fresh",
    });
    const search = vi.spyOn(api, "fetchOpenRouterModelSearch").mockResolvedValue({
      items: [liveOnly],
      total: 1,
      limit: 20,
      offset: 0,
      providerTotal: 1,
      freshness: "fresh",
    });
    const user = userEvent.setup();
    await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    await waitFor(() => expect(listing).toHaveBeenCalledTimes(1));
    await user.type(screen.getByRole("combobox", { name: "aider model" }), "live-only");
    await user.click(await screen.findByRole("option", { name: /Vendor live-only model/ }));

    const lookups = () => search.mock.calls.filter(([params]) => params?.limit === 1).length;
    await waitFor(() => expect(lookups()).toBe(1));
    // An unrelated intent edit re-renders the launcher but is not a roster refresh.
    await user.selectOptions(screen.getByRole("combobox", { name: "Rounds" }), "2");
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
    expect(lookups()).toBe(1);
  });

  it("stacks the launcher from Harness through Launch with one model option and an explicit selection", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const user = userEvent.setup();
    await renderLauncher();

    const launcher = screen.getByRole("region", { name: "Launch benchmark" });
    const harness = await within(launcher).findByRole("combobox", {
      name: "Harness",
    });
    await within(harness).findByRole("option", { name: /aider/ });
    expect(within(launcher).getAllByRole("combobox")[0]).toBe(harness);

    await user.selectOptions(harness, "aider");

    expect(within(launcher).getAllByRole("option", { name: /vendor\/model/ })).toHaveLength(1);
    expect(within(launcher).getByRole("status", { name: "aider model selection" })).toHaveTextContent("vendor/model");
    const model = within(launcher).getByRole("combobox", { name: "aider model" });
    const credential = within(launcher).getByTitle(`Credential ${CREDENTIAL_ID}`);
    const judge = within(launcher).getByRole("combobox", { name: "judge" });
    const rounds = within(launcher).getByRole("combobox", { name: "Rounds" });
    const runOn = within(launcher).getByRole("group", { name: "Run on" });
    const launch = within(launcher).getByRole("button", { name: "Launch run group" });
    const launchSteps = within(launcher).getByRole("group", {
      name: "Benchmark launch steps",
    });
    const precedes = (left: Element, right: Element) =>
      Boolean(left.compareDocumentPosition(right) & Node.DOCUMENT_POSITION_FOLLOWING);

    // Harness, then the credential / route dropdown, then the model list it
    // filters (Dave, 2026-09-16), then the judge.
    expect(precedes(harness, credential)).toBe(true);
    expect(precedes(credential, model)).toBe(true);
    expect(precedes(model, judge)).toBe(true);
    expect(precedes(judge, rounds)).toBe(true);
    expect(precedes(rounds, runOn)).toBe(true);
    expect(precedes(runOn, launch)).toBe(true);
    expect(launchSteps).toHaveClass("grid");
    expect(launchSteps).not.toHaveClass("flex");
    expect(harness.closest('[data-launch-step="harness"]')).not.toBeNull();
    expect(model.closest('[data-launch-step="model"]')).not.toBeNull();
    expect(credential.closest('[data-launch-step="credential"]')).not.toBeNull();
    expect(judge.closest('[data-launch-step="judge"]')).not.toBeNull();
    expect(rounds.closest('[data-launch-step="rounds"]')).not.toBeNull();
    expect(runOn.closest('[data-launch-step="run-on"]')).not.toBeNull();
    expect(launch.closest('[data-launch-step="launch"]')).not.toBeNull();
    expect(
      new Set(
        [harness, model, credential, judge, rounds, runOn, launch].map(
          (element) => element.closest("[data-launch-step]"),
        ),
      ).size,
    ).toBe(7);
    harness.focus();
    await user.tab();
    expect(within(launcher).getByText("Harness compatibility")).toHaveFocus();
    await user.tab();
    expect(model).toHaveFocus();
  });

  it("keeps multi-target harness and model rows paired, removable, and compact", async () => {
    const second = rosterEntry();
    const secondModel = second.modelCatalog.models?.[0];
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [
        rosterEntry(),
        {
          ...second,
          name: "goose",
          modelCatalog: {
            ...second.modelCatalog,
            choices: ["other/model"],
            models: secondModel
              ? [
                  {
                    ...secondModel,
                    providerModelId: "other/model",
                    harborModelName: "openrouter/other/model",
                    displayName: "Other model",
                  },
                ]
              : [],
          },
        },
      ],
      total: 2,
      limit: 100,
      offset: 0,
    });
    const user = userEvent.setup();
    await renderLauncher();

    const harness = await screen.findByRole("combobox", { name: "Harness" });
    await within(harness).findByRole("option", { name: /goose/ });
    await user.selectOptions(harness, "aider");
    await user.selectOptions(harness, "goose");

    const rows = within(
      screen.getByRole("list", { name: "Selected run targets" }),
    ).getAllByRole("listitem");
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).getByRole("combobox", { name: "aider model" })).toBeVisible();
    expect(within(rows[0]).getByRole("button", { name: "Remove aider target" })).toBeVisible();
    expect(within(rows[1]).getByRole("combobox", { name: "goose model" })).toBeVisible();
    expect(within(rows[1]).getByRole("button", { name: "Remove goose target" })).toBeVisible();

    const summaries = screen.getAllByText("Model capabilities");
    expect(summaries).toHaveLength(2);
    // The combobox row also names the context length (ticket 169 §3); only
    // the collapsed "Model capabilities" panel's own copy must stay hidden.
    for (const summary of summaries) {
      const details = summary.closest("details");
      expect(details).not.toBeNull();
      expect(
        within(details as HTMLElement).getByText(/32,000 context/),
      ).not.toBeVisible();
    }

    await user.click(within(rows[0]).getByRole("button", { name: "Remove aider target" }));
    expect(screen.queryByRole("combobox", { name: "aider model" })).not.toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "goose model" })).toBeVisible();
  });

  it("sends a controlled subset sorted, as the server canonicalizes it (Codex, PR 491 r7)", async () => {
    stubAgentRoster({
      items: [
        {
          ...rosterEntry(),
          harnessVersions: {
            versions: ["0.10.0", "0.9.0", "0.8.0", "0.7.0"],
            newestVersion: "0.10.0",
            syncedAt: "2026-09-23T20:00:00Z",
          },
        },
      ],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup").mockResolvedValue(runGroup());
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={client}>
        <BenchmarkRunLauncher
          source={datasetSource(DATASET_ID)}
          devUserId="dev-contributor"
          taskSelection={{ mode: "subset", taskIds: [task(2).id, task(1).id] }}
          selectedTaskCount={2}
          totalTaskCount={2}
        />
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByRole("radio", { name: "Local Docker" }));
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0].selection).toEqual({
      mode: "subset",
      taskIds: [task(1).id, task(2).id],
    });
  });

  // Code review, PR 577: a page that owns the selection could change it mid-launch,
  // which hid the launch's outcome; the launcher now says when one is pending.
  it("tells a controlling page while a launch is in flight", async () => {
    stubAgentRoster({ items: [rosterEntry()], total: 1, limit: 100, offset: 0 });
    vi.spyOn(runGroupsApi, "submitRunGroup").mockReturnValue(new Promise(() => undefined));
    const launching = vi.fn();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={client}>
        <BenchmarkRunLauncher
          source={datasetSource(DATASET_ID)}
          devUserId="dev-contributor"
          taskSelection={{ mode: "subset", taskIds: [task(1).id] }}
          selectedTaskCount={1}
          totalTaskCount={2}
          onLaunchingChange={launching}
        />
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByRole("radio", { name: "Local Docker" }));
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(launching).toHaveBeenLastCalledWith(true));
  });

  // Code review, PR 577: a launcher unmounted mid-launch never said it stopped, so
  // its page kept the launch lock (and Edit and Archive held) until a reload.
  it("releases its page's launch lock when it unmounts mid-launch", async () => {
    stubAgentRoster({ items: [rosterEntry()], total: 1, limit: 100, offset: 0 });
    vi.spyOn(runGroupsApi, "submitRunGroup").mockReturnValue(new Promise(() => undefined));
    const launching = vi.fn();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    const user = userEvent.setup();
    const { unmount } = render(
      <QueryClientProvider client={client}>
        <BenchmarkRunLauncher
          source={datasetSource(DATASET_ID)}
          devUserId="dev-contributor"
          taskSelection={{ mode: "subset", taskIds: [task(1).id] }}
          selectedTaskCount={1}
          totalTaskCount={2}
          onLaunchingChange={launching}
        />
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByRole("radio", { name: "Local Docker" }));
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    await waitFor(() => expect(launching).toHaveBeenLastCalledWith(true));

    unmount();

    expect(launching).toHaveBeenLastCalledWith(false);
  });

  it("refuses a launch with no harness card left (Codex, PR 491 r7)", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [
        {
          ...rosterEntry(),
          harnessVersions: {
            versions: ["0.10.0", "0.9.0", "0.8.0", "0.7.0"],
            newestVersion: "0.10.0",
            syncedAt: "2026-09-23T20:00:00Z",
          },
        },
      ],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const user = userEvent.setup();
    await renderLauncher();
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    await user.click(screen.getByRole("button", { name: "Remove aider target" }));

    expect(screen.getByText("Select at least one harness to start a run.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeDisabled();
  });

  it("starts a campaign unpinned when the release list is empty, or on a release typed in", async () => {
    const { row } = stubCodexVersionRoster();
    stubAgentRoster({
      items: [{ ...row, harnessVersions: { versions: [], newestVersion: null, syncedAt: null } }],
    });
    const user = userEvent.setup();
    const submit = vi.fn().mockResolvedValue(undefined);
    await renderLauncher(DATASET_ID, "dev-contributor", true, {
      taskSelection: { mode: "subset", taskIds: [task(1).id] },
      selectedTaskCount: 1,
      totalTaskCount: 1,
      campaign: { setup: null, action: "Start campaign", intent: "start", submit },
    });
    await user.selectOptions(await screen.findByRole("combobox", { name: "Harness" }), "codex");

    expect(await screen.findByText(/The launch chooses the version/)).toBeVisible();
    const start = screen.getByRole("button", { name: "Start campaign" });
    await waitFor(() => expect(start).toBeEnabled());

    await typeHarnessVersion(user, screen.getByRole("combobox", { name: "codex version" }), "0.155.0");
    await waitFor(() => expect(start).toBeEnabled());
    await user.click(start);
    await waitFor(() => expect(submit).toHaveBeenCalledWith(
      expect.objectContaining({ harnessVersions: { codex: "0.155.0" } }),
      expect.any(String),
    ));
  });

  it("starts a campaign unpinned when the harness cannot pick a release", async () => {
    const { row } = stubCodexVersionRoster();
    stubAgentRoster({ items: [{ ...row, harnessVersions: undefined }] });
    const submit = vi.fn().mockResolvedValue(undefined);
    const user = userEvent.setup();
    await renderLauncher(DATASET_ID, "dev-contributor", true, {
      taskSelection: { mode: "subset", taskIds: [task(1).id] },
      selectedTaskCount: 1,
      totalTaskCount: 1,
      campaign: { setup: null, action: "Start campaign", intent: "start", submit },
    });
    await user.selectOptions(await screen.findByRole("combobox", { name: "Harness" }), "codex");
    expect(screen.queryByRole("combobox", { name: "codex version" })).not.toBeInTheDocument();
    const start = screen.getByRole("button", { name: "Start campaign" });
    await waitFor(() => expect(start).toBeEnabled());
    await user.click(start);
    await waitFor(() => expect(submit).toHaveBeenCalledWith(
      expect.not.objectContaining({ harnessVersions: expect.objectContaining({ codex: expect.anything() }) }),
      expect.any(String),
    ));
  });

  /** The blank card's hint changes when a recorded pin enables a comparison. */
  it("compares two recorded releases when the live suggestions are empty", async () => {
    const { row } = stubCodexVersionRoster();
    stubAgentRoster({
      items: [{ ...row, harnessVersions: { versions: [], newestVersion: null, syncedAt: null } }],
    });
    const compare = vi.spyOn(runGroupsApi, "submitComparison").mockResolvedValue(comparisonOf(2));
    const user = userEvent.setup();
    await renderLauncher(DATASET_ID, "dev-contributor", true, {
      taskSelection: { mode: "subset", taskIds: [task(1).id] },
      selectedTaskCount: 1,
      totalTaskCount: 1,
    });
    const harnesses = await screen.findByRole("combobox", { name: "Harness" });
    await user.selectOptions(harnesses, "codex");
    const firstVersion = await screen.findByRole("combobox", { name: "codex version" });
    expect(within(firstVersion.closest("li")!).getByText("Release list unavailable. The launch chooses the version.")).toBeVisible();
    await typeHarnessVersion(user, firstVersion, "0.155.0");
    await waitFor(() => expect(within(harnesses).getByRole("option", { name: "codex" })).toBeEnabled());
    await user.selectOptions(harnesses, "codex");
    await waitFor(() => expect(screen.getAllByRole("combobox", { name: "codex version" })).toHaveLength(2));
    const fields = screen.getAllByRole("combobox", { name: "codex version" });
    const launch = screen.getByRole("button", { name: "Launch run group" });
    expect(within(fields[1]!.closest("li")!).getByText("Enter a cataloged release for this comparison card.")).toBeVisible();
    expect(await screen.findByText("Choose a cataloged release on each codex comparison card.")).toBeVisible();
    expect(launch).toBeDisabled();
    await typeHarnessVersion(user, fields[1]!, "0.154.0");
    await waitFor(() => expect(launch).toBeEnabled());
    await user.click(launch);
    await waitFor(() => expect(compare.mock.calls[0]?.[0].runs.map((run) => run.harnessVersions))
      .toEqual([{ codex: "0.155.0" }, { codex: "0.154.0" }]));
  });

  it.each(["0.155.0", "0.155.999"])(
    "submits a typed harness version %s and surfaces a catalog refusal on its card",
    async (version) => {
      const detail = "Choose a release recorded for Codex.";
      stubCodexVersionRoster();
      const submit = vi.spyOn(runGroupsApi, "submitRunGroup");
      if (version === "0.155.0") {
        submit.mockResolvedValue(runGroup());
      } else {
        submit.mockRejectedValue(api.launchRequestError({
          detail,
          harness_version_refusal: {
            code: "uncataloged_harness_version",
            harness: "codex",
            version,
          },
        }, 409, "Run group"));
      }
      const user = userEvent.setup();
      await renderLauncher(DATASET_ID, "dev-contributor", true, {
        taskSelection: { mode: "subset", taskIds: [task(1).id] },
        selectedTaskCount: 1,
        totalTaskCount: 1,
      });
      await user.selectOptions(await screen.findByRole("combobox", { name: "Harness" }), "codex");
      const picker = screen.getByLabelText("codex version", { selector: "input" });
      await user.clear(picker);
      await user.type(picker, version);
      await user.keyboard("{Enter}");
      const launch = screen.getByRole("button", { name: "Launch run group" });
      await waitFor(() => expect(launch).toBeEnabled());
      await user.click(launch);

      await waitFor(() => expect(submit.mock.calls[0]?.[0].run.harnessVersions).toEqual({ codex: version }));
      if (version === "0.155.999") {
        const currentPicker = screen.getByLabelText("codex version", { selector: "input" });
        const card = currentPicker.closest("li")!;
        expect(await within(card).findByRole("alert")).toHaveTextContent(detail);
        expect(currentPicker).toHaveAccessibleDescription(detail);
      }
    },
  );

  it("keeps the card editable after the release-specific roster rejects a version", async () => {
    const { models, row } = stubCodexVersionRoster();
    const detail = "codex has no release '9.9.9'";
    models.mockImplementation(async (_harness, _signal, version) => {
      if (version === "9.9.9") throw new api.ApiRequestError(detail, 422);
      return version ? { ...row, listedVersion: version } : row;
    });
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup").mockResolvedValue(runGroup());
    const user = userEvent.setup();
    await renderLauncher(DATASET_ID, "dev-contributor", true, {
      taskSelection: { mode: "subset", taskIds: [task(1).id] },
      selectedTaskCount: 1,
      totalTaskCount: 1,
    });
    await user.selectOptions(await screen.findByRole("combobox", { name: "Harness" }), "codex");
    const field = () => screen.getByRole("combobox", { name: "codex version" });
    await typeHarnessVersion(user, await screen.findByRole("combobox", { name: "codex version" }), "9.9.9");

    expect(await screen.findByRole("alert")).toHaveTextContent(detail);
    expect(await screen.findByRole("combobox", { name: "codex version" })).toHaveValue("9.9.9");
    expect(field()).toHaveAccessibleDescription(detail);
    expect(screen.getByRole("combobox", { name: "codex model" })).toBeVisible();
    const launch = screen.getByRole("button", { name: "Launch run group" });
    expect(launch).toBeDisabled();

    await typeHarnessVersion(user, field(), "0.155.0");
    await waitFor(() => expect(launch).toBeEnabled());
    await user.click(launch);
    await waitFor(() => expect(submit.mock.calls[0]?.[0].run.harnessVersions).toEqual({ codex: "0.155.0" }));
  });

  it.each([false, true])("launches one harness-version comparison and handles refusal=%s", async (refused) => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubCodexVersionRoster();
    const detail = "Codex release 0.155.0 is unavailable for this comparison.";
    const compare = vi.spyOn(runGroupsApi, "submitComparison");
    if (refused) compare.mockRejectedValue(api.launchRequestError({
      detail,
      harness_version_refusal: {
        code: "uncataloged_harness_version",
        harness: "codex",
        version: "0.155.0",
        comparison_run: 2,
      },
    }, 409, "Run group"));
    else compare.mockResolvedValue(comparisonOf(2));
    const single = vi.spyOn(runGroupsApi, "submitRunGroup");
    const user = userEvent.setup();
    await renderLauncher();
    const harness = screen.getByRole("combobox", { name: "Harness" });
    await within(harness).findByRole("option", { name: /^codex$/ });
    await user.selectOptions(harness, "codex");
    await user.selectOptions(harness, "codex");
    await typeHarnessVersion(user, screen.getAllByRole("combobox", { name: "codex version" })[1]!, "0.155.0");
    expect(screen.getAllByRole("combobox", { name: "codex version" })).toHaveLength(2);
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(compare).toHaveBeenCalledTimes(1));
    expect(single).not.toHaveBeenCalled();
    const [input] = compare.mock.calls[0]!;
    expect(input.runs).toHaveLength(2);
    // The untouched card pins the release it showed (Codex, PR 584).
    expect(input.runs[0]?.harnessVersions).toEqual({ codex: "0.156.1" });
    expect(input.runs[1]?.harnessVersions).toEqual({ codex: "0.155.0" });
    if (refused) {
      const [first, second] = screen.getAllByRole("combobox", { name: "codex version" });
      expect(await within(second!.closest("li")!).findByRole("alert")).toHaveTextContent(detail);
      expect(first).not.toHaveAttribute("aria-invalid");
    } else {
      expect(await screen.findByText(/Submitted 2 linked run groups/)).toBeVisible();
    }
  });

  it("refuses more than two versions when each also runs a committed and an edited prompt arm", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [
        {
          ...rosterEntry(),
          harnessVersions: {
            versions: ["0.10.0", "0.9.0", "0.8.0"],
            newestVersion: "0.10.0",
            syncedAt: "2026-09-23T20:00:00Z",
          },
        },
      ],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const compare = vi.spyOn(runGroupsApi, "submitComparison");
    const user = userEvent.setup();
    await renderLauncher(DATASET_ID, "dev-contributor", true, {
      promptArms: { committedOverlayId: null, editedOverlayId: null, taskDrafts: {} },
    });
    await screen.findByRole("option", { name: /aider/ });
    const harness = screen.getByRole("combobox", { name: "Harness" });
    for (const version of ["0.10.0", "0.9.0", "0.8.0"]) {
      await user.selectOptions(harness, "aider");
      const pickers = screen.getAllByRole("combobox", { name: "aider version" });
      await typeHarnessVersion(user, pickers[pickers.length - 1]!, version);
    }

    expect(screen.getByText(/at most 2 versions/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeDisabled();
    expect(compare).not.toHaveBeenCalled();
  });

  it.each([
    { proposal: true, versions: ["0.10.0"], expectedRuns: 2 },
    { proposal: true, versions: ["0.10.0", "0.9.0"], expectedRuns: 0 },
    { proposal: false, versions: ["0.10.0", "0.9.0"], expectedRuns: 4 },
  ])("limits QA proposal=$proposal comparison with $versions to one target version", async ({ proposal, versions, expectedRuns }) => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)], total: 1, limit: 500, offset: 0,
    });
    stubAgentRoster({
      items: [{ ...rosterEntry(), harnessVersions: {
        versions: ["0.10.0", "0.9.0"], newestVersion: "0.10.0", syncedAt: "2026-09-23T20:00:00Z",
      } }], total: 1, limit: 100, offset: 0,
    });
    const compare = vi.spyOn(runGroupsApi, "submitComparison").mockResolvedValue(comparisonOf(expectedRuns || 2));
    const user = userEvent.setup();
    await renderLauncher(DATASET_ID, "dev-contributor", true, {
      promptArms: {
        ...(proposal ? { qaProposalId: "qa-proposal" } : {}),
        committedOverlayId: null, editedOverlayId: null, taskDrafts: {},
        origin: { issueId: "issue" },
      },
    });
    await screen.findByRole("option", { name: /aider/ });
    const harness = screen.getByRole("combobox", { name: "Harness" });
    for (const version of versions) {
      await user.selectOptions(harness, "aider");
      const pickers = screen.getAllByRole("combobox", { name: "aider version" });
      await typeHarnessVersion(user, pickers[pickers.length - 1]!, version);
    }
    const launch = screen.getByRole("button", { name: "Launch run group" });
    if (!expectedRuns) {
      expect(screen.getByText(/Task QA comparisons require exactly one target version/)).toBeInTheDocument();
      expect(launch).toBeDisabled();
      expect(compare).not.toHaveBeenCalled();
    } else {
      expect(launch).toBeEnabled();
      await user.click(launch);
      await waitFor(() => expect(compare).toHaveBeenCalledOnce());
      expect(compare.mock.calls[0]![0].runs).toHaveLength(expectedRuns);
      expect(compare.mock.calls[0]![0].qaProposalId).toBe(proposal ? "qa-proposal" : undefined);
      // Verdicts read every run against the first, so only one pair speaks to the issue.
      expect(compare.mock.calls[0]![0].origin).toEqual(expectedRuns === 2 ? { issueId: "issue" } : undefined);
    }
  });

  it("launches nothing and shows the refusal when a compared version is refused (PR 499)", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [
        {
          ...rosterEntry(),
          harnessVersions: {
            versions: ["0.10.0", "0.9.0"],
            newestVersion: "0.10.0",
            syncedAt: "2026-09-23T20:00:00Z",
          },
        },
      ],
      total: 1,
      limit: 100,
      offset: 0,
    });
    vi.spyOn(runGroupsApi, "submitComparison").mockRejectedValue(
      new api.ApiRequestError("compared version 2: '0.9.0' is not a cataloged aider release", 409),
    );
    const user = userEvent.setup();
    await renderLauncher();
    await screen.findByRole("option", { name: /aider/ });
    const harness = screen.getByRole("combobox", { name: "Harness" });
    await user.selectOptions(harness, "aider");
    await user.selectOptions(harness, "aider");
    await typeHarnessVersion(user, screen.getAllByRole("combobox", { name: "aider version" })[1]!, "0.9.0");
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    expect(await screen.findByText(/compared version 2/)).toBeVisible();
    expect(screen.queryByText(/Launched/)).not.toBeInTheDocument();
  });

  it("picks up a launch whose response was lost, even after a reload (PR 499)", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [
        {
          ...rosterEntry(),
          harnessVersions: {
            versions: ["0.10.0", "0.9.0"],
            newestVersion: "0.10.0",
            syncedAt: "2026-09-23T20:00:00Z",
          },
        },
      ],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const compare = vi
      .spyOn(runGroupsApi, "submitComparison")
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockResolvedValue(comparisonOf(2));
    const user = userEvent.setup();
    const first = await renderLauncher();
    await screen.findByRole("option", { name: /aider/ });
    const harness = screen.getByRole("combobox", { name: "Harness" });
    await user.selectOptions(harness, "aider");
    await user.selectOptions(harness, "aider");
    await typeHarnessVersion(user, screen.getAllByRole("combobox", { name: "aider version" })[1]!, "0.9.0");
    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    await screen.findByText(/Failed to fetch/);
    first.unmount();

    await renderLauncher();
    await screen.findByRole("option", { name: /aider/ });
    const reloaded = screen.getByRole("combobox", { name: "Harness" });
    await user.selectOptions(reloaded, "aider");
    await user.selectOptions(reloaded, "aider");
    await typeHarnessVersion(user, screen.getAllByRole("combobox", { name: "aider version" })[1]!, "0.9.0");
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(compare).toHaveBeenCalledTimes(2));
    const [lost, retried] = compare.mock.calls.map(([input]) => input);
    expect(retried?.idempotencyKey).toBe(lost?.idempotencyKey);
  });

  it("decides a launch's key under a Web Lock named for its pending slot (code review 64bb60d71)", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup").mockResolvedValue(runGroup());
    // Another tab holds the slot's lock, so this tab must not read, mint or send yet.
    const held: { name: string; release: () => Promise<unknown> }[] = [];
    Object.defineProperty(navigator, "locks", {
      configurable: true,
      value: {
        request: (name: string, callback: () => Promise<unknown>) =>
          new Promise((resolve) => {
            held.push({ name, release: () => callback().then(resolve) });
          }),
      },
    });
    try {
      const user = userEvent.setup();
      await renderLauncher();
      await screen.findByRole("option", { name: /aider/ });
      await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
      await user.click(screen.getByRole("button", { name: "Launch run group" }));

      expect(held.map((lock) => lock.name)).toEqual([
        expect.stringMatching(/^ge\.pending-launch:dev-contributor:/),
      ]);
      expect(submit).not.toHaveBeenCalled();
      expect(Object.keys(window.localStorage)).toEqual([]);

      await act(async () => {
        await held[0]!.release();
      });
      expect(submit).toHaveBeenCalledTimes(1);
    } finally {
      Reflect.deleteProperty(navigator, "locks");
    }
  });

  it("lets a lost launch's key expire so a later identical launch runs again (code review 834a36f00)", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const submit = vi
      .spyOn(runGroupsApi, "submitRunGroup")
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockResolvedValue(runGroup());
    const user = userEvent.setup();
    const first = await renderLauncher();
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    await screen.findByText(/Failed to fetch/);
    first.unmount();

    const later = Date.now() + 16 * 60 * 1000;
    vi.spyOn(Date, "now").mockReturnValue(later);
    await renderLauncher();
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(2));
    const [lost, relaunched] = submit.mock.calls.map(([input]) => input);
    expect(relaunched?.idempotencyKey).not.toBe(lost?.idempotencyKey);
  });

  it("never sends a lost launch's key for a request a roster refresh changed (CodeRabbit, PR 499)", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    const versioned = {
      ...rosterEntry(),
      harnessVersions: {
        versions: ["0.10.0", "0.9.0"],
        newestVersion: "0.10.0",
        syncedAt: "2026-09-23T20:00:00Z",
      },
    };
    const roster = stubAgentRoster({ items: [versioned], total: 1, limit: 100, offset: 0 });
    const submit = vi
      .spyOn(runGroupsApi, "submitRunGroup")
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockResolvedValue(runGroup());
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={client}>
        <BenchmarkRunLauncher source={datasetSource(DATASET_ID)} devUserId="dev-contributor" />
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByRole("radio", { name: "Local Docker" }));
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    await typeHarnessVersion(user, screen.getByRole("combobox", { name: "aider version" }), "0.9.0");
    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    await screen.findByText(/Failed to fetch/);

    // The refreshed roster can no longer version aider, so the pick drops out.
    roster.serve({
      items: [{ ...versioned, harnessVersions: undefined }],
    });
    const reads = roster.models.mock.calls.length;
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["agents", "dev-contributor"] });
    });
    await waitFor(() => expect(roster.models.mock.calls.length).toBeGreaterThan(reads));
    await waitFor(() =>
      expect(screen.queryByRole("combobox", { name: "aider version" })).toBeNull(),
    );
    await user.click(screen.getByRole("button", { name: "Retry launch" }));

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(2));
    const [lost, retried] = submit.mock.calls.map(([input]) => input);
    expect(lost?.run.harnessVersions).toEqual({ aider: "0.9.0" });
    expect(retried?.run.harnessVersions).toBeUndefined();
    expect(retried?.idempotencyKey).not.toBe(lost?.idempotencyKey);
  });

  it("keeps a lost launch's key while another launch comes and goes (code review, PR 499)", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [
        {
          ...rosterEntry(),
          harnessVersions: {
            versions: ["0.10.0", "0.9.0", "0.8.0"],
            newestVersion: "0.10.0",
            syncedAt: "2026-09-23T20:00:00Z",
          },
        },
      ],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const compare = vi
      .spyOn(runGroupsApi, "submitComparison")
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockResolvedValue(comparisonOf(2));
    const user = userEvent.setup();
    await renderLauncher();
    await screen.findByRole("option", { name: /aider/ });
    const harness = screen.getByRole("combobox", { name: "Harness" });
    await user.selectOptions(harness, "aider");
    await user.selectOptions(harness, "aider");
    const second = () => screen.getAllByRole("combobox", { name: "aider version" })[1]!;
    await typeHarnessVersion(user, second(), "0.9.0");
    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    await screen.findByText(/Failed to fetch/);

    await typeHarnessVersion(user, second(), "0.8.0");
    await user.click(screen.getByRole("button", { name: /launch/i }));
    await screen.findByText(/Submitted 2 linked run groups/);
    await typeHarnessVersion(user, second(), "0.9.0");
    await user.click(screen.getByRole("button", { name: /launch/i }));

    await waitFor(() => expect(compare).toHaveBeenCalledTimes(3));
    const [lost, other, retried] = compare.mock.calls.map(([input]) => input);
    expect(other?.idempotencyKey).not.toBe(lost?.idempotencyKey);
    expect(retried?.idempotencyKey).toBe(lost?.idempotencyKey);
  });

  it("runs an identical launch again once the first one was accepted (PR 499)", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [
        {
          ...rosterEntry(),
          harnessVersions: {
            versions: ["0.10.0", "0.9.0"],
            newestVersion: "0.10.0",
            syncedAt: "2026-09-23T20:00:00Z",
          },
        },
      ],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const compare = vi
      .spyOn(runGroupsApi, "submitComparison")
      .mockResolvedValue(comparisonOf(2));
    const user = userEvent.setup();
    await renderLauncher();
    await screen.findByRole("option", { name: /aider/ });
    const harness = screen.getByRole("combobox", { name: "Harness" });
    await user.selectOptions(harness, "aider");
    await user.selectOptions(harness, "aider");
    await typeHarnessVersion(user, screen.getAllByRole("combobox", { name: "aider version" })[1]!, "0.9.0");
    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    await screen.findByText(/Submitted 2 linked run groups/);
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(compare).toHaveBeenCalledTimes(2));
    const [once, again] = compare.mock.calls.map(([input]) => input);
    expect(again?.idempotencyKey).not.toBe(once?.idempotencyKey);
  });

  it.each([["GCP Batch", "gcpbatch"]] as const)("requires an explicit ready lane and retains %s", async (label, provider) => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup").mockResolvedValue(
      runGroup({ environment: provider }),
    );
    const user = userEvent.setup();
    await renderLauncher(DATASET_ID, "dev-contributor", false);

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    expect(screen.getByRole("group", { name: "Run on" })).toBeVisible();
    expect(await screen.findAllByText("ready")).toHaveLength(2);
    expect(screen.getByRole("radio", { name: label })).toHaveAccessibleDescription("ready");
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeDisabled();

    await user.click(screen.getByRole("radio", { name: label }));
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0].run.sandbox).toBe(provider);
  });

  it("refuses a stale GCP image with the rebuild it needs", async () => {
    vi.mocked(runGroupsApi.fetchRunGroupLaneReadiness).mockResolvedValue(
      laneReadiness({
        gcpbatch:
          "runner_image_behind_contract: repo@sha256:e has contract old, worker wants new; " +
          "rebuild with `make build-batch-runner`",
      }),
    );
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: [task(1)], total: 1, limit: 500, offset: 0 });
    stubAgentRoster({ items: [rosterEntry()], total: 1, limit: 100, offset: 0 });
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup");
    const user = userEvent.setup();
    await renderLauncher(DATASET_ID, "dev-contributor", false);
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    await user.click(screen.getByRole("radio", { name: "GCP Batch" }));
    expect(screen.getByText(/make build-batch-runner/)).toBeVisible();
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeDisabled();
    expect(submit).not.toHaveBeenCalled();
  });

  it("rechecks readiness after an unavailable lane recovers", async () => {
    vi.mocked(runGroupsApi.fetchRunGroupLaneReadiness)
      .mockResolvedValueOnce(laneReadiness({ docker: "Start Docker" }))
      .mockResolvedValueOnce(laneReadiness());
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const user = userEvent.setup();
    await renderLauncher();

    expect(await screen.findByText("Start Docker")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Recheck readiness" }));

    await waitFor(() =>
      expect(runGroupsApi.fetchRunGroupLaneReadiness).toHaveBeenCalledTimes(2),
    );
    expect(await screen.findAllByText("ready")).toHaveLength(2);
    expect(screen.queryByText("Start Docker")).not.toBeInTheDocument();
  });

  it("submits the task-table selection without rendering a second picker", async () => {
    const fetchTasks = vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1), task(2), task(3)],
      total: 5,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup").mockResolvedValue({
      ...EMPTY_GROUP_DETAIL,
      groupId: "63e9790c-66c5-489b-90de-09fe18ed07fa",
      datasetId: DATASET_ID,
      datasetManifestDigest: `sha256:${"a".repeat(64)}`,
      taskSetDigest: `sha256:${"b".repeat(64)}`,
      selectedTaskCount: 3,
      totalTaskCount: 5,
      targetCount: 1,
      nAttempts: 4,
      plannedTrialCount: 12,
      submittedBy: "dev-contributor",
      createdAt: "2026-08-31T15:00:00Z",
      environment: "docker",
      targets: [{ harness: "aider", modelName: "openrouter/vendor/model", reasoningEffort: null, modelProvider: null, credentialSource: null, judge: null }],
      children: [],
      progress: {
        queuedCount: 3,
        runningCount: 0,
        placingCount: 0,
        acquiringCapacityCount: 0,
        bootingCount: 0,
        gradingCount: 0,
        agentPlacingCount: 0,
        agentAcquiringCapacityCount: 0,
        agentBootingCount: 0,
        agentRunningCount: 0,
        graderPlacingCount: 0,
        graderAcquiringCapacityCount: 0,
        graderBootingCount: 0,
        graderRunningCount: 0,
        terminalCount: 0,
        succeededCount: 0,
        failedCount: 0,
        cancelledCount: 0,
      },
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={client}>
        <BenchmarkRunLauncher
          source={datasetSource(DATASET_ID)}
          devUserId="dev-contributor"
          taskSelection={{
            mode: "subset",
            taskIds: [task(1).id, task(2).id, task(3).id],
          }}
          selectedTaskCount={3}
          totalTaskCount={5}
        />
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByRole("radio", { name: "Local Docker" }));

    expect(await screen.findByText("3 of 5 tasks selected")).toBeVisible();
    expect(screen.queryByRole("group", { name: "Task selection mode" })).toBeNull();
    expect(screen.queryByRole("group", { name: "Tasks" })).toBeNull();
    expect(fetchTasks).not.toHaveBeenCalled();
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    await user.selectOptions(screen.getByRole("combobox", { name: "Rounds" }), "4");
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0]).toMatchObject({
      selection: {
        mode: "subset",
        taskIds: [task(1).id, task(2).id, task(3).id],
      },
      run: { nAttempts: 4 },
    });
  });

  it.each([false, true, "reset"])("launches a custom benchmark with explicit active skill choice (%s)", async (useActiveSkill) => {
    const benchmarkId = "5d0c1e2f-0000-4000-8000-00000000c0de";
    vi.mocked(skillOverlaysApi.fetchSkillOverlays).mockResolvedValue([{
      overlayId: "8e37a62f-4dc0-4ad3-99b4-76f0f3e24110", label: "Replacement skill",
      folders: ["review"], fileCount: 1, manifestDigest: "sha256:overlay", createdAt: "2026-10-14T00:00:00Z",
    }]);
    const fetchTasks = vi.spyOn(datasetApi, "fetchCorpusTaskPage");
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const submit = vi
      .spyOn(runGroupsApi, "submitRunGroup")
      .mockResolvedValue(runGroup({ datasetId: null, customBenchmarkId: benchmarkId }));
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={client}>
        <BenchmarkRunLauncher
          source={runGroupsApi.customBenchmarkSource(benchmarkId)}
          devUserId="dev-contributor"
          taskSelection={{ mode: "all" }}
          selectedTaskCount={2}
          totalTaskCount={2}
        />
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByRole("radio", { name: "Local Docker" }));
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    const activeSkill = screen.getByRole("checkbox", { name: /Use my active skill revision/ });
    expect(activeSkill).not.toBeChecked();
    if (useActiveSkill) await user.click(activeSkill);
    if (useActiveSkill === "reset") {
      await user.selectOptions(screen.getByRole("combobox", { name: "Prompts" }),
        await screen.findByRole("option", { name: /Replacement skill/ }));
      expect(screen.queryByRole("checkbox", { name: /Use my active skill revision/ })).toBeNull();
      await user.selectOptions(screen.getByRole("combobox", { name: "Prompts" }), "");
      expect(screen.getByRole("checkbox", { name: /Use my active skill revision/ })).not.toBeChecked();
    }
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0]).toMatchObject({
      source: { kind: "custom", id: benchmarkId },
      selection: { mode: "all" },
    });
    expect(await screen.findByRole("link", { name: "Open run group" })).toHaveAttribute(
      "href",
      `/benchmarks/custom/${benchmarkId}?view=runs&group=63e9790c-66c5-489b-90de-09fe18ed07fa`,
    );
    expect(submit.mock.calls[0]?.[0].run.useActiveSkill).toBe(useActiveSkill === true ? true : undefined);
    expect(fetchTasks).not.toHaveBeenCalled();
  });

  it("defaults automatic retries to 1 and sends a changed budget explicitly", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const submit = vi
      .spyOn(runGroupsApi, "submitRunGroup")
      .mockResolvedValue(runGroup({ nAttempts: 1 }));
    const user = userEvent.setup();
    await renderLauncher();

    expect(await screen.findByText("1 of 1 tasks selected")).toBeVisible();
    expect(
      screen.getByRole("combobox", { name: "Automatic retries" }),
    ).toHaveValue("1");
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Automatic retries" }),
      "3",
    );
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0]).toMatchObject({
      run: { automaticRetryMaxRetries: 3 },
    });
  });

  it("offers a blank max-concurrency control for an API-key target and pre-fills a subscription target from the registry row (429)", async () => {
    const subscriptionCredentialId = "9f6c1a2e-2b5a-4c3f-8e7d-6b1a2c3d4e5f";
    const subscriptionRoster: AgentRosterEntry = {
      ...rosterEntry(),
      name: "claude-code",
      credentialProvider: "anthropic",
      credentialKinds: ["oauth_subscription"],
      satisfyingCredentialId: subscriptionCredentialId,
      satisfyingCredentialSource: "byo_oauth",
      credentialChoices: [
        {
          credentialId: subscriptionCredentialId,
          kind: "oauth_subscription",
          source: "byo_oauth",
          label: "claude subscription",
          preferred: true,
          modelCatalog: rosterEntry().modelCatalog,
          defaultMaxConcurrency: 2,
        },
      ],
    };
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry(), subscriptionRoster],
      total: 2,
      limit: 100,
      offset: 0,
    });
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([
      runCredential(),
      judgeCredential("f170263d-a7da-4471-9eb4-97d1972ba455", "first judge"),
      judgeCredential(JUDGE_CREDENTIAL_ID, "chosen judge"),
      {
        id: subscriptionCredentialId,
        provider: "anthropic",
        kind: "oauth_subscription",
        label: "claude subscription",
        fingerprint: `sha256:${subscriptionCredentialId}`,
        hint: "auth.json",
        credentialSource: "byo_oauth",
        health: "valid",
        usable: true,
        isDefault: false,
        createdAt: "2026-08-31T12:00:00Z",
      },
    ]);
    const submit = vi
      .spyOn(runGroupsApi, "submitRunGroup")
      .mockResolvedValue(runGroup({ nAttempts: 1 }));
    const user = userEvent.setup();
    await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    expect(
      screen.getByRole("spinbutton", { name: "Max concurrent trials" }),
    ).toHaveValue(null);

    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "claude-code",
    );
    const cap = await screen.findByRole("spinbutton", {
      name: "Max concurrent trials",
    });
    expect(cap).toHaveValue(2);

    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0]).toMatchObject({
      run: { maxConcurrency: 2 },
    });

    // An untouched prefill follows its source, so an API-key target is uncapped again.
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    expect(cap).toHaveValue(null);
  });

  it("says the concurrency cap is shared across compared versions (PR 499)", async () => {
    const subscriptionCredentialId = "9f6c1a2e-2b5a-4c3f-8e7d-6b1a2c3d4e5f";
    const subscriptionRoster: AgentRosterEntry = {
      ...rosterEntry(),
      name: "claude-code",
      harnessVersions: {
        versions: ["2.1.280", "2.1.279"],
        newestVersion: "2.1.280",
        syncedAt: "2026-09-23T20:00:00Z",
      },
      credentialProvider: "anthropic",
      credentialKinds: ["oauth_subscription"],
      satisfyingCredentialId: subscriptionCredentialId,
      satisfyingCredentialSource: "byo_oauth",
      credentialChoices: [
        {
          credentialId: subscriptionCredentialId,
          kind: "oauth_subscription",
          source: "byo_oauth",
          label: "claude subscription",
          preferred: true,
          modelCatalog: rosterEntry().modelCatalog,
          defaultMaxConcurrency: 2,
        },
      ],
    };
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry(), subscriptionRoster],
      total: 2,
      limit: 100,
      offset: 0,
    });
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([
      runCredential(),
      judgeCredential("f170263d-a7da-4471-9eb4-97d1972ba455", "first judge"),
      judgeCredential(JUDGE_CREDENTIAL_ID, "chosen judge"),
      {
        id: subscriptionCredentialId,
        provider: "anthropic",
        kind: "oauth_subscription",
        label: "claude subscription",
        fingerprint: `sha256:${subscriptionCredentialId}`,
        hint: "auth.json",
        credentialSource: "byo_oauth",
        health: "valid",
        usable: true,
        isDefault: false,
        createdAt: "2026-08-31T12:00:00Z",
      },
    ]);
    const user = userEvent.setup();
    await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    const harness = screen.getByRole("combobox", { name: "Harness" });
    await user.selectOptions(harness, "claude-code");
    expect(screen.queryByText(/shared across the/)).not.toBeInTheDocument();
    await user.selectOptions(harness, "claude-code");

    expect(
      await screen.findByText(/shared across the 2 compared versions/),
    ).toBeVisible();
  });
  it("lists the judge models of the picked judge credential, past a refused sibling", async () => {
    // The unscoped listing ran on another key the provider refused; the picked
    // credential's own listing is what the judge model picker must show.
    vi.mocked(api.fetchJudgeCatalog).mockImplementation(async (_signal, credentialId) =>
      credentialId === JUDGE_CREDENTIAL_ID
        ? JUDGE_SOURCES
        : [
            {
              ...JUDGE_SOURCES[0]!,
              state: "unavailable",
              reason: "provider_unavailable",
              models: [],
            },
          ],
    );
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const user = userEvent.setup();
    await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "judge" }), "codex");
    await user.selectOptions(
      await screen.findByRole("combobox", { name: "judge credential" }),
      JUDGE_CREDENTIAL_ID,
    );

    expect(
      await screen.findByRole("option", { name: "gpt-5.6-sol" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/catalog unavailable/)).not.toBeInTheDocument();
    expect(api.fetchJudgeCatalog).toHaveBeenCalledWith(
      expect.anything(),
      JUDGE_CREDENTIAL_ID,
    );
  });
  it("explains the subscription rate limit once only the judge rides a subscription (433 review)", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const user = userEvent.setup();
    await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    expect(
      screen.getByRole("spinbutton", { name: "Max concurrent trials" }),
    ).toHaveValue(null);
    expect(screen.queryByText(/shares one account's rate limit/)).not.toBeInTheDocument();

    await user.selectOptions(screen.getByRole("combobox", { name: "judge" }), "codex");
    await user.selectOptions(
      await screen.findByRole("combobox", { name: /^judge model/ }),
      "gpt-5.6-sol",
    );
    await user.selectOptions(
      await screen.findByRole("combobox", { name: "judge effort" }),
      "ultra",
    );
    await user.selectOptions(
      await screen.findByRole("combobox", { name: "judge credential" }),
      JUDGE_CREDENTIAL_ID,
    );

    expect(await screen.findByText(/shares one account's rate limit/)).toBeInTheDocument();
  });

  it("offers a judge effort on every judge, the model's own levels first (2026-11-10)", async () => {
    vi.mocked(api.fetchJudgeCatalog).mockResolvedValue([
      ...JUDGE_SOURCES,
      {
        ...OPENROUTER_JUDGE_SOURCES[0]!,
        models: [{ slug: "openai/gpt-5", efforts: ["low", "high"] }],
      },
    ]);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({ items: [rosterEntry()], total: 1, limit: 100, offset: 0 });
    const user = userEvent.setup();
    await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "judge" }), "openrouter");
    await user.selectOptions(
      await screen.findByRole("combobox", { name: /^judge model/ }),
      "openai/gpt-5",
    );
    const routed = await screen.findByRole("combobox", { name: "judge effort" });
    expect(within(routed).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "low",
      "high",
    ]);

    await user.selectOptions(screen.getByRole("combobox", { name: "judge" }), "codex");
    await user.selectOptions(
      await screen.findByRole("combobox", { name: /^judge model/ }),
      "gpt-5.6-sol",
    );
    expect(
      await screen.findByRole("combobox", { name: "judge effort" }),
    ).toBeInTheDocument();
  });

  it("sends a cap typed for an API-key target, so a launch need not start every trial at once", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({ items: [rosterEntry()], total: 1, limit: 100, offset: 0 });
    const submit = vi
      .spyOn(runGroupsApi, "submitRunGroup")
      .mockResolvedValue(runGroup({ nAttempts: 1 }));
    const user = userEvent.setup();
    await renderLauncher();
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");

    await user.type(screen.getByRole("spinbutton", { name: "Max concurrent trials" }), "3");
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0]).toMatchObject({ run: { maxConcurrency: 3 } });
  });

  /** A harness whose only route is the platform gateway, as the roster lists it. */
  const gatewayOnlyEntry = () =>
    ({
      ...rosterEntry(),
      name: "grok-build",
      credentialProvider: undefined,
      credentialKinds: [],
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      routing: {
        ...rosterEntry().routing,
        classification: "adapter-routing" as const,
        routingMechanism: "agent_env" as const,
        gatewaySmokeProven: true,
        gatewaySmokeModel: "openrouter/inclusionai/ling-3.0-flash-fin:free",
      },
      modelCatalog: {
        state: "gateway_proven" as const,
        choices: ["openai/gpt-5-mini"],
      },
      gatewayModels: {
        state: "gateway_proven" as const,
        choices: ["openai/gpt-5-mini"],
      },
    }) satisfies AgentRosterEntry;

  /** Render the launcher over two tasks with a gateway model picked. */
  async function pickGatewayTarget(
    user: ReturnType<typeof userEvent.setup>,
    extra: Partial<ComponentProps<typeof BenchmarkRunLauncher>> = {},
  ) {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1), task(2)],
      total: 2,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({ items: [gatewayOnlyEntry()], total: 1, limit: 100, offset: 0 });
    const rendered = await renderLauncher(DATASET_ID, "dev-contributor", true, extra);
    await screen.findByRole("option", { name: /grok-build/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "grok-build",
    );
    await user.click(screen.getByRole("combobox", { name: "grok-build model" }));
    await user.click(
      await screen.findByRole("option", {
        name: /inclusionai\/ling-3\.0-flash-fin:free/,
      }),
    );
    return rendered;
  }

  it("runs an uploaded skill overlay beside the image's own skills", async () => {
    const overlayId = "8e37a62f-4dc0-4ad3-99b4-76f0f3e24110";
    vi.mocked(skillOverlaysApi.fetchSkillOverlays).mockResolvedValue([
      {
        overlayId,
        label: "tighter security prompt",
        folders: ["review-orchestrator", "review-security"],
        fileCount: 4,
        manifestDigest: `sha256:${"d".repeat(64)}`,
        createdAt: "2026-10-08T20:00:00Z",
      },
    ]);
    const submit = vi.spyOn(runGroupsApi, "submitComparison").mockResolvedValue(comparisonOf(2));
    const user = userEvent.setup();
    await pickGatewayTarget(user);

    await user.selectOptions(
      screen.getByRole("combobox", { name: "Prompts" }),
      await screen.findByRole("option", { name: /tighter security prompt/ }),
    );
    expect(screen.getByText(/Replaces review-orchestrator, review-security/)).toBeInTheDocument();
    await user.click(screen.getByRole("checkbox", { name: "Also run the image's own skills to compare" }));
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(submit).toHaveBeenCalledOnce());
    const [base, overlaid] = submit.mock.calls[0]![0].runs;
    expect(base?.skillOverlayId).toBeUndefined();
    expect(overlaid).toEqual({ ...base, skillOverlayId: overlayId });
    expect(
      await screen.findByText(/compare the image's skills with the uploaded ones/),
    ).toBeInTheDocument();
  });

  it("runs the committed and edited prompt arms as one labelled comparison", async () => {
    const submit = vi.spyOn(runGroupsApi, "submitComparison").mockResolvedValue(comparisonOf(2));
    const taskDrafts = {
      [task(1).id]: {
        draftId: "0b9d6f1e-6a0c-4b8e-9d3e-2f7a1c5e8b40",
        expectedRevisionId: "7c2e4a91-3b5d-4f6e-8a1c-9d0b2e4f6a73",
      },
    };
    const user = userEvent.setup();
    await pickGatewayTarget(user, {
      promptArms: {
        committedOverlayId: "1f0e2d3c-4b5a-4968-8776-655443322110",
        editedOverlayId: "2a1b3c4d-5e6f-4a8b-9c0d-1e2f3a4b5c6d",
        taskDrafts,
      },
    });

    expect(screen.queryByRole("combobox", { name: "Prompts" })).not.toBeInTheDocument();
    expect(screen.getByText(/Committed prompts and Edited prompts/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(submit).toHaveBeenCalledOnce());
    const [committed, edited] = submit.mock.calls[0]![0].runs;
    expect(committed?.skillOverlayId).toBe("1f0e2d3c-4b5a-4968-8776-655443322110");
    expect(committed?.taskDrafts).toBeUndefined();
    expect(edited).toEqual({
      ...committed,
      skillOverlayId: "2a1b3c4d-5e6f-4a8b-9c0d-1e2f3a4b5c6d",
      taskDrafts,
    });
    expect(await screen.findByText(/compare committed prompts with edited prompts/)).toBeInTheDocument();
  });

  it("runs arms with no overlay when the repository declares no skills, then reports the launch", async () => {
    const submit = vi.spyOn(runGroupsApi, "submitComparison").mockResolvedValue(comparisonOf(2));
    const onLaunched = vi.fn();
    const taskDrafts = {
      [task(1).id]: {
        draftId: "0b9d6f1e-6a0c-4b8e-9d3e-2f7a1c5e8b40",
        expectedRevisionId: "7c2e4a91-3b5d-4f6e-8a1c-9d0b2e4f6a73",
      },
    };
    const user = userEvent.setup();
    await pickGatewayTarget(user, {
      promptArms: { committedOverlayId: null, editedOverlayId: null, taskDrafts },
      onLaunched,
    });
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(onLaunched).toHaveBeenCalledOnce());
    const [committed, edited] = submit.mock.calls[0]![0].runs;
    expect(committed).not.toHaveProperty("skillOverlayId");
    expect(edited).toEqual({ ...committed, taskDrafts });
  });

  it.each([
    ["public benchmark", datasetSource(DATASET_ID), runGroup()],
    [
      "custom benchmark",
      runGroupsApi.customBenchmarkSource("5d0c1e2f-0000-4000-8000-00000000c0de"),
      runGroup({
        datasetId: null,
        customBenchmarkId: "5d0c1e2f-0000-4000-8000-00000000c0de",
      }),
    ],
  ] as const)("caches a %s launch snapshot before notifying the owner", async (_label, source, group) => {
    const submit = vi
      .spyOn(runGroupsApi, "submitRunGroup")
      .mockResolvedValue(group);
    let cachedAtCallback: RunGroup | undefined;
    const onLaunched = vi.fn(() => {
      cachedAtCallback = client?.getQueryData<RunGroup>([
        "run-group",
        "dev-contributor",
        group.groupId,
      ]);
    });
    const user = userEvent.setup();
    const rendered = await pickGatewayTarget(user, {
      source,
      taskSelection: { mode: "all" },
      selectedTaskCount: 2,
      totalTaskCount: 2,
      onLaunched,
    });
    const client = rendered.client;
    client.setQueryDefaults(["run-group"], { gcTime: 60_000 });
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(submit).toHaveBeenCalledOnce());
    expect(onLaunched).toHaveBeenCalledWith([group]);
    expect(cachedAtCallback).toBe(group);
    expect(
      client.getQueryData(["run-group", "dev-contributor", group.groupId]),
    ).toBe(group);
    expect(screen.getByRole("status", { name: "" })).toHaveTextContent(
      `Run group ${group.groupId} submitted. Trials start as capacity becomes available.`,
    );
  });

  it("caches every comparison sibling before notifying the owner", async () => {
    const comparisonId = "c0ffee00-0000-4000-8000-000000000001";
    const siblings = [
      runGroup({
        groupId: "63e9790c-66c5-489b-90de-09fe18ed07fa",
        comparisonId,
      }),
      runGroup({
        groupId: "63e9790c-66c5-489b-90de-09fe18ed07fb",
        comparisonId,
      }),
    ];
    const submit = vi.spyOn(runGroupsApi, "submitComparison").mockResolvedValue({
      comparisonId,
      groups: siblings,
    });
    let cachedAtCallback: (RunGroup | undefined)[] = [];
    const onLaunched = vi.fn(() => {
      cachedAtCallback = siblings.map((group) =>
        client?.getQueryData<RunGroup>([
          "run-group",
          "dev-contributor",
          group.groupId,
        ]),
      );
    });
    const user = userEvent.setup();
    const promptArms = {
      committedOverlayId: null,
      editedOverlayId: null,
      taskDrafts: {},
    } as const;
    const rendered = await pickGatewayTarget(user, { promptArms, onLaunched });
    const client = rendered.client;
    client.setQueryDefaults(["run-group"], { gcTime: 60_000 });
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(submit).toHaveBeenCalledOnce());
    expect(onLaunched).toHaveBeenCalledWith(siblings);
    expect(cachedAtCallback).toEqual(siblings);
    for (const group of siblings) {
      expect(
        client.getQueryData(["run-group", "dev-contributor", group.groupId]),
      ).toBe(group);
    }
    expect(await screen.findByText(/Submitted 2 linked run groups/)).toHaveTextContent(
      "Trials start as capacity becomes available.",
    );
  });

  it("refreshes a seeded launch snapshot through the existing live detail query", async () => {
    const snapshot = runGroup();
    const refreshed = runGroup({
      progress: { ...snapshot.progress, queuedCount: 0, runningCount: 1 },
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    client.setQueryData(
      ["run-group", "dev-contributor", snapshot.groupId],
      snapshot,
    );
    let resolveRefresh: (group: RunGroup) => void = () => undefined;
    const fetch = vi
      .spyOn(runGroupsApi, "fetchRunGroup")
      .mockImplementation(
        () => new Promise((resolve) => { resolveRefresh = resolve; }),
      );
    const Wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const hook = renderHook(
      () => useRunGroup("dev-contributor", snapshot.groupId),
      { wrapper: Wrapper },
    );

    expect(hook.result.current.data).toBe(snapshot);
    await waitFor(() => expect(fetch).toHaveBeenCalledOnce());
    await act(async () => resolveRefresh(refreshed));
    await waitFor(() => expect(hook.result.current.data).toEqual(refreshed));
    expect(hook.result.current.data?.progress.queuedCount).toBe(0);
    expect(hook.result.current.data?.progress.runningCount).toBe(1);
  });

  it("counts the image's-skills run in a prompt comparison's shared cap", async () => {
    vi.mocked(skillOverlaysApi.fetchSkillOverlays).mockResolvedValue([
      {
        overlayId: "8e37a62f-4dc0-4ad3-99b4-76f0f3e24110",
        label: "tighter security prompt",
        folders: ["review-security"],
        fileCount: 1,
        manifestDigest: `sha256:${"d".repeat(64)}`,
        createdAt: "2026-10-08T20:00:00Z",
      },
    ]);
    const submit = vi.spyOn(runGroupsApi, "submitComparison").mockResolvedValue(comparisonOf(2));
    const user = userEvent.setup();
    await pickGatewayTarget(user);
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Prompts" }),
      await screen.findByRole("option", { name: /tighter security prompt/ }),
    );
    await user.click(screen.getByRole("checkbox", { name: "Also run the image's own skills to compare" }));

    const cap = screen.getByRole("spinbutton", { name: /Max concurrent trials/ });
    await user.clear(cap);
    await user.type(cap, "1");

    expect(screen.getByText(/cannot be shared across the 2 compared versions/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeDisabled();
    expect(submit).not.toHaveBeenCalled();
  });

  /** Files as a folder picker reports them, each with its path under the picked folder. */
  function folderFiles(paths: readonly string[]): File[] {
    return paths.map((path) => {
      const file = new File([`# ${path}\n`], path.split("/").pop()!);
      Object.defineProperty(file, "webkitRelativePath", { value: path });
      return file;
    });
  }

  it("uploads a picked skills folder and selects the stored overlay", async () => {
    const overlay = {
      overlayId: "5a0c1b7e-2f4d-4e8a-9b61-3c2d1e0f9a87",
      label: "skills",
      folders: ["review-security"],
      fileCount: 1,
      manifestDigest: `sha256:${"e".repeat(64)}`,
      createdAt: "2026-10-09T10:00:00Z",
    };
    const upload = vi
      .spyOn(skillOverlaysApi, "uploadSkillOverlay")
      .mockImplementation(async () => {
        vi.mocked(skillOverlaysApi.fetchSkillOverlays).mockResolvedValue([overlay]);
        return overlay;
      });
    const user = userEvent.setup();
    await pickGatewayTarget(user);

    await user.upload(
      screen.getByLabelText("Upload a skills folder"),
      folderFiles(["skills/review-security/SKILL.md"]),
    );

    await waitFor(() =>
      expect(screen.getByRole("combobox", { name: "Prompts" })).toHaveValue(overlay.overlayId),
    );
    const [input] = upload.mock.calls[0]!;
    expect(input.label).toBe("skills");
    expect(input.picked.map(({ path }) => path)).toEqual(["skills/review-security/SKILL.md"]);
    expect(screen.getByText(/Replaces review-security/)).toBeInTheDocument();
  });

  it("holds the compare choice still while an upload is in flight", async () => {
    vi.mocked(skillOverlaysApi.fetchSkillOverlays).mockResolvedValue([
      {
        overlayId: "8e37a62f-4dc0-4ad3-99b4-76f0f3e24110",
        label: "tighter security prompt",
        folders: ["review-security"],
        fileCount: 1,
        manifestDigest: `sha256:${"d".repeat(64)}`,
        createdAt: "2026-10-08T20:00:00Z",
      },
    ]);
    vi.spyOn(skillOverlaysApi, "uploadSkillOverlay").mockReturnValue(new Promise(() => {}));
    const user = userEvent.setup();
    await pickGatewayTarget(user);
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Prompts" }),
      await screen.findByRole("option", { name: /tighter security prompt/ }),
    );

    await user.upload(
      screen.getByLabelText("Upload a skills folder"),
      folderFiles(["skills/review-security/SKILL.md"]),
    );

    expect(
      screen.getByRole("checkbox", { name: "Also run the image's own skills to compare" }),
    ).toBeDisabled();
  });

  it("shows why an upload was refused and keeps the image's skills", async () => {
    vi.spyOn(skillOverlaysApi, "uploadSkillOverlay").mockRejectedValue(
      new Error("No SKILL.md in: review-tests"),
    );
    const user = userEvent.setup();
    await pickGatewayTarget(user);

    await user.upload(
      screen.getByLabelText("Upload a skills folder"),
      folderFiles(["skills/review-tests/notes.md"]),
    );

    expect(await screen.findByRole("alert")).toHaveTextContent("No SKILL.md in: review-tests");
    expect(screen.getByRole("combobox", { name: "Prompts" })).toHaveValue("");
  });

  it("submits untouched unloaded Studio settings with unknown lanes for worker auto-load", async () => {
    const alias = "sh-1a2b3c4d-muse";
    vi.mocked(api.fetchEndpoints).mockResolvedValue([{
      id: "1a2b3c4d-0000-4000-8000-000000000001", label: "Studio", access: "relay",
      hasUpstreamKey: false, anthropicDialect: true, status: "connected", createdAt: "2026-09-02T10:00:00Z",
      models: [{modelId: "muse", displayName: "MUSE", gatewayAlias: alias,
        harborModelName: `openai/${alias}`, supportsTools: true, supportsVision: false, supportsReasoning: null,
        contextLength: null, loaded: false, modelFormat: "gguf", quantization: "Q4_K_M",
        declaredQuantization: null, quantizationSource: "probed", trainingContextLength: 128000,
        parameterCount: null, sizeBytes: null, parallelSlots: null, speculativeDecoding: null,
        serverBuild: null, judgeCertified: true, seenAt: "2026-09-02T10:00:00Z",
        loadOptions: {nativeContextLength: 128000, contextLength: null, parallelSlots: null,
          ggufVariant: "Q4_K_M", speculativeDecoding: null, serverBuild: null}}],
    }]);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)], total: 1, limit: 500, offset: 0,
    });
    const agent = gatewayOnlyEntry();
    stubAgentRoster({items: [{...agent, selfHostedModels: {
      state: "gateway_proven", freshness: "fresh", choices: [alias], models: [{
        providerModelId: alias, harborModelName: `openai/${alias}`, displayName: "MUSE",
        contextLength: null, inputModalities: ["text"], outputModalities: ["text"],
        supportedParameters: [], price: null, efforts: [], isFree: true, available: true,
      }],
    }}], total: 1, limit: 100, offset: 0});
    vi.spyOn(api, "setEndpointModelSampling").mockResolvedValue(undefined);
    const load = vi.spyOn(api, "loadStudioModel");
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup").mockResolvedValue(runGroup());
    const user = userEvent.setup();
    await renderLauncher();
    await screen.findByRole("option", {name: /grok-build/});
    await user.selectOptions(screen.getByRole("combobox", {name: "Harness"}), "grok-build");
    await user.selectOptions(screen.getByRole("combobox", {name: "grok-build route"}),
      "self-hosted:endpoint:1a2b3c4d-0000-4000-8000-000000000001");
    await user.click(screen.getByRole("combobox", {name: "grok-build model"}));
    await user.click(await screen.findByRole("option", {name: /MUSE/}));
    expect(screen.getByLabelText("Lanes")).toHaveValue(null);
    expect(screen.getByRole("button", {name: "Save settings"})).toBeDisabled();
    await user.click(screen.getByRole("button", {name: "Load and run"}));
    await waitFor(() => expect(submit).toHaveBeenCalledOnce());
    expect(load).not.toHaveBeenCalled();
    expect(submit.mock.calls[0]?.[0].run.targets).toEqual([
      {harness: "grok-build", providerModelId: alias},
    ]);
  });

  it("refuses an entry model and a different judge on one Studio server before saving", async () => {
    const alias = "sh-1a2b3c4d-muse";
    vi.mocked(api.fetchEndpoints).mockResolvedValue([{
      id: "1a2b3c4d-0000-4000-8000-000000000001", label: "Studio", access: "relay",
      hasUpstreamKey: false, anthropicDialect: true, status: "connected", createdAt: "2026-09-02T10:00:00Z",
      models: [{modelId: "muse", displayName: "MUSE", gatewayAlias: alias,
        harborModelName: `openai/${alias}`, supportsTools: true, supportsVision: false, supportsReasoning: null,
        contextLength: null, loaded: false, modelFormat: "gguf", quantization: "Q4_K_M",
        declaredQuantization: null, quantizationSource: "probed", trainingContextLength: 128000,
        parameterCount: null, sizeBytes: null, parallelSlots: null, speculativeDecoding: null,
        serverBuild: null, judgeCertified: true, seenAt: "2026-09-02T10:00:00Z",
        loadOptions: {nativeContextLength: 128000, contextLength: null, parallelSlots: null,
          ggufVariant: "Q4_K_M", speculativeDecoding: null, serverBuild: null}}],
    }]);
    const judgeAlias = "sh-1a2b3c4d-nemotron";
    const endpoints = await api.fetchEndpoints();
    const entryModel = endpoints[0]!.models[0]!;
    vi.mocked(api.fetchEndpoints).mockResolvedValue([{...endpoints[0]!, models: [entryModel,
      {...entryModel, modelId: "nemotron", displayName: "Nemotron", gatewayAlias: judgeAlias,
        harborModelName: `openai/${judgeAlias}`, loadOptions: {...entryModel.loadOptions!, contextLength: 128000, parallelSlots: 1}},
    ]}]);
    vi.mocked(api.fetchJudgeCatalog).mockResolvedValue([{
      id: "self-hosted", state: "live", label: "Self-hosted", credentialProvider: "openai", credentialKinds: [],
      credentialRequired: false, judgeRoutePrefix: "openai",
      models: [{slug: judgeAlias, efforts: []}],
    }]);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)], total: 1, limit: 500, offset: 0,
    });
    const agent = gatewayOnlyEntry();
    stubAgentRoster({items: [{...agent, selfHostedModels: {
      state: "gateway_proven", freshness: "fresh", choices: [alias], models: [{
        providerModelId: alias, harborModelName: `openai/${alias}`, displayName: "MUSE",
        contextLength: null, inputModalities: ["text"], outputModalities: ["text"],
        supportedParameters: [], price: null, efforts: [], isFree: true, available: true,
      }],
    }}], total: 1, limit: 100, offset: 0});
    const sampling = vi.spyOn(api, "setEndpointModelSampling").mockResolvedValue(undefined);
    const load = vi.spyOn(api, "loadStudioModel");
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup").mockResolvedValue(runGroup());
    const user = userEvent.setup();
    await renderLauncher();
    await screen.findByRole("option", {name: /grok-build/});
    await user.selectOptions(screen.getByRole("combobox", {name: "Harness"}), "grok-build");
    await user.selectOptions(screen.getByRole("combobox", {name: "grok-build route"}),
      "self-hosted:endpoint:1a2b3c4d-0000-4000-8000-000000000001");
    await user.click(screen.getByRole("combobox", {name: "grok-build model"}));
    await user.click(await screen.findByRole("option", {name: /MUSE/}));
    await user.selectOptions(screen.getByRole("combobox", {name: "judge"}), "self-hosted");
    await user.selectOptions(screen.getByRole("combobox", {name: /^judge model/}), judgeAlias);
    await user.click(screen.getByRole("button", {name: "Load and run"}));
    expect(await screen.findByText(/one model at a time/)).toBeVisible();
    expect(submit).not.toHaveBeenCalled();
    expect(sampling).not.toHaveBeenCalled();
    expect(load).not.toHaveBeenCalled();
  });

  it("launches different Studio aliases on one server as separate sibling groups", async () => {
    const alias = "sh-1a2b3c4d-muse";
    vi.mocked(api.fetchEndpoints).mockResolvedValue([{
      id: "1a2b3c4d-0000-4000-8000-000000000001", label: "Studio", access: "relay",
      hasUpstreamKey: false, anthropicDialect: true, status: "connected", createdAt: "2026-09-02T10:00:00Z",
      models: [{modelId: "muse", displayName: "MUSE", gatewayAlias: alias,
        harborModelName: `openai/${alias}`, supportsTools: true, supportsVision: false, supportsReasoning: null,
        contextLength: 128000, loaded: false, modelFormat: "gguf", quantization: "Q4_K_M",
        declaredQuantization: null, quantizationSource: "probed", trainingContextLength: 128000,
        parameterCount: null, sizeBytes: null, parallelSlots: 1, speculativeDecoding: null,
        serverBuild: null, judgeCertified: true, seenAt: "2026-09-02T10:00:00Z",
        loadOptions: {nativeContextLength: 128000, contextLength: 128000, parallelSlots: 1,
          ggufVariant: "Q4_K_M", speculativeDecoding: null, serverBuild: null}}],
    }]);
    const secondAlias = "sh-1a2b3c4d-nemotron";
    const endpoints = await api.fetchEndpoints();
    const entryModel = endpoints[0]!.models[0]!;
    vi.mocked(api.fetchEndpoints).mockResolvedValue([{...endpoints[0]!, models: [entryModel,
      {...entryModel, modelId: "nemotron", displayName: "Nemotron", gatewayAlias: secondAlias,
        harborModelName: `openai/${secondAlias}`, loadOptions: {...entryModel.loadOptions!, contextLength: 128000, parallelSlots: 1}},
    ]}]);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)], total: 1, limit: 500, offset: 0,
    });
    const agent = {...gatewayOnlyEntry(), harnessVersions: {
      versions: ["1.0.0", "0.9.0"], newestVersion: "1.0.0", syncedAt: "2026-10-07T10:00:00Z",
    }};
    stubAgentRoster({items: [{...agent, selfHostedModels: {
      state: "gateway_proven", freshness: "fresh", choices: [alias, secondAlias], models: [alias, secondAlias].map((modelAlias) => ({
        providerModelId: modelAlias, harborModelName: `openai/${modelAlias}`, displayName: modelAlias === alias ? "MUSE" : "Nemotron",
        contextLength: 128000, inputModalities: ["text"], outputModalities: ["text"],
        supportedParameters: [], price: null, efforts: [], isFree: true, available: true,
      })),
    }}], total: 1, limit: 100, offset: 0});
    const sampling = vi.spyOn(api, "setEndpointModelSampling").mockResolvedValue(undefined);
    const load = vi.spyOn(api, "loadStudioModel").mockResolvedValue({state: "loaded", phase: null, fraction: null, bytesLoaded: null, bytesTotal: null, startedAt: null, error: null});
    const submit = vi.spyOn(runGroupsApi, "submitComparison").mockResolvedValue(comparisonOf(2));
    const user = userEvent.setup();
    await renderLauncher();
    await screen.findByRole("option", {name: /grok-build/});
    await user.selectOptions(screen.getByRole("combobox", {name: "Harness"}), "grok-build");
    await user.selectOptions(screen.getByRole("combobox", {name: "grok-build route"}),
      "self-hosted:endpoint:1a2b3c4d-0000-4000-8000-000000000001");
    await user.click(screen.getByRole("combobox", {name: "grok-build model"}));
    await user.click(await screen.findByRole("option", {name: /MUSE/}));
    await user.selectOptions(screen.getByRole("combobox", {name: "Harness"}), "grok-build");
    await user.selectOptions(screen.getAllByRole("combobox", {name: "grok-build route"})[1]!,
      "self-hosted:endpoint:1a2b3c4d-0000-4000-8000-000000000001");
    await typeHarnessVersion(user, screen.getAllByRole("combobox", {name: "grok-build version"})[1]!, "0.9.0");
    await user.click(screen.getAllByRole("combobox", {name: "grok-build model"})[1]!);
    await user.click((await screen.findAllByRole("option", {name: /Nemotron/}))[1]!);
    await user.click(screen.getByRole("button", {name: "Load and run"}));
    await waitFor(() => expect(submit).toHaveBeenCalledOnce());
    expect(sampling).toHaveBeenCalledTimes(2);
    expect(load).toHaveBeenCalledTimes(2);
    expect(submit.mock.calls[0]?.[0].runs.map((run) => run.targets)).toEqual([
      [{harness: "grok-build", providerModelId: alias}],
      [{harness: "grok-build", providerModelId: secondAlias}],
    ]);
  });

  it("awaits the Studio judge settings and refuses a failed load before submission", async () => {
    const alias = "sh-1a2b3c4d-muse";
    vi.mocked(api.fetchJudgeCatalog).mockResolvedValue([{
      id: "self-hosted", state: "live", label: "Self-hosted", credentialProvider: "openai", credentialKinds: [],
      credentialRequired: false, judgeRoutePrefix: "openai", models: [{slug: alias, efforts: []}],
    }]);
    vi.mocked(api.fetchEndpoints).mockResolvedValue([{
      id: "1a2b3c4d-0000-4000-8000-000000000001", label: "Studio", access: "relay",
      hasUpstreamKey: false, anthropicDialect: true, status: "connected", createdAt: "2026-09-02T10:00:00Z",
      models: [{modelId: "muse", displayName: "MUSE", gatewayAlias: alias,
        harborModelName: `openai/${alias}`, supportsTools: true, supportsVision: false, supportsReasoning: null,
        contextLength: 4096, loaded: true, modelFormat: "gguf", quantization: "Q4_K_M",
        declaredQuantization: null, quantizationSource: "probed", trainingContextLength: 128000,
        parameterCount: null, sizeBytes: null, parallelSlots: 1, speculativeDecoding: null,
        serverBuild: null, judgeCertified: true, seenAt: "2026-09-02T10:00:00Z",
        loadOptions: {nativeContextLength: 128000, contextLength: 4096, parallelSlots: 1,
          ggufVariant: "Q4_K_M", speculativeDecoding: null, serverBuild: null}}],
    }]);
    vi.spyOn(api, "setEndpointModelSampling").mockResolvedValue(undefined);
    const load = vi.spyOn(api, "loadStudioModel").mockResolvedValue({state: "failed",
      phase: null, fraction: null, bytesLoaded: null, bytesTotal: null, startedAt: null,
      error: "requested 128000, actual 4096"});
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup").mockResolvedValue(runGroup());
    const user = userEvent.setup();
    await pickGatewayTarget(user);
    await user.selectOptions(screen.getByRole("combobox", {name: "judge"}), "self-hosted");
    await user.selectOptions(screen.getByRole("combobox", {name: /^judge model/}), alias);
    fireEvent.change(screen.getByLabelText("Context length"), {target: {value: "128000"}});
    await user.click(screen.getByRole("button", {name: "Launch run group"}));
    await waitFor(() => expect(load).toHaveBeenCalledWith(expect.any(String), alias,
      expect.objectContaining({contextLength: 128000})));
    expect(submit).not.toHaveBeenCalled();
    expect(await screen.findByRole("button", {name: "Retry launch"})).toBeEnabled();
  });

  it.each([true, false])("checks fresh Studio judge certification after settings save (changed: %s)", async (changed) => {
    const alias = "sh-1a2b3c4d-muse";
    vi.mocked(api.fetchJudgeCatalog).mockResolvedValue([{
      id: "self-hosted", state: "live", label: "Self-hosted", credentialProvider: "openai", credentialKinds: [],
      credentialRequired: false, judgeRoutePrefix: "openai", models: [{slug: alias, efforts: []}],
    }]);
    vi.mocked(api.fetchEndpoints).mockResolvedValue([{
      id: "1a2b3c4d-0000-4000-8000-000000000001", label: "Studio", access: "relay",
      hasUpstreamKey: false, anthropicDialect: true, status: "connected", createdAt: "2026-09-02T10:00:00Z",
      models: [{modelId: "muse", displayName: "MUSE", gatewayAlias: alias,
        harborModelName: `openai/${alias}`, supportsTools: true, supportsVision: false, supportsReasoning: null,
        contextLength: 4096, loaded: true, modelFormat: "gguf", quantization: "Q4_K_M",
        declaredQuantization: null, quantizationSource: "probed", trainingContextLength: 128000,
        parameterCount: null, sizeBytes: null, parallelSlots: 1, speculativeDecoding: null,
        serverBuild: null, judgeCertified: true, seenAt: "2026-09-02T10:00:00Z",
        loadOptions: {nativeContextLength: 128000, contextLength: 4096, parallelSlots: 1,
          ggufVariant: "Q4_K_M", speculativeDecoding: null, serverBuild: null}}],
    }]);
    vi.spyOn(api, "setEndpointModelSampling").mockImplementation(async () => {
      if (!changed) return;
      const original = await api.fetchEndpoints();
      vi.mocked(api.fetchEndpoints).mockResolvedValue(original.map((endpoint) => ({...endpoint,
        models: endpoint.models.map((model) => ({...model, judgeCertified: false})),
      })));
    });
    const certify = vi.spyOn(api, "certifyEndpointJudge");
    vi.spyOn(api, "studioLoadProgress").mockResolvedValue({state: "loaded", phase: null,
      fraction: null, bytesLoaded: null, bytesTotal: null, startedAt: null, error: null});
    const load = vi.spyOn(api, "loadStudioModel").mockResolvedValue({state: "loaded",
      phase: null, fraction: null, bytesLoaded: null, bytesTotal: null, startedAt: null,
      error: null});
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup").mockResolvedValue(runGroup());
    const user = userEvent.setup();
    await pickGatewayTarget(user);
    await user.selectOptions(screen.getByRole("combobox", {name: "judge"}), "self-hosted");
    await user.selectOptions(screen.getByRole("combobox", {name: /^judge model/}), alias);
    if (changed) fireEvent.change(screen.getByLabelText("Context length"), {target: {value: "128000"}});
    await user.click(screen.getByRole("button", {name: "Launch run group"}));
    if (changed) {
      expect(await screen.findByText(/Servers.*Certify judge/)).toBeVisible();
      expect(load).toHaveBeenCalledOnce();
      expect(submit).not.toHaveBeenCalled();
    } else {
      await waitFor(() => expect(submit).toHaveBeenCalledOnce());
      expect(load).not.toHaveBeenCalled();
    }
    expect(certify).not.toHaveBeenCalled();
  });

  it.each(["loaded", "failed"] as const)("rebinds a judge variant alias after %s settlement and holds the obsolete launch request", async (outcome) => {
    const alias = "sh-1a2b3c4d-muse";
    vi.mocked(api.fetchJudgeCatalog).mockResolvedValue([{
      id: "self-hosted", state: "live", label: "Self-hosted", credentialProvider: "openai", credentialKinds: [],
      credentialRequired: false, judgeRoutePrefix: "openai", models: [{slug: alias, efforts: []}],
    }]);
    vi.mocked(api.fetchEndpoints).mockResolvedValue([{
      id: "1a2b3c4d-0000-4000-8000-000000000001", label: "Studio", access: "relay",
      hasUpstreamKey: false, anthropicDialect: true, status: "connected", createdAt: "2026-09-02T10:00:00Z",
      models: [{modelId: "muse", displayName: "MUSE", gatewayAlias: alias,
        harborModelName: `openai/${alias}`, supportsTools: true, supportsVision: false, supportsReasoning: null,
        contextLength: 4096, loaded: true, modelFormat: "gguf", quantization: "Q4_K_M",
        declaredQuantization: null, quantizationSource: "probed", trainingContextLength: 128000,
        parameterCount: null, sizeBytes: null, parallelSlots: 1, speculativeDecoding: null,
        serverBuild: null, judgeCertified: true, seenAt: "2026-09-02T10:00:00Z",
        loadOptions: {nativeContextLength: 128000, contextLength: 4096, parallelSlots: 1,
          ggufVariant: "Q4_K_M", speculativeDecoding: null, serverBuild: null}}],
    }]);
    vi.spyOn(api, "setEndpointModelSampling").mockResolvedValue(undefined);
    const load = vi.spyOn(api, "loadStudioModel");
    const refresh = vi.spyOn(api, "refreshEndpoint").mockRejectedValue(new Error("redundant probe failed"));
    vi.spyOn(api, "studioLoadProgress").mockResolvedValue({state: "loaded", phase: null,
      fraction: null, bytesLoaded: null, bytesTotal: null, startedAt: null, error: null});
    const updatedAlias = "sh-1a2b3c4d-muse-q8";
    load.mockImplementation(async () => {
      const original = await api.fetchEndpoints();
      vi.mocked(api.fetchEndpoints).mockResolvedValue(original.map((endpoint) => ({...endpoint,
        models: endpoint.models.map((model) => ({...model, gatewayAlias: updatedAlias,
          contextLength: 128000, loadOptions: {...model.loadOptions!, contextLength: 128000,
            requested: {contextLength: 128000, lanes: 1, ggufVariant: "Q8_0", cacheTypeKv: null,
              speculativeType: null, gpuMemoryMode: null, llamaExtraArgs: []}},
          harborModelName: `openai/${updatedAlias}`}))})));
      vi.mocked(api.fetchJudgeCatalog).mockResolvedValue([{
        id: "self-hosted", state: "live", label: "Self-hosted", credentialProvider: "openai", credentialKinds: [],
        credentialRequired: false, judgeRoutePrefix: "openai", models: [{slug: updatedAlias, efforts: []}],
      }]);
      return {state: original[0]!.models[0]!.gatewayAlias === alias ? outcome : "loaded", phase: null, fraction: null, bytesLoaded: null, bytesTotal: null, startedAt: null, error: null};
    });
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup").mockResolvedValue(runGroup());
    const user = userEvent.setup();
    await pickGatewayTarget(user);
    await user.selectOptions(screen.getByRole("combobox", {name: "judge"}), "self-hosted");
    await user.selectOptions(screen.getByRole("combobox", {name: /^judge model/}), alias);
    fireEvent.change(screen.getByLabelText("Context length"), {target: {value: "128000"}});
    fireEvent.change(screen.getByLabelText("GGUF variant"), {target: {value: "Q8_0"}});
    await user.click(screen.getByRole("button", {name: "Launch run group"}));
    await waitFor(() => expect(load).toHaveBeenCalledWith(expect.any(String), alias,
      expect.objectContaining({contextLength: 128000})));
    expect(submit).not.toHaveBeenCalled();
    expect(screen.getByRole("combobox", {name: /^judge model/})).toHaveValue(updatedAlias);
    expect(screen.getByText(outcome === "loaded" ? /Model variant updated/ : /Model settings were not applied/)).toBeVisible();
    expect(screen.getByLabelText("GGUF variant")).toHaveValue("Q8_0");
    expect(screen.getByLabelText("Context length")).toHaveValue(128000);
    expect(await screen.findByRole("button", {name: "Retry launch"})).toBeEnabled();
    await user.click(screen.getByRole("button", {name: "Retry launch"}));
    await waitFor(() => expect(submit).toHaveBeenCalledOnce());
    expect(submit.mock.calls[0]?.[0].run.env?.REWARDKIT_JUDGE).toBe(`openai/${updatedAlias}`);
    expect(refresh).not.toHaveBeenCalled();
  });

  it.each([
    "renamed", "uncertified", "roster updates first", "run joins save", "target only", "detail rejected", "REST refetch pending",
  ] as const)("checks the Studio target and judge after Studio settings settle (%s)", async (scenario) => {
    const renamed = scenario !== "uncertified";
    const rosterFirst = scenario === "roster updates first";
    const joinsSave = scenario === "run joins save";
    const targetOnly = scenario === "target only";
    const detailRejected = scenario === "detail rejected";
    const restRefetchPending = scenario === "REST refetch pending";
    const endpointId = "1a2b3c4d-0000-4000-8000-000000000001";
    const previousAlias = "sh-1a2b3c4d-muse";
    const currentAlias = renamed ? "sh-1a2b3c4d-muse-q8" : previousAlias;
    const createdAt = "2026-09-02T10:00:00Z";
    const oldModel = {
      model_id: "muse", display_name: "MUSE", gateway_alias: previousAlias,
      harbor_model_name: `openai/${previousAlias}`, supports_tools: true, supports_vision: false,
      supports_reasoning: null, context_length: 4096, loaded: true, quantization: "Q4_K_M",
      judge_certified: true, judge_certified_at: null, judge_certification_reason: null,
      seen_at: createdAt, disappeared_at: null, parallel_slots: 1,
      load_options: {native_context_length: 128000, context_length: 4096, parallel_slots: 1,
        gguf_variant: "Q4_K_M", speculative_decoding: null, server_build: null},
    };
    const display = {
      label: "Studio", access: "relay", server_kind: "unsloth_studio", public_url: null,
      relay_port: null, has_upstream_key: false, anthropic_dialect: true, last_probe_at: null,
      models: [oldModel],
    };
    vi.spyOn(zeroReads, "useZeroVaultEndpoints").mockReturnValue(restRefetchPending ? undefined : [{
      endpointId, userId: "dev-contributor", createdAt: Date.parse(createdAt), revokedAt: null,
      status: "connected", lastSeenAt: null, display,
    }]);
    const judgeCatalog = {
      id: "self-hosted", state: "live" as const, label: "Self-hosted", credentialProvider: "openai",
      credentialKinds: [], credentialRequired: false, judgeRoutePrefix: "openai",
    };
    vi.mocked(api.fetchJudgeCatalog).mockResolvedValue([{...judgeCatalog, models: [{slug: previousAlias, efforts: []}]}]);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({items: [task(1)], total: 1, limit: 500, offset: 0});
    const agent = {...gatewayOnlyEntry(), selfHostedModels: {
      state: "gateway_proven", freshness: "fresh", choices: [previousAlias], models: [{
        providerModelId: previousAlias, harborModelName: `openai/${previousAlias}`, displayName: "MUSE",
        contextLength: 4096, inputModalities: ["text"], outputModalities: ["text"],
        supportedParameters: [], price: null, efforts: [], isFree: true, available: true,
      }],
    }} satisfies AgentRosterEntry;
    const roster = stubAgentRoster({ items: [agent] });
    const judgeRefresh = Promise.withResolvers<void>();
    const detailRead = Promise.withResolvers<void>();
    const restRefresh = Promise.withResolvers<void>();
    const oldEndpoint = api.endpointFromWire(api.endpointWireSchema.parse({
      ...display, endpoint_id: endpointId, created_at: createdAt, last_seen_at: null, revoked_at: null, status: "connected",
    }));
    if (restRefetchPending) vi.mocked(api.fetchEndpoints).mockResolvedValue([oldEndpoint]);
    const detail = vi.fn(/** Only the owner detail has the new alias while Zero still reports the old one. */ async () => {
      if (joinsSave) await detailRead.promise;
      if (detailRejected) return Response.json({detail: "Could not read the Studio endpoint."}, {status: 503});
      return Response.json({
        ...display, endpoint_id: endpointId, created_at: createdAt, last_seen_at: null, revoked_at: null,
        status: "connected", models: [{...oldModel, gateway_alias: currentAlias, harbor_model_name: `openai/${currentAlias}`,
          context_length: 128000, judge_certified: false,
          load_options: {...oldModel.load_options, context_length: 128000, gguf_variant: renamed ? "Q8_0" : "Q4_K_M"}}],
      });
    });
    const previousFetch = globalThis.fetch;
    vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) =>
      String(input).endsWith(`/settings/endpoints/${endpointId}`) && init?.method === "GET"
        ? detail()
        : previousFetch(input, init));
    const status = {state: "loaded" as const, phase: null, fraction: null, bytesLoaded: null,
      bytesTotal: null, startedAt: null, error: null};
    const load = vi.spyOn(api, "loadStudioModel").mockImplementation(/** The post-load catalog updates before the endpoint replica. */ async () => {
      if (rosterFirst) {
        roster.serve({items: [{...agent, selfHostedModels: {
          ...agent.selfHostedModels,
          choices: [currentAlias],
          models: agent.selfHostedModels.models.map((model) => ({
            ...model, providerModelId: currentAlias, harborModelName: `openai/${currentAlias}`,
          })),
        }}]});
      }
      vi.mocked(api.fetchJudgeCatalog).mockImplementation(/** Hold judge invalidation while the roster publishes the new alias. */ async () => {
        if (rosterFirst || restRefetchPending) await judgeRefresh.promise;
        const aliases = joinsSave ? [previousAlias, currentAlias] : [detailRejected ? previousAlias : currentAlias];
        return [{...judgeCatalog, models: aliases.map((slug) => ({slug, efforts: []}))}];
      });
      return status;
    });
    vi.spyOn(api, "studioLoadProgress").mockResolvedValue(status);
    vi.spyOn(api, "setEndpointModelSampling").mockResolvedValue(undefined);
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup").mockResolvedValue(runGroup());
    const slot = launchDraftSlot("dev-contributor", sourceKey(datasetSource(DATASET_ID)), "tasks");
    writeLaunchDraft(slot, {
      targets: [{harness: "grok-build", providerModelId: previousAlias}],
      rounds: 1, maxConcurrency: null, useActiveSkill: false,
      skillOverlay: {overlayId: "", compare: false}, automaticRetries: 1, runLane: "docker",
      judge: {backend: targetOnly ? "" : "self-hosted", model: targetOnly ? "" : previousAlias, effort: "", credentialId: ""},
    });
    try {
      const { client } = await renderLauncher();
      const context = await screen.findByLabelText("Context length");
      if (!targetOnly) expect(screen.getByRole("combobox", {name: /^judge model/})).toHaveValue(previousAlias);
      expect(detail).not.toHaveBeenCalled();
      expect(api.fetchEndpoints).toHaveBeenCalledTimes(restRefetchPending ? 1 : 0);
      fireEvent.change(context, {target: {value: "128000"}});
      if (renamed) fireEvent.change(screen.getByLabelText("GGUF variant"), {target: {value: "Q8_0"}});
      if (joinsSave) {
        await act(async () => { fireEvent.click(screen.getByRole("button", {name: "Save settings"})); });
        expect(detail).toHaveBeenCalledOnce();
      }
      const launch = screen.getByRole("button", {name: "Launch run group"});
      expect(launch).toBeEnabled();
      await act(async () => { fireEvent.click(launch); });
      if (joinsSave) {
        expect(submit).not.toHaveBeenCalled();
        await act(async () => { detailRead.resolve(); });
      }
      expect(load).toHaveBeenCalledOnce();
      if (rosterFirst) {
        await waitFor(/** The agent roster finishes its refresh before the load action. */ () =>
          expect(client.getQueryData<AgentRosterEntry>(queryKeys.agentModels("dev-contributor", "grok-build"))
            ?.selfHostedModels?.choices).toEqual([currentAlias]));
        await act(async () => { judgeRefresh.resolve(); });
      }
      if (restRefetchPending) {
        const key = queryKeys.endpoints("dev-contributor");
        const state = () => client.getQueryState(key);
        await waitFor(/** The load's REST refresh has completed while judge invalidation still waits. */ () => {
          expect(api.fetchEndpoints).toHaveBeenCalledTimes(3);
          expect(state()).toMatchObject({status: "success", fetchStatus: "idle", isInvalidated: false});
        });
        vi.mocked(api.fetchEndpoints).mockImplementation(/** Independently start a pending background list refresh. */ async () => {
          await restRefresh.promise;
          return [oldEndpoint];
        });
        await act(async () => { void client.refetchQueries({queryKey: key, exact: true}); });
        expect(state()).toMatchObject({status: "success", fetchStatus: "fetching", isInvalidated: false});
        await act(async () => { judgeRefresh.resolve(); });
      }
      expect(submit).not.toHaveBeenCalled();
      const expectedAlias = detailRejected ? previousAlias : currentAlias;
      expect(readLaunchDraft(slot)?.targets[0]?.providerModelId).toBe(expectedAlias);
      if (!targetOnly) expect(screen.getByRole("combobox", {name: /^judge model/})).toHaveValue(expectedAlias);
      if (detailRejected) {
        expect(screen.getByText(/Model settings were not applied/)).toBeVisible();
        expect(screen.getAllByText("Could not read the Studio endpoint.")[0]).toBeVisible();
      } else {
        expect(screen.getByText(renamed ? /Model variant updated/ : /Servers.*Certify judge/)).toBeVisible();
      }
      expect(detail).toHaveBeenCalledOnce();
      expect(api.fetchEndpoints).toHaveBeenCalledTimes(restRefetchPending ? 4 : 0);
    } finally {
      judgeRefresh.resolve();
      detailRead.resolve();
      restRefresh.resolve();
      window.sessionStorage.clear();
      vi.unstubAllGlobals();
    }
  });

  it("offers no spend limit on a gateway launch and sends none", async () => {
    const submit = vi
      .spyOn(runGroupsApi, "submitRunGroup")
      .mockResolvedValue(runGroup({ nAttempts: 1 }));
    const user = userEvent.setup();
    await pickGatewayTarget(user);

    expect(screen.getByRole("spinbutton", { name: "Max concurrent trials" })).toBeEnabled();
    expect(screen.queryByRole("spinbutton", { name: "Max spend per task" })).toBeNull();
    expect(screen.queryByText(/for this launch/)).toBeNull();
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0].run).toMatchObject({ gateway: "litellm" });
    expect(submit.mock.calls[0]?.[0].run).not.toHaveProperty("maxSpendPerRunUsd");
  });

  it("offers no continue-until-budget control and sends none: each task decides", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({ items: [rosterEntry()], total: 1, limit: 100, offset: 0 });
    const submit = vi
      .spyOn(runGroupsApi, "submitRunGroup")
      .mockResolvedValue(runGroup({ nAttempts: 1 }));
    const user = userEvent.setup();
    await renderLauncher();
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");

    expect(
      screen.queryByRole("combobox", { name: "Keep agent working until time budget" }),
    ).toBeNull();
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]![0].run).not.toHaveProperty("continueUntilBudget");
  });

  it("pre-fills the cap from the judge credential's own registry default, with no roster listing it (442)", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    // Only aider on an API key: no roster choice lists the judge credential.
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const submit = vi
      .spyOn(runGroupsApi, "submitRunGroup")
      .mockResolvedValue(runGroup({ nAttempts: 1 }));
    const user = userEvent.setup();
    await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    await user.selectOptions(screen.getByRole("combobox", { name: "judge" }), "codex");
    await user.selectOptions(
      await screen.findByRole("combobox", { name: /^judge model/ }),
      "gpt-5.6-sol",
    );
    await user.selectOptions(
      await screen.findByRole("combobox", { name: "judge effort" }),
      "ultra",
    );
    await user.selectOptions(
      await screen.findByRole("combobox", { name: "judge credential" }),
      JUDGE_CREDENTIAL_ID,
    );

    const cap = await screen.findByRole("spinbutton", {
      name: "Max concurrent trials",
    });
    await waitFor(() => expect(cap).toHaveValue(2));

    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0]).toMatchObject({
      run: { maxConcurrency: 2 },
    });
  });

  it("re-fills an untouched judge prefill when a subscription target with its own default is picked later (442 review)", async () => {
    const subscriptionCredentialId = "9f6c1a2e-2b5a-4c3f-8e7d-6b1a2c3d4e5f";
    const subscriptionRoster: AgentRosterEntry = {
      ...rosterEntry(),
      name: "claude-code",
      credentialProvider: "anthropic",
      credentialKinds: ["oauth_subscription"],
      satisfyingCredentialId: subscriptionCredentialId,
      satisfyingCredentialSource: "byo_oauth",
      credentialChoices: [
        {
          credentialId: subscriptionCredentialId,
          kind: "oauth_subscription",
          source: "byo_oauth",
          label: "claude subscription",
          preferred: true,
          modelCatalog: rosterEntry().modelCatalog,
          defaultMaxConcurrency: 4,
        },
      ],
    };
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry(), subscriptionRoster],
      total: 2,
      limit: 100,
      offset: 0,
    });
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([
      runCredential(),
      judgeCredential("f170263d-a7da-4471-9eb4-97d1972ba455", "first judge"),
      judgeCredential(JUDGE_CREDENTIAL_ID, "chosen judge"),
      {
        id: subscriptionCredentialId,
        provider: "anthropic",
        kind: "oauth_subscription",
        label: "claude subscription",
        fingerprint: `sha256:${subscriptionCredentialId}`,
        hint: "auth.json",
        credentialSource: "byo_oauth",
        health: "valid",
        usable: true,
        isDefault: false,
        createdAt: "2026-08-31T12:00:00Z",
        defaultMaxConcurrency: 4,
      },
    ]);
    const submit = vi
      .spyOn(runGroupsApi, "submitRunGroup")
      .mockResolvedValue(runGroup({ nAttempts: 1 }));
    const user = userEvent.setup();
    await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    await user.selectOptions(screen.getByRole("combobox", { name: "judge" }), "codex");
    await user.selectOptions(
      await screen.findByRole("combobox", { name: /^judge model/ }),
      "gpt-5.6-sol",
    );
    await user.selectOptions(
      await screen.findByRole("combobox", { name: "judge effort" }),
      "ultra",
    );
    await user.selectOptions(
      await screen.findByRole("combobox", { name: "judge credential" }),
      JUDGE_CREDENTIAL_ID,
    );
    const cap = await screen.findByRole("spinbutton", {
      name: "Max concurrent trials",
    });
    await waitFor(() => expect(cap).toHaveValue(2));

    // The target's registry default takes precedence over the judge's.
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "claude-code",
    );
    await waitFor(() => expect(cap).toHaveValue(4));

    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0]).toMatchObject({
      run: { maxConcurrency: 4 },
    });
  });

  it("clears a live unavailable launch overlay after a later raw harness read (2594)", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: [task(1)], total: 1, limit: 500, offset: 0 });
    const base = rosterEntry();
    const route = { provider: "openrouter" as const, credentialId: CREDENTIAL_ID, credentialLabel: "Own key", gateway: "litellm" as const, catalog: base.modelCatalog };
    const routed = { ...base, credentialProvider: undefined, satisfyingCredentialId: undefined, satisfyingCredentialSource: undefined, modelCatalog: { state: "gateway_proven" as const, choices: [] }, modelRoutes: [route] };
    const roster = stubAgentRoster({ items: [routed, { ...routed, name: "goose" }] });
    const listing = vi.spyOn(api, "fetchCredentialModels")
      .mockResolvedValueOnce({ items: [], total: 0, freshness: "unavailable", reason: "provider_unavailable", liveAccountCatalog: true })
      .mockResolvedValue({ items: base.modelCatalog.models ?? [], total: 1, freshness: "fresh", liveAccountCatalog: true });
    const user = userEvent.setup();
    await renderLauncher();
    await user.selectOptions(await screen.findByRole("combobox", { name: "Harness" }), "aider");
    await waitFor(() => expect(listing).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getAllByText(/provider is unavailable/i).length).toBeGreaterThan(0));
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "goose");
    await waitFor(() => expect(roster.models).toHaveBeenCalledWith("goose", expect.any(AbortSignal), undefined, false, [CREDENTIAL_ID]));
    await waitFor(() => expect(screen.queryAllByText(/provider is unavailable/i)).toHaveLength(0));
    expect(screen.getByRole("combobox", { name: "aider model" })).toBeEnabled();
    expect(listing).toHaveBeenCalledTimes(2);
  });

  it("a target built before the roster named its credential takes it on the next roster refresh (488 review)", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    const bare = {
      ...rosterEntry(),
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
    };
    const rosterFetch = stubAgentRoster({ items: [bare], total: 1, limit: 100, offset: 0 });
    const listing = vi.spyOn(api, "fetchCredentialModels").mockResolvedValue({
      items: [],
      total: 0,
      freshness: "unavailable",
      reason: "listing_unsupported",
    });
    const user = userEvent.setup();
    const { client } = await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    expect(listing).not.toHaveBeenCalled();

    rosterFetch.serve({ items: [rosterEntry()] });
    const reads = rosterFetch.models.mock.calls.length;
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["agents", "dev-contributor"] });
    });
    await waitFor(() => expect(rosterFetch.models.mock.calls.length).toBeGreaterThan(reads));

    // The refreshed roster names the credential; the selector now discovers its listing.
    await waitFor(() => expect(listing).toHaveBeenCalledWith(CREDENTIAL_ID, expect.anything()));
  });

  it("does not show stale success or failure after controlled selection changes", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1), task(2), task(3)],
      total: 3,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    let resolveFirst!: (group: RunGroup) => void;
    let rejectSecond!: (cause: Error) => void;
    vi.spyOn(runGroupsApi, "submitRunGroup")
      .mockReturnValueOnce(
        new Promise((resolve) => {
          resolveFirst = resolve;
        }),
      )
      .mockReturnValueOnce(
        new Promise((_resolve, reject) => {
          rejectSecond = reject;
        }),
      );
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    const user = userEvent.setup();
    const controlled = (selected: number) => (
      <QueryClientProvider client={client}>
        <BenchmarkRunLauncher
          source={datasetSource(DATASET_ID)}
          devUserId="dev-contributor"
          taskSelection={{ mode: "subset", taskIds: [task(selected).id] }}
          selectedTaskCount={1}
          totalTaskCount={3}
        />
      </QueryClientProvider>
    );
    const view = render(controlled(1));
    fireEvent.click(await screen.findByRole("radio", { name: "Local Docker" }));

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    view.rerender(controlled(2));
    await act(async () => resolveFirst(runGroup({ selectedTaskCount: 1 })));
    expect(screen.queryByRole("status", { name: "" })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();

    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    view.rerender(controlled(3));
    await act(async () => rejectSecond(new Error("old selection failed")));
    expect(screen.queryByRole("status", { name: "" })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("refuses a subset a page handed it past the subset cap", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 600,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({ items: [rosterEntry()], total: 1, limit: 100, offset: 0 });
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup");
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    const user = userEvent.setup();
    const ids = Array.from({ length: MAX_SUBSET_TASKS + 1 }, (_, index) => `t-${index}`);
    render(
      <QueryClientProvider client={client}>
        <BenchmarkRunLauncher
          source={datasetSource(DATASET_ID)}
          devUserId="dev-contributor"
          taskSelection={{ mode: "subset", taskIds: ids }}
          selectedTaskCount={ids.length}
          totalTaskCount={600}
        />
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByRole("radio", { name: "Local Docker" }));
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");

    expect(
      screen.getByText(`Over the ${MAX_SUBSET_TASKS}-task subset limit: remove 1 to launch.`),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeDisabled();
    expect(submit).not.toHaveBeenCalled();
  });

  it("keeps Launch disabled while a launch from an earlier selection is in flight", async () => {
    // Code review 64bb60d71: a selection change re-armed Launch mid-flight.
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1), task(2)],
      total: 2,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    let resolveFirst!: (group: RunGroup) => void;
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup").mockReturnValueOnce(
      new Promise((resolve) => {
        resolveFirst = resolve;
      }),
    );
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    const user = userEvent.setup();
    const controlled = (selected: number) => (
      <QueryClientProvider client={client}>
        <BenchmarkRunLauncher
          source={datasetSource(DATASET_ID)}
          devUserId="dev-contributor"
          taskSelection={{ mode: "subset", taskIds: [task(selected).id] }}
          selectedTaskCount={1}
          totalTaskCount={2}
        />
      </QueryClientProvider>
    );
    const view = render(controlled(1));
    fireEvent.click(await screen.findByRole("radio", { name: "Local Docker" }));
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    view.rerender(controlled(2));

    expect(screen.getByRole("button", { name: "Launching…" })).toBeDisabled();
    await act(async () => resolveFirst(runGroup({ selectedTaskCount: 1 })));
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeEnabled();
    expect(submit).toHaveBeenCalledTimes(1);
  });

  it("shows a launch's result when the selection returns to it mid-flight (code review 193abab50)", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1), task(2)],
      total: 2,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    let resolveLaunch!: (group: RunGroup) => void;
    vi.spyOn(runGroupsApi, "submitRunGroup").mockReturnValueOnce(
      new Promise((resolve) => {
        resolveLaunch = resolve;
      }),
    );
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    const user = userEvent.setup();
    const controlled = (selected: number) => (
      <QueryClientProvider client={client}>
        <BenchmarkRunLauncher
          source={datasetSource(DATASET_ID)}
          devUserId="dev-contributor"
          taskSelection={{ mode: "subset", taskIds: [task(selected).id] }}
          selectedTaskCount={1}
          totalTaskCount={2}
        />
      </QueryClientProvider>
    );
    const view = render(controlled(1));
    fireEvent.click(await screen.findByRole("radio", { name: "Local Docker" }));
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    view.rerender(controlled(2));
    view.rerender(controlled(1));
    await act(async () => resolveLaunch(runGroup({ selectedTaskCount: 1 })));

    expect(await screen.findByRole("link", { name: "Open run group" })).toBeVisible();
  });

  it("keeps a result under its result key while the submitted selection narrows, and relaunches the narrower one", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1), task(2)],
      total: 2,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({ items: [rosterEntry()], total: 1, limit: 100, offset: 0 });
    const submit = vi
      .spyOn(runGroupsApi, "submitRunGroup")
      .mockResolvedValue(runGroup({ selectedTaskCount: 1 }));
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    const user = userEvent.setup();
    const controlled = (ids: readonly string[]) => (
      <QueryClientProvider client={client}>
        <BenchmarkRunLauncher
          source={datasetSource(DATASET_ID)}
          devUserId="dev-contributor"
          taskSelection={{ mode: "subset", taskIds: ids }}
          selectedTaskCount={ids.length}
          totalTaskCount={2}
          resultKey="picked-1-and-2"
        />
      </QueryClientProvider>
    );
    const view = render(controlled([task(1).id, task(2).id]));
    fireEvent.click(await screen.findByRole("radio", { name: "Local Docker" }));
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    expect(await screen.findByRole("link", { name: "Open run group" })).toBeVisible();

    // Task 1 turned unrunnable: the page narrows the selection but keeps the key.
    view.rerender(controlled([task(2).id]));
    expect(screen.getByRole("link", { name: "Open run group" })).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(2));
    expect(submit.mock.calls[0]![0].selection).toEqual({
      mode: "subset",
      taskIds: [task(1).id, task(2).id],
    });
    expect(submit.mock.calls[1]![0].selection).toEqual({ mode: "subset", taskIds: [task(2).id] });
  });

  it("keeps judge selection unresolved while its catalog is loading", async () => {
    vi.mocked(api.fetchJudgeCatalog).mockReturnValue(new Promise(() => undefined));
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const user = userEvent.setup();
    await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );

    expect(screen.getByRole("combobox", { name: "judge" })).toBeDisabled();
    expect(screen.getByText("loading judge catalog…")).toBeVisible();
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeDisabled();
  });

  it("reports a failed listing for the picked judge credential and holds launch", async () => {
    vi.mocked(api.fetchJudgeCatalog).mockImplementation(async (_signal, credentialId) => {
      if (credentialId === JUDGE_CREDENTIAL_ID) {
        throw new Error("picked credential listing failed");
      }
      return JUDGE_SOURCES;
    });
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const user = userEvent.setup();
    await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    await user.selectOptions(screen.getByRole("combobox", { name: "judge" }), "codex");
    await user.selectOptions(
      await screen.findByRole("combobox", { name: "judge credential" }),
      JUDGE_CREDENTIAL_ID,
    );

    expect(
      await screen.findByText(
        "Failed to load judge catalog: picked credential listing failed",
      ),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeDisabled();
  });

  it("holds launch while the picked judge credential's listing refreshes, and reports its failure", async () => {
    let refresh: Promise<typeof JUDGE_SOURCES> | null = null;
    let failRefresh: (error: Error) => void = () => undefined;
    vi.mocked(api.fetchJudgeCatalog).mockImplementation(async (_signal, credentialId) =>
      credentialId === JUDGE_CREDENTIAL_ID && refresh !== null ? refresh : JUDGE_SOURCES,
    );
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const user = userEvent.setup();
    const view = await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    await user.selectOptions(screen.getByRole("combobox", { name: "judge" }), "codex");
    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge credential" }),
      JUDGE_CREDENTIAL_ID,
    );
    await user.selectOptions(screen.getByRole("combobox", { name: /^judge model/ }), "gpt-5.6-sol");
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Launch run group" })).toBeEnabled(),
    );

    refresh = new Promise((_resolve, reject) => {
      failRefresh = reject;
    });
    act(() => {
      void view.client.invalidateQueries({
        queryKey: ["judge-catalog", "dev-contributor", JUDGE_CREDENTIAL_ID],
      });
    });
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Launch run group" })).toBeDisabled(),
    );

    await act(async () => {
      failRefresh(new Error("picked credential refresh failed"));
    });
    expect(
      await screen.findByText(
        "Failed to load judge catalog: picked credential refresh failed",
      ),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeDisabled();
  });

  it("reports a judge catalog failure and retries that resource", async () => {
    vi.mocked(api.fetchJudgeCatalog)
      .mockRejectedValueOnce(new Error("judge catalog unavailable"))
      .mockResolvedValue(JUDGE_SOURCES);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const user = userEvent.setup();
    await renderLauncher();

    expect(
      await screen.findByText(
        "Failed to load judge catalog: judge catalog unavailable",
      ),
    ).toBeVisible();
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    expect(screen.getByRole("combobox", { name: "judge" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeDisabled();

    await user.click(
      screen.getByRole("button", { name: "Retry judge catalog" }),
    );

    await waitFor(() => expect(api.fetchJudgeCatalog).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole("option", { name: /codex — Codex CLI/ })).toBeVisible();
    expect(screen.getByRole("combobox", { name: "judge" })).toBeEnabled();
    await user.selectOptions(screen.getByRole("combobox", { name: "judge" }), "");
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeEnabled();
  });

  it("does not diagnose an empty judge vault while credentials are loading", async () => {
    vi.mocked(api.fetchCredentials).mockReturnValue(new Promise(() => undefined));
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const user = userEvent.setup();
    await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge" }),
      "codex",
    );

    expect(screen.getByText("loading judge credentials…")).toBeVisible();
    expect(
      screen.queryByText(/no openai credential in the vault/),
    ).not.toBeInTheDocument();
  });

  it("reports a judge credential fetch failure and retries that resource", async () => {
    vi.mocked(api.fetchCredentials)
      .mockRejectedValueOnce(new Error("credential service unavailable"))
      .mockResolvedValue([
        runCredential(),
        judgeCredential(JUDGE_CREDENTIAL_ID, "recovered judge credential"),
      ]);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const user = userEvent.setup();
    await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge" }),
      "codex",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: /^judge model/ }),
      "gpt-5.6-sol",
    );

    expect(
      await screen.findByText(
        "Failed to load judge credentials: credential service unavailable",
      ),
    ).toBeVisible();
    expect(
      screen.queryByText(/no openai credential in the vault/),
    ).not.toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "Retry judge credentials" }),
    );

    await waitFor(() => expect(api.fetchCredentials).toHaveBeenCalledTimes(2));
    expect(
      await screen.findByText(
        /judge credential: recovered judge credential \(openai\)/,
      ),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeEnabled();
  });

  it("refuses an incomplete selected judge configuration", async () => {
    vi.mocked(api.fetchJudgeCatalog).mockResolvedValue(JUDGE_SOURCES);
    vi.mocked(api.fetchCredentials).mockResolvedValue([runCredential()]);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup");
    const user = userEvent.setup();
    await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge" }),
      "codex",
    );
    await user.selectOptions(screen.getByRole("combobox", { name: /^judge model/ }), "gpt-5.6-sol");

    expect(
      screen.getByText(/no openai credential in the vault/),
    ).toBeVisible();
    expect(screen.getByText("Choose a judge credential.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeDisabled();
    expect(submit).not.toHaveBeenCalled();
  });

  it("uses a matching judge credential that arrives after backend selection", async () => {
    let finishCredentials!: (credentials: Credential[]) => void;
    vi.mocked(api.fetchCredentials).mockReturnValue(
      new Promise((resolve) => {
        finishCredentials = resolve;
      }),
    );
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup").mockResolvedValue({
      ...EMPTY_GROUP_DETAIL,
      groupId: "63e9790c-66c5-489b-90de-09fe18ed07fa",
      datasetId: DATASET_ID,
      datasetManifestDigest: `sha256:${"a".repeat(64)}`,
      taskSetDigest: `sha256:${"b".repeat(64)}`,
      selectedTaskCount: 1,
      targetCount: 1,
      nAttempts: 1,
      plannedTrialCount: 1,
      submittedBy: "dev-contributor",
      createdAt: "2026-08-31T15:00:00Z",
      environment: "docker",
      targets: [{ harness: "aider", modelName: "openrouter/vendor/model", reasoningEffort: null, modelProvider: null, credentialSource: null, judge: null }],
      children: [],
      progress: {
        queuedCount: 1,
        runningCount: 0,
        placingCount: 0,
        acquiringCapacityCount: 0,
        bootingCount: 0,
        gradingCount: 0,
        agentPlacingCount: 0,
        agentAcquiringCapacityCount: 0,
        agentBootingCount: 0,
        agentRunningCount: 0,
        graderPlacingCount: 0,
        graderAcquiringCapacityCount: 0,
        graderBootingCount: 0,
        graderRunningCount: 0,
        terminalCount: 0,
        succeededCount: 0,
        failedCount: 0,
        cancelledCount: 0,
      },
    });
    const user = userEvent.setup();
    await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge" }),
      "codex",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: /^judge model/ }),
      "gpt-5.6-sol",
    );
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeDisabled();

    finishCredentials([
      runCredential(),
      judgeCredential(JUDGE_CREDENTIAL_ID, "late judge credential"),
    ]);

    expect(await screen.findByText(/judge credential: late judge credential/)).toBeVisible();
    // The late credential's judge catalog loads after its label renders.
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Launch run group" })).toBeEnabled(),
    );
    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0].run.judgeCredentialId).toBe(
      JUDGE_CREDENTIAL_ID,
    );
  });

  it("stops using a selected judge credential when it becomes unusable", async () => {
    const expiredCredential = {
      ...judgeCredential(JUDGE_CREDENTIAL_ID, "chosen judge"),
      health: "expired" as const,
      usable: false,
      unusableReason: "credential expired",
    };
    vi.mocked(api.fetchCredentials)
      .mockResolvedValueOnce([
        runCredential(),
        judgeCredential("f170263d-a7da-4471-9eb4-97d1972ba455", "first judge"),
        judgeCredential(JUDGE_CREDENTIAL_ID, "chosen judge"),
      ])
      .mockResolvedValue([runCredential(), expiredCredential]);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup");
    const user = userEvent.setup();
    const view = await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge" }),
      "codex",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: /^judge model/ }),
      "gpt-5.6-sol",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge credential" }),
      JUDGE_CREDENTIAL_ID,
    );
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeEnabled();

    await act(async () => {
      await view.client.invalidateQueries({
        queryKey: ["credentials", "dev-contributor"],
      });
    });

    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Launch run group" }),
      ).toBeDisabled(),
    );
    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    expect(submit).not.toHaveBeenCalled();
  });

  it("keeps a cached missing run credential authoritative after a refetch error", async () => {
    vi.mocked(api.fetchCredentials)
      .mockResolvedValueOnce([
        judgeCredential(JUDGE_CREDENTIAL_ID, "chosen judge"),
      ])
      .mockRejectedValue(new Error("credential service unavailable"));
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const user = userEvent.setup();
    const view = await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    expect(
      await screen.findByText("The selected credential is no longer available."),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeDisabled();

    await act(async () => {
      await view.client.invalidateQueries({
        queryKey: ["credentials", "dev-contributor"],
      });
    });

    await waitFor(() => expect(api.fetchCredentials).toHaveBeenCalledTimes(2));
    expect(
      screen.getByText("The selected credential is no longer available."),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeDisabled();
  });

  it("lets the contributor select the sole usable credential left after refresh", async () => {
    const remainingCredentialId = "f170263d-a7da-4471-9eb4-97d1972ba455";
    vi.mocked(api.fetchCredentials)
      .mockResolvedValueOnce([
        runCredential(),
        judgeCredential(remainingCredentialId, "remaining judge"),
        judgeCredential(JUDGE_CREDENTIAL_ID, "chosen judge"),
      ])
      .mockResolvedValue([
        runCredential(),
        judgeCredential(remainingCredentialId, "remaining judge"),
      ]);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const submit = vi
      .spyOn(runGroupsApi, "submitRunGroup")
      .mockImplementation(() => new Promise(() => undefined));
    const user = userEvent.setup();
    const view = await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge" }),
      "codex",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: /^judge model/ }),
      "gpt-5.6-sol",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge credential" }),
      JUDGE_CREDENTIAL_ID,
    );

    await act(async () => {
      await view.client.invalidateQueries({
        queryKey: ["credentials", "dev-contributor"],
      });
    });

    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Launch run group" }),
      ).toBeDisabled(),
    );
    const chooser = screen.getByRole("combobox", { name: "judge credential" });
    expect(chooser).toHaveValue("");
    await user.selectOptions(chooser, remainingCredentialId);
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeEnabled();
    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0].run.judgeCredentialId).toBe(
      remainingCredentialId,
    );
  });

  it("keeps judge credential eligibility and remedies coherent across refreshes and providers", async () => {
    const usableCredentialId = "f170263d-a7da-4471-9eb4-97d1972ba455";
    const expiredCredential = {
      ...judgeCredential(JUDGE_CREDENTIAL_ID, "expired judge credential"),
      health: "expired" as const,
      usable: false,
      unusableReason: "credential expired",
    };
    let finishCredentials!: (credentials: Credential[]) => void;
    vi.mocked(api.fetchJudgeCatalog).mockResolvedValue([
      ...JUDGE_SOURCES,
      ...OPENROUTER_JUDGE_SOURCES,
    ]);
    vi.mocked(api.fetchCredentials)
      .mockReturnValueOnce(
        new Promise((resolve) => {
          finishCredentials = resolve;
        }),
      )
      .mockResolvedValue([
        runCredential("anthropic"),
        expiredCredential,
        judgeCredential(usableCredentialId, "usable judge credential"),
      ]);
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [
        {
          ...rosterEntry(),
          credentialProvider: "anthropic",
          credentialKinds: ["api_key"],
        },
      ],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const submit = vi
      .spyOn(runGroupsApi, "submitRunGroup")
      .mockImplementation(() => new Promise(() => undefined));
    const user = userEvent.setup();
    const view = await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    await user.selectOptions(screen.getByRole("combobox", { name: "judge" }), "codex");
    await user.selectOptions(
      screen.getByRole("combobox", { name: /^judge model/ }),
      "gpt-5.6-sol",
    );

    await act(async () => {
      finishCredentials([runCredential("anthropic"), expiredCredential]);
    });

    const credential = await screen.findByRole("option", {
      name: /expired judge credential.*credential expired/,
    });
    expect(credential).toBeDisabled();
    expect(
      screen.getByRole("combobox", { name: "judge credential" }),
    ).toHaveValue("");
    expect(
      screen.queryByText(/no openai credential in the vault/),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeDisabled();
    expect(submit).not.toHaveBeenCalled();

    await act(async () => {
      await view.client.invalidateQueries({
        queryKey: ["credentials", "dev-contributor"],
      });
    });
    await waitFor(() => expect(chooser()).toHaveValue(usableCredentialId));
    expect(
      screen.getByRole("option", {
        name: /expired judge credential.*credential expired/,
      }),
    ).toBeDisabled();
    expect(
      screen.getByRole("option", { name: /usable judge credential/ }),
    ).toBeEnabled();

    await user.selectOptions(chooser(), "");
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeDisabled();
    await act(async () => {
      await view.client.invalidateQueries({
        queryKey: ["credentials", "dev-contributor"],
      });
    });
    await waitFor(() => expect(api.fetchCredentials).toHaveBeenCalledTimes(3));
    expect(chooser()).toHaveValue("");

    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge" }),
      "openrouter",
    );
    expect(screen.getByText(/no openrouter credential in the vault/)).toBeVisible();
    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge" }),
      "codex",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: /^judge model/ }),
      "gpt-5.6-sol",
    );
    expect(chooser()).toHaveValue(usableCredentialId);
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeEnabled();
    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0].run.judgeCredentialId).toBe(
      usableCredentialId,
    );

    function chooser() {
      return screen.getByRole("combobox", { name: "judge credential" });
    }
  });

  it("blocks launch when a catalog refresh removes the selected judge model", async () => {
    // Every listing, the picked credential's included, changes only on refresh.
    let refreshed = false;
    vi.mocked(api.fetchJudgeCatalog).mockImplementation(async () =>
      refreshed
        ? [
            {
              ...JUDGE_SOURCES[0]!,
              models: [
                {
                  slug: "gpt-5.7-sol",
                  efforts: ["low"],
                  defaultEffort: "low",
                },
              ],
            },
          ]
        : JUDGE_SOURCES,
    );
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup");
    const user = userEvent.setup();
    const view = await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge" }),
      "codex",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: /^judge model/ }),
      "gpt-5.6-sol",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge credential" }),
      JUDGE_CREDENTIAL_ID,
    );
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeEnabled();

    refreshed = true;
    await act(async () => {
      await view.client.invalidateQueries({
        queryKey: ["judge-catalog", "dev-contributor"],
      });
    });

    expect(
      await screen.findByText("The selected judge model is no longer available."),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    expect(submit).not.toHaveBeenCalled();
  });

  it("blocks launch when a catalog refresh removes the selected judge effort", async () => {
    // Every listing, the picked credential's included, changes only on refresh.
    let refreshed = false;
    vi.mocked(api.fetchJudgeCatalog).mockImplementation(async () =>
      refreshed
        ? [
            {
              ...JUDGE_SOURCES[0]!,
              models: [
                {
                  slug: "gpt-5.6-sol",
                  efforts: ["low"],
                  defaultEffort: "low",
                },
              ],
            },
          ]
        : JUDGE_SOURCES,
    );
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup");
    const user = userEvent.setup();
    const view = await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge" }),
      "codex",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: /^judge model/ }),
      "gpt-5.6-sol",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge effort" }),
      "ultra",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge credential" }),
      JUDGE_CREDENTIAL_ID,
    );
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeEnabled();

    refreshed = true;
    await act(async () => {
      await view.client.invalidateQueries({
        queryKey: ["judge-catalog", "dev-contributor"],
      });
    });

    expect(
      await screen.findByText("The selected judge effort is no longer available."),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    expect(submit).not.toHaveBeenCalled();
  });

  it("keeps a successful launch successful when its list refresh fails", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    vi.spyOn(runGroupsApi, "submitRunGroup").mockResolvedValue({
      ...EMPTY_GROUP_DETAIL,
      groupId: "63e9790c-66c5-489b-90de-09fe18ed07fa",
      datasetId: DATASET_ID,
      datasetManifestDigest: `sha256:${"a".repeat(64)}`,
      taskSetDigest: `sha256:${"b".repeat(64)}`,
      selectedTaskCount: 1,
      targetCount: 1,
      nAttempts: 1,
      plannedTrialCount: 1,
      submittedBy: "dev-contributor",
      createdAt: "2026-08-31T15:00:00Z",
      environment: "docker",
      targets: [{ harness: "aider", modelName: "openrouter/vendor/model", reasoningEffort: null, modelProvider: null, credentialSource: null, judge: null }],
      children: [],
      progress: {
        queuedCount: 1,
        runningCount: 0,
        placingCount: 0,
        acquiringCapacityCount: 0,
        bootingCount: 0,
        gradingCount: 0,
        agentPlacingCount: 0,
        agentAcquiringCapacityCount: 0,
        agentBootingCount: 0,
        agentRunningCount: 0,
        graderPlacingCount: 0,
        graderAcquiringCapacityCount: 0,
        graderBootingCount: 0,
        graderRunningCount: 0,
        terminalCount: 0,
        succeededCount: 0,
        failedCount: 0,
        cancelledCount: 0,
      },
    });
    const user = userEvent.setup();
    const view = await renderLauncher();
    vi.spyOn(view.client, "invalidateQueries").mockRejectedValue(
      new Error("refresh failed"),
    );

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    expect(await screen.findByRole("status", { name: "" })).toHaveTextContent(
      "Run group 63e9790c-66c5-489b-90de-09fe18ed07fa submitted. Trials start as capacity becomes available.",
    );
    expect(screen.getByRole("link", { name: "Open run group" })).toHaveAttribute(
      "href",
      `/benchmarks/${DATASET_ID}?view=runs&group=63e9790c-66c5-489b-90de-09fe18ed07fa`,
    );
    expect(screen.getByRole("link", { name: "View runs" })).toHaveAttribute(
      "href",
      `/benchmarks/${DATASET_ID}?view=runs`,
    );
    expect(view.client.invalidateQueries).toHaveBeenCalledWith({
      queryKey: ["run-groups", "dev-contributor", DATASET_ID],
    });
    expect(view.client.invalidateQueries).toHaveBeenCalledWith({
      queryKey: ["runs"],
    });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Launch run group" })).toBeEnabled();
  });

  it("submits the selected judge backend, model, effort, and credential", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup").mockResolvedValue({
      ...EMPTY_GROUP_DETAIL,
      groupId: "63e9790c-66c5-489b-90de-09fe18ed07fa",
      datasetId: DATASET_ID,
      datasetManifestDigest: `sha256:${"a".repeat(64)}`,
      taskSetDigest: `sha256:${"b".repeat(64)}`,
      selectedTaskCount: 1,
      targetCount: 1,
      nAttempts: 1,
      plannedTrialCount: 1,
      submittedBy: "dev-contributor",
      createdAt: "2026-08-31T15:00:00Z",
      environment: "docker",
      targets: [{ harness: "aider", modelName: "openrouter/vendor/model", reasoningEffort: null, modelProvider: null, credentialSource: null, judge: null }],
      children: [],
      progress: {
        queuedCount: 1,
        runningCount: 0,
        placingCount: 0,
        acquiringCapacityCount: 0,
        bootingCount: 0,
        gradingCount: 0,
        agentPlacingCount: 0,
        agentAcquiringCapacityCount: 0,
        agentBootingCount: 0,
        agentRunningCount: 0,
        graderPlacingCount: 0,
        graderAcquiringCapacityCount: 0,
        graderBootingCount: 0,
        graderRunningCount: 0,
        terminalCount: 0,
        succeededCount: 0,
        failedCount: 0,
        cancelledCount: 0,
      },
    });
    const user = userEvent.setup();
    await renderLauncher();

    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    await user.selectOptions(screen.getByRole("combobox", { name: "judge" }), "codex");
    await user.selectOptions(
      await screen.findByRole("combobox", { name: /^judge model/ }),
      "gpt-5.6-sol",
    );
    await user.selectOptions(
      await screen.findByRole("combobox", { name: "judge effort" }),
      "ultra",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge credential" }),
      JUDGE_CREDENTIAL_ID,
    );
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0].run).toMatchObject({
      judgeCredentialId: JUDGE_CREDENTIAL_ID,
      env: {
        REWARDKIT_JUDGE: "codex",
        REWARDKIT_MODEL: "gpt-5.6-sol",
        CODEX_MODEL_EFFORT: "ultra",
      },
    });

    const firstKey = submit.mock.calls[0]?.[0].idempotencyKey;
    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge effort" }),
      "low",
    );
    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(2));
    expect(submit.mock.calls[1]?.[0].idempotencyKey).not.toBe(firstKey);
    expect(submit.mock.calls[1]?.[0].run.env).toMatchObject({
      CODEX_MODEL_EFFORT: "low",
    });
  });

  it("distinguishes tasks that share a display title", async () => {
    const first = task(1);
    const second = { ...task(2), title: first.title };
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [first, second],
      total: 2,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const user = userEvent.setup();
    await renderLauncher();

    await user.click(await screen.findByRole("radio", { name: "Subset tasks" }));

    expect(screen.getByRole("checkbox", { name: /Task 1.*apex-1/ })).toBeVisible();
    expect(screen.getByRole("checkbox", { name: /Task 1.*apex-2/ })).toBeVisible();
  });

  it("surfaces an agent-roster failure and lets the contributor retry it", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1)],
      total: 1,
      limit: 500,
      offset: 0,
    });
    const roster = stubAgentRoster({ items: [rosterEntry()], total: 1, limit: 100, offset: 0 });
    roster.verdicts.mockRejectedValueOnce(new Error("agent catalog unavailable"));
    const user = userEvent.setup();
    await renderLauncher();

    expect(await screen.findByRole("alert")).toHaveTextContent("agent catalog unavailable");
    await user.click(screen.getByRole("button", { name: "Retry harnesses" }));

    await waitFor(() => expect(roster.verdicts).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole("combobox", { name: "Harness" })).toBeEnabled();
  });

  it("starts a clean launch intent when its dataset and principal change", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(
      async (query) => {
        const offset = query?.offset ?? 0;
        if (query?.datasetId === OTHER_DATASET_ID) {
          return {
            items: offset === 0 ? [task(901), task(902)] : [],
            total: 2,
            limit: 500,
            offset,
          };
        }
        return {
          items:
            offset === 0
              ? Array.from({ length: 500 }, (_unused, index) => task(index + 1))
              : Array.from({ length: 100 }, (_unused, index) => task(index + 501)),
          total: 600,
          limit: 500,
          offset,
        };
      },
    );
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const submit = vi
      .spyOn(runGroupsApi, "submitRunGroup")
      .mockRejectedValueOnce(new Error("old dataset failed"))
      .mockResolvedValue({
        ...EMPTY_GROUP_DETAIL,
        groupId: "fa571898-62f4-4a11-b5d9-46f2806ea201",
        datasetId: OTHER_DATASET_ID,
        datasetManifestDigest: `sha256:${"c".repeat(64)}`,
        taskSetDigest: `sha256:${"d".repeat(64)}`,
        selectedTaskCount: 1,
        targetCount: 1,
        nAttempts: 1,
        plannedTrialCount: 1,
        submittedBy: "other-contributor",
        createdAt: "2026-08-31T16:00:00Z",
        environment: "docker",
        targets: [{ harness: "aider", modelName: "openrouter/vendor/model", reasoningEffort: null, modelProvider: null, credentialSource: null, judge: null }],
        children: [],
        progress: {
          queuedCount: 1,
          runningCount: 0,
          placingCount: 0,
          acquiringCapacityCount: 0,
          bootingCount: 0,
          gradingCount: 0,
          agentPlacingCount: 0,
          agentAcquiringCapacityCount: 0,
          agentBootingCount: 0,
          agentRunningCount: 0,
          graderPlacingCount: 0,
          graderAcquiringCapacityCount: 0,
          graderBootingCount: 0,
          graderRunningCount: 0,
          terminalCount: 0,
          succeededCount: 0,
          failedCount: 0,
          cancelledCount: 0,
        },
      });
    const user = userEvent.setup();
    const view = await renderLauncher();

    await user.click(await screen.findByRole("radio", { name: "Subset tasks" }));
    await user.click(screen.getByRole("button", { name: "Next tasks" }));
    await user.click(await screen.findByRole("checkbox", { name: /Task 501.*apex-501/ }));
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    await user.selectOptions(screen.getByRole("combobox", { name: "Rounds" }), "4");
    await user.selectOptions(screen.getByRole("combobox", { name: "judge" }), "codex");
    await user.selectOptions(
      await screen.findByRole("combobox", { name: /^judge model/ }),
      "gpt-5.6-sol",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge credential" }),
      JUDGE_CREDENTIAL_ID,
    );
    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("old dataset failed");
    const oldKey = submit.mock.calls[0]?.[0].idempotencyKey;

    view.rerender(
      <BenchmarkRunLauncher
        source={datasetSource(OTHER_DATASET_ID)}
        devUserId="other-contributor"
      />,
    );

    expect(await screen.findByText("2 of 2 tasks selected")).toBeVisible();
    expect(screen.getByRole("radio", { name: "All tasks" })).toBeChecked();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByRole("status", { name: "" })).not.toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Rounds" })).toHaveValue("1");
    expect(screen.getByRole("combobox", { name: "judge" })).toHaveValue("");
    expect(screen.getByRole("radio", { name: "Local Docker" })).not.toBeChecked();
    expect(screen.getByRole("radio", { name: "GCP Batch" })).not.toBeChecked();
    expect(screen.queryByRole("combobox", { name: /^judge model/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Remove aider target" })).not.toBeInTheDocument();

    await user.click(screen.getByRole("radio", { name: "Subset tasks" }));
    await user.click(screen.getByRole("checkbox", { name: /Task 901.*apex-901/ }));
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    await user.click(screen.getByRole("radio", { name: "Local Docker" }));
    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(2));
    expect(submit.mock.calls[1]?.[0]).toMatchObject({
      source: datasetSource(OTHER_DATASET_ID),
      selection: { mode: "subset", taskIds: [task(901).id] },
      run: { nAttempts: 1 },
    });
    expect(submit.mock.calls[1]?.[0].idempotencyKey).not.toBe(oldKey);
  });

  it("locks every intent control while its run group submission is in flight", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [task(1), task(2)],
      total: 2,
      limit: 500,
      offset: 0,
    });
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    let finishSubmission!: (group: RunGroup) => void;
    vi.spyOn(runGroupsApi, "submitRunGroup").mockReturnValue(
      new Promise((resolve) => {
        finishSubmission = resolve;
      }),
    );
    const user = userEvent.setup();
    await renderLauncher();

    await user.click(await screen.findByRole("radio", { name: "Subset tasks" }));
    await user.click(screen.getByRole("checkbox", { name: /Task 1.*apex-1/ }));
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    await user.selectOptions(screen.getByRole("combobox", { name: "Rounds" }), "2");
    await user.selectOptions(screen.getByRole("combobox", { name: "judge" }), "codex");
    await user.selectOptions(
      await screen.findByRole("combobox", { name: /^judge model/ }),
      "gpt-5.6-sol",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge effort" }),
      "ultra",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "judge credential" }),
      JUDGE_CREDENTIAL_ID,
    );
    await user.click(screen.getByRole("button", { name: "Launch run group" }));

    expect(screen.getByRole("radio", { name: "All tasks" })).toBeDisabled();
    expect(screen.getByRole("radio", { name: "Subset tasks" })).toBeDisabled();
    expect(screen.getByRole("checkbox", { name: /Task 1.*apex-1/ })).toBeDisabled();
    expect(screen.getByRole("combobox", { name: "Harness" })).toBeDisabled();
    expect(screen.getByRole("combobox", { name: "aider model" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Remove aider target" })).toBeDisabled();
    expect(screen.getByRole("combobox", { name: "judge" })).toBeDisabled();
    expect(screen.getByRole("combobox", { name: /^judge model/ })).toBeDisabled();
    expect(screen.getByRole("combobox", { name: "judge effort" })).toBeDisabled();
    expect(screen.getByRole("combobox", { name: "judge credential" })).toBeDisabled();
    expect(screen.getByRole("combobox", { name: "Rounds" })).toBeDisabled();

    finishSubmission({
      ...EMPTY_GROUP_DETAIL,
      groupId: "63e9790c-66c5-489b-90de-09fe18ed07fa",
      datasetId: DATASET_ID,
      datasetManifestDigest: `sha256:${"a".repeat(64)}`,
      taskSetDigest: `sha256:${"b".repeat(64)}`,
      selectedTaskCount: 1,
      targetCount: 1,
      nAttempts: 2,
      plannedTrialCount: 2,
      submittedBy: "dev-contributor",
      createdAt: "2026-08-31T15:00:00Z",
      environment: "docker",
      targets: [{ harness: "aider", modelName: "openrouter/vendor/model", reasoningEffort: null, modelProvider: null, credentialSource: null, judge: null }],
      children: [],
      progress: {
        queuedCount: 1,
        runningCount: 0,
        placingCount: 0,
        acquiringCapacityCount: 0,
        bootingCount: 0,
        gradingCount: 0,
        agentPlacingCount: 0,
        agentAcquiringCapacityCount: 0,
        agentBootingCount: 0,
        agentRunningCount: 0,
        graderPlacingCount: 0,
        graderAcquiringCapacityCount: 0,
        graderBootingCount: 0,
        graderRunningCount: 0,
        terminalCount: 0,
        succeededCount: 0,
        failedCount: 0,
        cancelledCount: 0,
      },
    });
    expect(await screen.findByRole("status", { name: "" })).toHaveTextContent(
      "Run group 63e9790c-66c5-489b-90de-09fe18ed07fa submitted. Trials start as capacity becomes available.",
    );
  });

  it("browses beyond 500 tasks and selects a later task as an explicit subset", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(
      async (query) => {
        const offset = query?.offset ?? 0;
        const start = offset + 1;
        const count = offset === 0 ? 500 : 100;
        return {
          items: Array.from({ length: count }, (_unused, index) =>
            task(start + index),
          ),
          total: 600,
          limit: 500,
          offset,
        };
      },
    );
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const submit = vi.spyOn(runGroupsApi, "submitRunGroup").mockResolvedValue({
      ...EMPTY_GROUP_DETAIL,
      groupId: "63e9790c-66c5-489b-90de-09fe18ed07fa",
      datasetId: DATASET_ID,
      datasetManifestDigest: `sha256:${"a".repeat(64)}`,
      taskSetDigest: `sha256:${"b".repeat(64)}`,
      selectedTaskCount: 1,
      targetCount: 1,
      nAttempts: 1,
      plannedTrialCount: 1,
      submittedBy: "dev-contributor",
      createdAt: "2026-08-31T15:00:00Z",
      environment: "docker",
      targets: [{ harness: "aider", modelName: "openrouter/vendor/model", reasoningEffort: null, modelProvider: null, credentialSource: null, judge: null }],
      children: [],
      progress: {
        queuedCount: 1,
        runningCount: 0,
        placingCount: 0,
        acquiringCapacityCount: 0,
        bootingCount: 0,
        gradingCount: 0,
        agentPlacingCount: 0,
        agentAcquiringCapacityCount: 0,
        agentBootingCount: 0,
        agentRunningCount: 0,
        graderPlacingCount: 0,
        graderAcquiringCapacityCount: 0,
        graderBootingCount: 0,
        graderRunningCount: 0,
        terminalCount: 0,
        succeededCount: 0,
        failedCount: 0,
        cancelledCount: 0,
      },
    });
    const user = userEvent.setup();
    await renderLauncher();

    expect(await screen.findByText("600 of 600 tasks selected")).toBeVisible();
    await user.click(screen.getByRole("radio", { name: "Subset tasks" }));
    expect(screen.getByText("0 of 600 tasks selected")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Next tasks" }));
    await user.click(await screen.findByRole("checkbox", { name: /Task 501.*apex-501/ }));
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );

    expect(screen.getByText("1 of 600 tasks selected")).toBeVisible();
    expect(screen.getByText("1 planned trials")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0].selection).toEqual({
      mode: "subset",
      taskIds: [task(501).id],
    });
  });

  it("reads a personal org in the subset checklist as the person, keeping the raw org/name on hover", async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
      items: [{ ...task(1), org: "dev-contributor", name: "q3-ledger-reconcile-1-fork" }],
      total: 1,
      limit: 500,
      offset: 0,
    });
    vi.spyOn(personNamesApi, "fetchPersonNames").mockResolvedValue(
      new Map([["dev-contributor", { name: "Dev Contributor", role: "contributor" }]]),
    );
    stubAgentRoster({ items: [rosterEntry()], total: 1, limit: 100, offset: 0 });
    const user = userEvent.setup();
    await renderLauncher();

    await user.click(await screen.findByRole("radio", { name: "Subset tasks" }));

    const box = await screen.findByRole("checkbox", { name: /Task 1.*Dev Contributor\/q3-ledger-reconcile-1-fork/ });
    expect(box.closest("label")).toHaveAttribute("title", "dev-contributor/q3-ledger-reconcile-1-fork");
  });

  it("uses the server page window when browsing tasks", async () => {
    const requestedOffsets: number[] = [];
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockImplementation(
      async (query) => {
        const offset = query?.offset ?? 0;
        requestedOffsets.push(offset);
        const count = Math.min(200, 450 - offset);
        return {
          items: Array.from({ length: count }, (_unused, index) =>
            task(offset + index + 1),
          ),
          total: 450,
          limit: 200,
          offset,
        };
      },
    );
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const user = userEvent.setup();
    await renderLauncher();

    await user.click(await screen.findByRole("radio", { name: "Subset tasks" }));
    await user.click(screen.getByRole("button", { name: "Next tasks" }));
    expect(await screen.findByRole("checkbox", { name: /Task 201.*apex-201/ })).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Next tasks" }));
    expect(await screen.findByRole("checkbox", { name: /Task 401.*apex-401/ })).toBeVisible();
    expect(requestedOffsets).toEqual([0, 200, 400]);
  });

  it("submits an exact three-task, four-round group and reuses its key after failure", async () => {
    const tasks: CorpusTaskPage = {
      items: [1, 2, 3, 4, 5].map(task),
      total: 5,
      limit: 500,
      offset: 0,
    };
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue(tasks);
    stubAgentRoster({
      items: [rosterEntry()],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const submit = vi
      .spyOn(runGroupsApi, "submitRunGroup")
      .mockRejectedValueOnce(new Error("connection lost"))
      .mockResolvedValue({
        ...EMPTY_GROUP_DETAIL,
        groupId: "63e9790c-66c5-489b-90de-09fe18ed07fa",
        datasetId: DATASET_ID,
        datasetManifestDigest: `sha256:${"a".repeat(64)}`,
        taskSetDigest: `sha256:${"b".repeat(64)}`,
        selectedTaskCount: 3,
        targetCount: 1,
        nAttempts: 4,
        plannedTrialCount: 12,
        submittedBy: "dev-contributor",
        createdAt: "2026-08-31T15:00:00Z",
        environment: "docker",
        targets: [{ harness: "aider", modelName: "openrouter/vendor/model", reasoningEffort: null, modelProvider: null, credentialSource: null, judge: null }],
        children: [],
        progress: {
          queuedCount: 3,
          runningCount: 0,
          placingCount: 0,
          acquiringCapacityCount: 0,
          bootingCount: 0,
          gradingCount: 0,
          agentPlacingCount: 0,
          agentAcquiringCapacityCount: 0,
          agentBootingCount: 0,
          agentRunningCount: 0,
          graderPlacingCount: 0,
          graderAcquiringCapacityCount: 0,
          graderBootingCount: 0,
          graderRunningCount: 0,
          terminalCount: 0,
          succeededCount: 0,
          failedCount: 0,
          cancelledCount: 0,
        },
      });
    const user = userEvent.setup();
    await renderLauncher();

    expect(await screen.findByText("5 of 5 tasks selected")).toBeVisible();
    await user.click(screen.getByRole("radio", { name: "Subset tasks" }));
    expect(screen.getByText("0 of 5 tasks selected")).toBeVisible();
    await user.click(screen.getByRole("checkbox", { name: /Task 1.*apex-1/ }));
    await user.click(screen.getByRole("checkbox", { name: /Task 2.*apex-2/ }));
    await user.click(screen.getByRole("checkbox", { name: /Task 3.*apex-3/ }));
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Rounds" }),
      "4",
    );

    expect(screen.getByText("3 of 5 tasks selected")).toBeVisible();
    expect(screen.getByText("12 planned trials")).toBeVisible();
    expect(screen.getByText("4 rounds enable pass@4")).toBeVisible();

    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("connection lost");
    await user.click(screen.getByRole("button", { name: "Retry launch" }));

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(2));
    const expected = {
      source: datasetSource(DATASET_ID),
      selection: {
        mode: "subset" as const,
        taskIds: [task(1).id, task(2).id, task(3).id],
      },
      run: {
        targets: [{ harness: "aider", providerModelId: "vendor/model" }],
        credentialId: CREDENTIAL_ID,
        nAttempts: 4,
        sandbox: "docker" as const,
      },
    };
    expect(submit.mock.calls[0]?.[0]).toMatchObject(expected);
    expect(submit.mock.calls[1]?.[0]).toMatchObject(expected);
    expect(submit.mock.calls[1]?.[0].idempotencyKey).toBe(
      submit.mock.calls[0]?.[0].idempotencyKey,
    );

    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(3));
    expect(submit.mock.calls[2]?.[0]).toMatchObject(expected);
    expect(submit.mock.calls[2]?.[0].idempotencyKey).not.toBe(
      submit.mock.calls[1]?.[0].idempotencyKey,
    );

    await user.click(screen.getByRole("radio", { name: "All tasks" }));
    expect(screen.getByText("5 of 5 tasks selected")).toBeVisible();
    expect(screen.getByText("20 planned trials")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Launch run group" }));
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(4));
    expect(submit.mock.calls[3]?.[0].selection).toEqual({ mode: "all" });
    expect(submit.mock.calls[3]?.[0].idempotencyKey).not.toBe(
      submit.mock.calls[2]?.[0].idempotencyKey,
    );
  });
});

it("allows a launch that will prepare its runner automatically", async () => {
  const readiness = laneReadiness();
  vi.mocked(runGroupsApi.fetchRunGroupLaneReadiness).mockResolvedValue({
    lanes: readiness.lanes.map((lane) => lane.provider === "gcpbatch"
      ? { ...lane, ready: false, canPrepare: true, reason: "runner_image_behind_contract: old" }
      : lane),
  });
  vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: [task(1)], total: 1, limit: 500, offset: 0 });
  stubAgentRoster({ items: [rosterEntry()], total: 1, limit: 100, offset: 0 });
  const user = userEvent.setup();
  await renderLauncher(DATASET_ID, "dev-contributor", false);
  await screen.findByRole("option", { name: /aider/ });
  await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
  await user.click(screen.getByRole("radio", { name: "GCP Batch" }));
  expect(screen.getByText("prepares automatically")).toBeVisible();
  expect(screen.getByRole("button", { name: "Launch run group" })).toBeEnabled();
});

describe("BenchmarkRunLauncher kept picks", () => {
  beforeEach(() => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: [task(1)], total: 1, limit: 500, offset: 0 });
    stubAgentRoster({ items: [rosterEntry()], total: 1, limit: 100, offset: 0 });
  });

  /** Picks a harness, two rounds, the codex judge on the chosen credential and GCP Batch. */
  async function pickEverything() {
    const user = userEvent.setup();
    const view = await renderLauncher();
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    await user.selectOptions(screen.getByRole("combobox", { name: "Rounds" }), "2");
    await user.selectOptions(screen.getByRole("combobox", { name: "judge" }), "codex");
    await user.selectOptions(await screen.findByRole("combobox", { name: /^judge model/ }), "gpt-5.6-sol");
    await user.selectOptions(await screen.findByRole("combobox", { name: "judge effort" }), "ultra");
    await user.selectOptions(await screen.findByRole("combobox", { name: "judge credential" }), JUDGE_CREDENTIAL_ID);
    await user.click(screen.getByRole("radio", { name: "GCP Batch" }));
    view.unmount();
  }

  // A deploy, a failed page request or a refresh reloads the page; the form reopens as it was left.
  it("reopens on this tab's last picks after the page reloads", async () => {
    await pickEverything();
    await renderLauncher(DATASET_ID, "dev-contributor", false);

    expect(await screen.findByRole("status", { name: "aider model selection" })).toHaveTextContent("vendor/model");
    expect(screen.getByRole("combobox", { name: "Rounds" })).toHaveValue("2");
    await waitFor(() => expect(screen.getByRole("combobox", { name: "judge" })).toHaveValue("codex"));
    expect(screen.getByRole("combobox", { name: /^judge model/ })).toHaveValue("gpt-5.6-sol");
    expect(await screen.findByRole("combobox", { name: "judge effort" })).toHaveValue("ultra");
    expect(screen.getByRole("combobox", { name: "judge credential" })).toHaveValue(JUDGE_CREDENTIAL_ID);
    expect(await screen.findByRole("radio", { name: "GCP Batch" })).toBeChecked();
  });

  // Review finding (2026-11-11): a judge credential the user cleared came back as the default after a reload.
  it("keeps a judge credential the user cleared, though another is the default", async () => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([
      runCredential(),
      { ...judgeCredential("f170263d-a7da-4471-9eb4-97d1972ba455", "first judge"), isDefault: true },
      judgeCredential(JUDGE_CREDENTIAL_ID, "chosen judge"),
    ]);
    const user = userEvent.setup();
    const view = await renderLauncher();
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "judge" }), "codex");
    const credential = await screen.findByRole("combobox", { name: "judge credential" });
    await waitFor(() => expect(credential).toHaveValue("f170263d-a7da-4471-9eb4-97d1972ba455"));
    await user.selectOptions(credential, "");
    view.unmount();

    await renderLauncher(DATASET_ID, "dev-contributor", false);
    await waitFor(() => expect(screen.getByRole("combobox", { name: "judge" })).toHaveValue("codex"));
    await screen.findByRole("option", { name: /first judge/ });
    expect(screen.getByRole("combobox", { name: "judge credential" })).toHaveValue("");
  });

  it("keeps picks apart per benchmark and per user", async () => {
    await pickEverything();
    const other = await renderLauncher(OTHER_DATASET_ID, "dev-contributor", false);
    await screen.findByRole("option", { name: /aider/ });
    expect(screen.queryByRole("status", { name: "aider model selection" })).not.toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Rounds" })).toHaveValue("1");
    other.unmount();

    await renderLauncher(DATASET_ID, "dev-lab", false);
    await screen.findByRole("option", { name: /aider/ });
    expect(screen.queryByRole("status", { name: "aider model selection" })).not.toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Rounds" })).toHaveValue("1");
  });

  it("works as before when the browser refuses session storage", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new Error("storage off"); });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("storage off"); });
    const user = userEvent.setup();
    await renderLauncher();
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");
    expect(screen.getByRole("status", { name: "aider model selection" })).toHaveTextContent("vendor/model");
  });
});

describe("BenchmarkRunLauncher catalog harnesses (STA-108)", () => {
  it(
    "lists catalog-only harnesses as disabled unavailable options with their blocker",
    /** Render the launcher with mocked catalog blockers and check disabled unavailable options. */
    async () => {
    vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: [task(1)], total: 1, limit: 500, offset: 0 });
    stubAgentRoster({ items: [rosterEntry()], total: 1, limit: 100, offset: 0 });
    vi.spyOn(agentCatalogApi, "fetchAgentCatalog").mockResolvedValue({
      schemaVersion: 1,
      items: [
        {
          id: "aider",
          name: "Aider",
          family: "harbor",
          origin: "harbor_native",
          description: "Aider CLI",
          upstreamUrl: null,
          upstreamRevision: null,
          sourcePaths: [],
          license: null,
          benchmarkIds: [],
          status: "discovered",
          blockers: [],
          runtimeRequirements: [],
          docsPath: null,
          evidence: [],
          variants: [],
        },
        {
          id: "handbook-openhands",
          name: "Handbook OpenHands",
          family: "handbook",
          origin: "benchmark_native",
          description: "Handbook",
          upstreamUrl: null,
          upstreamRevision: null,
          sourcePaths: [],
          license: null,
          benchmarkIds: ["handbook"],
          status: "discovered",
          blockers: ["Handbook SDK decision pending."],
          runtimeRequirements: [],
          docsPath: null,
          evidence: [],
          variants: [],
        },
        {
          id: "ale-claw",
          name: "ALE Claw",
          family: "ale",
          origin: "benchmark_native",
          description: "ALE",
          upstreamUrl: null,
          upstreamRevision: null,
          sourcePaths: [],
          license: null,
          benchmarkIds: ["ale"],
          status: "blocked",
          blockers: ["Direct Harbor policy unimplemented.", "Needs ATIF converter."],
          runtimeRequirements: [],
          docsPath: null,
          evidence: [],
          variants: [],
        },
      ],
    });

    await renderLauncher();
    const handbook = await screen.findByRole("option", { name: "handbook-openhands — unavailable" });
    const aleClaw = screen.getByRole("option", { name: "ale-claw — unavailable" });
    expect(handbook).toBeDisabled();
    expect(handbook).toHaveAttribute("title", "Handbook SDK decision pending.");
    expect(aleClaw).toBeDisabled();
    expect(aleClaw).toHaveAttribute("title", "Direct Harbor policy unimplemented.; Needs ATIF converter.");
    expect(screen.getAllByRole("option", { name: /^aider/ })).toHaveLength(1);
    expect(screen.getByText(/handbook-openhands — .*Handbook SDK decision pending\./)).toBeInTheDocument();
  });

  it(
    "keeps the Harness selector disabled and empty when the roster read fails even if catalog succeeds",
    /** Reject the roster query while catalog resolves and verify the harness selector stays empty/disabled. */
    async () => {
      vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: [task(1)], total: 1, limit: 500, offset: 0 });
      const roster = stubAgentRoster({ items: [rosterEntry()], total: 1, limit: 100, offset: 0 });
      roster.verdicts.mockRejectedValueOnce(new Error("agent roster down"));
      vi.spyOn(agentCatalogApi, "fetchAgentCatalog").mockResolvedValue({
        schemaVersion: 1,
        items: [
          {
            id: "aider",
            name: "Aider",
            family: "harbor",
            origin: "harbor_native",
            description: "Aider CLI",
            upstreamUrl: null,
            upstreamRevision: null,
            sourcePaths: [],
            license: null,
            benchmarkIds: [],
            status: "discovered",
            blockers: [],
            runtimeRequirements: [],
            docsPath: null,
            evidence: [],
            variants: [],
          },
        ],
      });

      await renderLauncher();
      expect(await screen.findByRole("alert")).toHaveTextContent("agent roster down");
      expect(screen.getByRole("combobox", { name: "Harness" })).toBeDisabled();
      expect(screen.queryByRole("option", { name: /aider/ })).not.toBeInTheDocument();
    },
  );

  it(
    "keeps runtime harnesses selectable when the catalog request fails",
    /** Reject fetchAgentCatalog while the roster succeeds and verify aider remains selectable without error. */
    async () => {
      vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: [task(1)], total: 1, limit: 500, offset: 0 });
      stubAgentRoster({ items: [rosterEntry()], total: 1, limit: 100, offset: 0 });
      vi.spyOn(agentCatalogApi, "fetchAgentCatalog").mockRejectedValueOnce(new Error("catalog unavailable"));
      const user = userEvent.setup();

      await renderLauncher();
      await screen.findByRole("option", { name: /aider/ });
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      const select = screen.getByRole("combobox", { name: "Harness" });
      expect(select).toBeEnabled();
      await user.selectOptions(select, "aider");
      expect(screen.getByRole("status", { name: "aider model selection" })).toHaveTextContent("vendor/model");
      expect(screen.getByRole("button", { name: "Launch run group" })).toBeEnabled();
    },
  );

  it(
    "keeps catalog harnesses visible when a roster refetch fails with cached verdicts",
    /** Reject a follow-up roster refetch after initial success and verify catalog options stay listed. */
    async () => {
      vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({ items: [task(1)], total: 1, limit: 500, offset: 0 });
      const roster = stubAgentRoster({ items: [rosterEntry()], total: 1, limit: 100, offset: 0 });
      const cachedPage = await roster.verdicts();
      roster.verdicts
        .mockReset()
        .mockResolvedValueOnce(cachedPage)
        .mockRejectedValueOnce(new Error("transient refresh outage"));
      vi.spyOn(agentCatalogApi, "fetchAgentCatalog").mockResolvedValue({
        schemaVersion: 1,
        items: [
          {
            id: "handbook-openhands",
            name: "Handbook OpenHands",
            family: "handbook",
            origin: "benchmark_native",
            description: "Handbook",
            upstreamUrl: null,
            upstreamRevision: null,
            sourcePaths: [],
            license: null,
            benchmarkIds: ["handbook"],
            status: "discovered",
            blockers: ["Handbook SDK decision pending."],
            runtimeRequirements: [],
            docsPath: null,
            evidence: [],
            variants: [],
          },
        ],
      });

      const { client } = await renderLauncher();
      expect(await screen.findByRole("option", { name: "handbook-openhands — unavailable" })).toBeDisabled();
      await act(/** Invalidate the agent roster query so its follow-up refetch fails. */ async () => {
        await client.invalidateQueries({ queryKey: ["agents"] });
      });
      expect(await screen.findByRole("alert")).toHaveTextContent("transient refresh outage");
      expect(screen.getByRole("option", { name: "handbook-openhands — unavailable" })).toBeDisabled();
      expect(screen.getByRole("option", { name: /aider/ })).toBeEnabled();
    },
  );
});
