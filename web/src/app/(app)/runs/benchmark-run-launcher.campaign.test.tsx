import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { AgentRosterEntry, Credential } from "@/contracts";
import type { CampaignSetup } from "@/data/campaigns-client";
import type { JudgeSourceCatalog } from "@/data/client";
import { JUDGE_SOURCE_LEVELS } from "@/data/judge-source-levels.fixture";
import * as api from "@/data/client";
import { stubAgentRoster } from "@/data/roster.test-support";
import { datasetSource, sourceKey } from "@/data/run-groups-client";
import * as runGroupsApi from "@/data/run-groups-client";
import * as skillOverlaysApi from "@/data/skill-overlays-client";
import { launchDraftSlot, readLaunchDraft, writeLaunchDraft, type LaunchDraft } from "@/lib/launch-draft";

import { BenchmarkRunLauncher } from "./benchmark-run-launcher";

const DATASET_ID = "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11";
const CREDENTIAL_ID = "d13b3791-bba3-4ba8-a328-ad21f0696510";
const JUDGE_CREDENTIAL_ID = "8b5d42ab-2692-4787-8f92-1bc591dff778";
const SETUP: CampaignSetup = {
  harness: "aider",
  harnessVersion: null,
  provider: "openrouter",
  model: "vendor/model",
  reasoningEffort: null,
  options: {},
  nAttempts: 2,
  judge: {},
  lane: "docker",
  continueUntilBudget: null,
};
const CODEX_JUDGE: JudgeSourceCatalog = {
  id: "codex",
  ...JUDGE_SOURCE_LEVELS["codex"],
  state: "live",
  models: [{ slug: "gpt-5.6-sol", efforts: [], defaultEffort: "low" }],
  label: "codex — Codex CLI",
  credentialProvider: "openai",
  credentialKinds: ["oauth_subscription", "api_key"],
  credentialRequired: true,
};

/** A stored credential as the settings route serves it. */
function credential(id: string, provider: string, overrides: Partial<Credential> = {}): Credential {
  return {
    id,
    provider,
    kind: "api_key",
    label: `${provider} key`,
    fingerprint: `sha256:${id}`,
    hint: "sk-…live",
    credentialSource: "byo_api_key",
    health: "valid",
    usable: true,
    isDefault: true,
    createdAt: "2026-08-31T12:00:00Z",
    ...overrides,
  };
}

/** One harness on the caller's own key, listing one more model than the campaign's. */
function rosterRow(overrides: Partial<AgentRosterEntry> = {}): AgentRosterEntry {
  /** A listed model under this id. */
  const model = (id: string) => ({
    providerModelId: id,
    harborModelName: `openrouter/${id}`,
    displayName: id,
    contextLength: 32_000,
    efforts: [],
    inputModalities: ["text"],
    outputModalities: ["text"],
    supportedParameters: [],
    price: null,
    isFree: false,
    available: true,
  });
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
      choices: ["vendor/model", "vendor/other"],
      freshness: "fresh",
      models: [model("vendor/model"), model("vendor/other")],
      providerTotal: 2,
      truncated: false,
    },
    ...overrides,
  } as AgentRosterEntry;
}

/** Render the launcher in campaign mode with one open range. */
function renderCampaign(setup: CampaignSetup | null, submit = vi.fn(async () => undefined)) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(
    <QueryClientProvider client={client}>
      <BenchmarkRunLauncher
        source={datasetSource(DATASET_ID)}
        devUserId="dev-contributor"
        taskSelection={{ mode: "all" }}
        selectedTaskCount={5}
        resultKey="1-5"
        campaign={{
          setup,
          action: "Join campaign",
          intent: "join:1-5",
          notice: "Your display name is public.",
          submit,
        }}
      />
    </QueryClientProvider>,
  );
  return submit;
}

beforeEach(() => {
  vi.spyOn(runGroupsApi, "fetchRunGroupLaneReadiness").mockResolvedValue({
    lanes: [
      { provider: "docker", label: "Local Docker", description: "local", acceptsDrafts: true, ready: true, reason: null },
    ],
  });
  vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([CODEX_JUDGE]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([credential(CREDENTIAL_ID, "openrouter")]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  vi.spyOn(skillOverlaysApi, "fetchSkillOverlays").mockResolvedValue([]);
});

afterEach(() => {
  vi.restoreAllMocks();
  window.localStorage.clear();
});

describe("a join's locked launcher", () => {
  // A start keeps this tab's picks across a reload; a join opens on the setup it joins and stores nothing.
  it("opens on the campaign's setup, not this tab's kept picks, and keeps none", async () => {
    const slot = launchDraftSlot("dev-contributor", sourceKey(datasetSource(DATASET_ID)), "campaign");
    const kept: LaunchDraft = {
      targets: [], rounds: 4, maxConcurrency: null, continuation: "", useActiveSkill: false,
      skillOverlay: { overlayId: "", compare: false }, automaticRetries: 3, runLane: "docker",
      judge: { backend: "", model: "", effort: "", credentialId: "" },
    };
    writeLaunchDraft(slot, kept);
    stubAgentRoster({ items: [rosterRow()], total: 1, limit: 100, offset: 0 });
    renderCampaign(SETUP);
    await screen.findByRole("button", { name: "Join campaign" });
    expect(screen.getByRole("combobox", { name: "Automatic retries" })).toHaveValue("1");
    expect(readLaunchDraft(slot)).toEqual(kept);
  });

  it("lets a campaign start reopen on this tab's kept picks", async () => {
    writeLaunchDraft(launchDraftSlot("dev-contributor", sourceKey(datasetSource(DATASET_ID)), "campaign"), {
      targets: [], rounds: 4, maxConcurrency: null, continuation: "", useActiveSkill: false,
      skillOverlay: { overlayId: "", compare: false }, automaticRetries: 3, runLane: "docker",
      judge: { backend: "", model: "", effort: "", credentialId: "" },
    });
    stubAgentRoster({ items: [rosterRow()], total: 1, limit: 100, offset: 0 });
    renderCampaign(null);
    expect(await screen.findByRole("combobox", { name: "Automatic retries" })).toHaveValue("3");
  });

  it("keeps the harness and model out of reach and says the name is public", async () => {
    stubAgentRoster({ items: [rosterRow()], total: 1, limit: 100, offset: 0 });
    renderCampaign(SETUP);

    expect(await screen.findByText("Your display name is public.")).toBeInTheDocument();
    await screen.findByRole("button", { name: "Join campaign" });
    expect(screen.queryByRole("combobox", { name: "Harness" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Remove aider target/ })).not.toBeInTheDocument();
    const model = document.querySelector<HTMLFieldSetElement>('[data-launch-step="model"]');
    expect(model).toBeDisabled();
  });

  it("shows the locked model even when the joiner's catalog does not list it", async () => {
    const listed = rosterRow().modelCatalog;
    const others = listed.models!.filter((row) => row.providerModelId !== "vendor/model");
    stubAgentRoster({
      items: [rosterRow({ modelCatalog: { ...listed, choices: ["vendor/other"], models: others } })],
      total: 1,
      limit: 100,
      offset: 0,
    });
    renderCampaign(SETUP);

    expect(await screen.findByText("openrouter/vendor/model")).toBeInTheDocument();
  });

  it("sends what the campaign locked, not what the form held", async () => {
    stubAgentRoster({ items: [rosterRow()], total: 1, limit: 100, offset: 0 });
    const submit = renderCampaign(SETUP);
    const join = await screen.findByRole("button", { name: "Join campaign" });

    await waitFor(() => expect(join).toBeEnabled());
    await userEvent.setup().click(join);

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    const [run] = submit.mock.calls[0] as unknown as [{ nAttempts: number; sandbox: string; credentialId: string; models?: string[]; targets?: { providerModelId: string }[] }, string];
    expect(run).toMatchObject({ nAttempts: 2, sandbox: "docker", credentialId: CREDENTIAL_ID });
    expect(run.models?.[0] ?? run.targets?.[0]?.providerModelId).toContain("vendor/model");
  });

  it("carries a continuation the campaign locked, which this form never shows", async () => {
    stubAgentRoster({ items: [rosterRow()], total: 1, limit: 100, offset: 0 });
    const submit = renderCampaign({ ...SETUP, continueUntilBudget: false });
    const join = await screen.findByRole("button", { name: "Join campaign" });

    await waitFor(() => expect(join).toBeEnabled());
    await userEvent.setup().click(join);

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]).toEqual([expect.objectContaining({ continueUntilBudget: false }), expect.any(String)]);
  });

  it("leaves a joiner their own automatic retries, which the campaign does not lock", async () => {
    stubAgentRoster({ items: [rosterRow()], total: 1, limit: 100, offset: 0 });
    const submit = renderCampaign(SETUP);
    const join = await screen.findByRole("button", { name: "Join campaign" });
    const user = userEvent.setup();

    await waitFor(() => expect(join).toBeEnabled());
    await user.selectOptions(screen.getByRole("combobox", { name: "Automatic retries" }), "3");
    await user.click(join);

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]).toEqual([expect.objectContaining({ automaticRetryMaxRetries: 3 }), expect.any(String)]);
  });

  it("launches on an option stored as a string, which the setup holds for every kind", async () => {
    const declared = { choices: [], source: "cli_flag" } as const;
    stubAgentRoster({
      items: [
        rosterRow({
          launchOptions: [
            { ...declared, name: "max_turns", kind: "int" },
            { ...declared, name: "web_search", kind: "bool" },
          ],
        }),
      ],
      total: 1,
      limit: 100,
      offset: 0,
    });
    const submit = renderCampaign({ ...SETUP, options: { max_turns: "40", web_search: "True" } });
    const join = await screen.findByRole("button", { name: "Join campaign" });

    await waitFor(() => expect(join).toBeEnabled());
    await userEvent.setup().click(join);

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0 as never]).toMatchObject({ agentOptions: { max_turns: 40, web_search: true } });
  });

  it("will not launch a run with no credential of the caller's own", async () => {
    stubAgentRoster({
      items: [rosterRow({ satisfyingCredentialId: undefined, satisfyingCredentialSource: undefined })],
      total: 1,
      limit: 100,
      offset: 0,
    });
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
    renderCampaign(SETUP);

    expect(await screen.findByRole("button", { name: "Join campaign" })).toBeDisabled();
    expect(await screen.findByRole("link", { name: "Add one in Settings" })).toHaveAttribute("href", "/settings");
  });

  it("opens a join on the starter's judge and lets the joiner pick their own", async () => {
    const claude: JudgeSourceCatalog = {
      id: "claude-code",
      ...JUDGE_SOURCE_LEVELS["claude-code"],
      state: "live",
      models: [{ slug: "claude-haiku-5-5", efforts: [], defaultEffort: "low" }],
      label: "claude-code — Claude Code",
      credentialProvider: "anthropic",
      credentialKinds: ["oauth_subscription", "api_key"],
      credentialRequired: true,
    };
    vi.spyOn(api, "fetchJudgeCatalog").mockResolvedValue([CODEX_JUDGE, claude]);
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([
      credential(CREDENTIAL_ID, "openrouter"),
      credential(JUDGE_CREDENTIAL_ID, "anthropic", { isDefault: false }),
    ]);
    stubAgentRoster({ items: [rosterRow()], total: 1, limit: 100, offset: 0 });
    const submit = renderCampaign({ ...SETUP, judge: { REWARDKIT_JUDGE: "codex", REWARDKIT_MODEL: "gpt-5.6-sol" } });
    const user = userEvent.setup();

    const judge = await screen.findByRole("combobox", { name: /^judge$/ });
    await waitFor(() => expect(judge).toHaveValue("codex"));
    expect(judge).toBeEnabled();
    await user.selectOptions(judge, "claude-code");
    await user.selectOptions(screen.getByRole("combobox", { name: /judge model/ }), "claude-haiku-5-5");
    const join = screen.getByRole("button", { name: "Join campaign" });
    await waitFor(() => expect(join).toBeEnabled());
    await user.click(join);

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0 as never]).toMatchObject({
      env: { REWARDKIT_JUDGE: "claude-code", REWARDKIT_MODEL: "claude-haiku-5-5" },
      judgeCredentialId: JUDGE_CREDENTIAL_ID,
    });
  });

  it("lets a joiner with the starter's judge credential launch on that judge", async () => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([
      credential(CREDENTIAL_ID, "openrouter"),
      credential(JUDGE_CREDENTIAL_ID, "openai", { kind: "oauth_subscription", credentialSource: "byo_oauth", isDefault: false }),
    ]);
    stubAgentRoster({ items: [rosterRow()], total: 1, limit: 100, offset: 0 });
    const judgeEnv = { REWARDKIT_JUDGE: "codex", REWARDKIT_MODEL: "gpt-5.6-sol" };
    const submit = renderCampaign({ ...SETUP, judge: judgeEnv });
    const join = await screen.findByRole("button", { name: "Join campaign" });

    await waitFor(() => expect(join).toBeEnabled());
    await userEvent.setup().click(join);

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0 as never]).toMatchObject({ env: judgeEnv, judgeCredentialId: JUDGE_CREDENTIAL_ID });
  });
});

describe("a start's launcher", () => {
  it("offers no platform or self-hosted route, and one harness card", async () => {
    stubAgentRoster({
      items: [
        rosterRow({
          gatewayModels: {
            state: "gateway_proven",
            choices: ["vendor/platform"],
            freshness: "fresh",
            models: [{ ...rosterRow().modelCatalog.models![0]!, providerModelId: "vendor/platform" }],
            providerTotal: 1,
            truncated: false,
          },
        } as Partial<AgentRosterEntry>),
      ],
      total: 1,
      limit: 100,
      offset: 0,
    });
    renderCampaign(null);
    const user = userEvent.setup();
    fireEvent.click(await screen.findByRole("radio", { name: "Local Docker" }));
    await screen.findByRole("option", { name: /aider/ });
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");

    const route = document.querySelector<HTMLElement>('[data-launch-step="credential"]');
    expect(route).not.toBeNull();
    expect(within(route!).queryByRole("option", { name: /platform/i })).not.toBeInTheDocument();
  });
});
