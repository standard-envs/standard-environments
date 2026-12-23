import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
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

/** The launcher in campaign mode over *open* tasks; `beside` joins its launch row. */
function campaignLauncher(
  client: QueryClient,
  setup: CampaignSetup | null,
  submit: () => Promise<void>,
  open: number,
  beside?: ReactNode,
  range = "1-5",
) {
  return (
    <QueryClientProvider client={client}>
      <BenchmarkRunLauncher
        source={datasetSource(DATASET_ID)}
        devUserId="dev-contributor"
        taskSelection={{ mode: "all" }}
        selectedTaskCount={open}
        totalTaskCount={10}
        resultKey={range}
        campaign={{
          setup,
          action: "Join campaign",
          intent: "join:1-5",
          notice: "Your display name is public.",
          submit,
          beside,
        }}
      />
    </QueryClientProvider>
  );
}

/** A query client that neither retries nor keeps a read past its use. */
function testClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
}

/** Render the launcher in campaign mode with one open range; `beside` joins its launch row. */
function renderCampaign(setup: CampaignSetup | null, submit = vi.fn(async () => undefined), beside?: ReactNode) {
  render(campaignLauncher(testClient(), setup, submit, 5, beside));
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
      targets: [], rounds: 4, maxConcurrency: null, useActiveSkill: false,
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
      targets: [], rounds: 4, maxConcurrency: null, useActiveSkill: false,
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

  it("joins a pinned Grok campaign on the selected xAI sign-in and its Harbor model name", async () => {
    const xaiId = "ac335f31-58df-4c91-b841-69373acf9814";
    const primary = rosterRow();
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([
      credential(CREDENTIAL_ID, "openrouter"),
      credential(xaiId, "xai", { kind: "oauth_subscription", credentialSource: "byo_oauth" }),
    ]);
    vi.spyOn(api, "fetchOpenRouterModelSearch").mockResolvedValue({
      items: [], total: 0, limit: 1, offset: 0, providerTotal: 0, freshness: "fresh",
    });
    stubAgentRoster({ items: [rosterRow({
      name: "grok-build",
      listedVersion: "1.0.77",
      harnessVersions: { versions: ["1.0.77"], newestVersion: "1.0.77", syncedAt: null },
      launchOptions: [{ name: "reasoning_effort", kind: "enum", choices: ["high"], source: "agent_option", catalogField: "efforts" }],
      credentialChoices: [{
        credentialId: xaiId,
        provider: "xai",
        kind: "oauth_subscription",
        source: "byo_oauth",
        label: "xAI sign-in",
        preferred: true,
        modelCatalog: {
          ...primary.modelCatalog,
          choices: ["xai/grok-4.7"],
          userListed: true,
          providerTotal: 1,
          models: [{
            ...primary.modelCatalog.models![0],
            providerModelId: "grok-4.7",
            harborModelName: "xai/grok-4.7",
            efforts: ["high"],
          }],
        },
      }],
    })] });
    const submit = renderCampaign({
      ...SETUP, harness: "grok-build", harnessVersion: "1.0.77", provider: "xai", model: "grok-4.7", reasoningEffort: "high",
    });
    const user = userEvent.setup();
    const route = await screen.findByRole("combobox", { name: "grok-build route" });
    await user.selectOptions(route, xaiId);
    const join = screen.getByRole("button", { name: "Join campaign" });

    await waitFor(() => expect(join).toBeEnabled());
    await user.click(join);

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0 as never]).toMatchObject({
      agents: ["grok-build"],
      models: ["xai/grok-4.7"],
      credentialId: xaiId,
      harnessVersions: { "grok-build": "1.0.77" },
      agentOptions: { reasoning_effort: "high" },
    });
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

  it("fixes a join on the campaign's judge and level, on the joiner's own judge credential", async () => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([
      credential(CREDENTIAL_ID, "openrouter"),
      credential(JUDGE_CREDENTIAL_ID, "openai", { kind: "oauth_subscription", credentialSource: "byo_oauth", isDefault: false }),
    ]);
    stubAgentRoster({ items: [rosterRow()], total: 1, limit: 100, offset: 0 });
    const judgeEnv = { REWARDKIT_JUDGE: "codex", REWARDKIT_MODEL: "gpt-5.6-sol" };
    const submit = renderCampaign({ ...SETUP, judge: judgeEnv });
    const user = userEvent.setup();

    const judge = await screen.findByRole("combobox", { name: /^judge$/ });
    await waitFor(() => expect(judge).toHaveValue("codex"));
    expect(judge).toBeDisabled();
    expect(screen.getByRole("combobox", { name: /judge model/ })).toBeDisabled();
    const effort = screen.getByRole("combobox", { name: /judge effort/ });
    expect(effort).toBeDisabled();
    // No sentence under the disabled controls explains the lock: the judge credential comes next.
    expect(effort.closest("label")?.nextElementSibling).toHaveTextContent(/^judge credential/);
    expect(screen.queryByText(/The judge and its level are the campaign's/)).not.toBeInTheDocument();
    const join = screen.getByRole("button", { name: "Join campaign" });
    await waitFor(() => expect(join).toBeEnabled());
    await user.click(join);

    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[0 as never]).toMatchObject({ env: judgeEnv, judgeCredentialId: JUDGE_CREDENTIAL_ID });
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

  /** A click in the first enabled render joined with no judge, so Join must stay disabled until the starter's judge is picked. */
  it("keeps Join disabled until the starter's judge is on the form", async () => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([
      credential(CREDENTIAL_ID, "openrouter"),
      credential(JUDGE_CREDENTIAL_ID, "openai", { kind: "oauth_subscription", credentialSource: "byo_oauth", isDefault: false }),
    ]);
    stubAgentRoster({ items: [rosterRow()], total: 1, limit: 100, offset: 0 });
    renderCampaign({ ...SETUP, judge: { REWARDKIT_JUDGE: "codex", REWARDKIT_MODEL: "gpt-5.6-sol" } });
    const join = await screen.findByRole("button", { name: "Join campaign" });
    let judgeWhenEnabled: string | undefined;

    // Review finding shown invalid: the judge is read in the first render where Join is enabled, so an
    // enabled render before the seeding effect fails below with an empty judge (red without the gate).
    await waitFor(() => {
      expect(join).toBeEnabled();
      const judge = within(screen.getByRole("group", { name: "Judge configuration" })).getAllByRole("combobox")[0];
      judgeWhenEnabled = (judge as HTMLSelectElement).value;
    });

    expect(judgeWhenEnabled).toBe("codex");
  });
});

describe("a join's count while its own launch claims the tasks it counted", () => {
  /** The join's launch claims its tiles, so the board's open count falls to 0 mid-launch. */
  it("keeps the count the launch started with and shows no refusal until it settles", async () => {
    stubAgentRoster({ items: [rosterRow()], total: 1, limit: 100, offset: 0 });
    let settle = () => {};
    const submit = vi.fn(() => new Promise<void>((resolve) => { settle = resolve; }));
    const client = testClient();
    const view = render(campaignLauncher(client, SETUP, submit, 5));
    const join = await screen.findByRole("button", { name: "Join campaign" });
    await waitFor(() => expect(join).toBeEnabled());

    await userEvent.setup().click(join);
    expect(await screen.findByRole("button", { name: "Launching…" })).toBeDisabled();
    view.rerender(campaignLauncher(client, SETUP, submit, 0));

    expect(screen.getByText("5 of 10 tasks selected")).toBeInTheDocument();
    expect(screen.queryByText("Select at least one task.")).not.toBeInTheDocument();

    settle();
    expect(await screen.findByRole("button", { name: "Join campaign" })).toBeInTheDocument();
  });

  // A page that does not hold its picks mid-launch must not keep a stale count.
  it("lets go of the held count when the selection it was launched for changes", async () => {
    stubAgentRoster({ items: [rosterRow()], total: 1, limit: 100, offset: 0 });
    const submit = vi.fn(() => new Promise<void>(() => undefined));
    const client = testClient();
    const view = render(campaignLauncher(client, SETUP, submit, 5));
    const join = await screen.findByRole("button", { name: "Join campaign" });
    await waitFor(() => expect(join).toBeEnabled());

    await userEvent.setup().click(join);
    await screen.findByRole("button", { name: "Launching…" });
    view.rerender(campaignLauncher(client, SETUP, submit, 3, undefined, "1-3"));

    expect(screen.getByText("3 of 10 tasks selected")).toBeInTheDocument();
  });

  it("follows the live count again once a launch that claimed its tiles fails, so Retry launch shows the real one", async () => {
    stubAgentRoster({ items: [rosterRow()], total: 1, limit: 100, offset: 0 });
    let fail: (cause: Error) => void = () => undefined;
    const submit = vi.fn(() => new Promise<void>((_resolve, reject) => { fail = reject; }));
    const client = testClient();
    const view = render(campaignLauncher(client, SETUP, submit, 5));
    const join = await screen.findByRole("button", { name: "Join campaign" });
    await waitFor(() => expect(join).toBeEnabled());

    await userEvent.setup().click(join);
    await screen.findByRole("button", { name: "Launching…" });
    view.rerender(campaignLauncher(client, SETUP, submit, 0));
    fail(new Error("credential refused"));

    expect(await screen.findByRole("alert")).toHaveTextContent("credential refused");
    // The server gave the claims back, so the board's tiles are open again.
    view.rerender(campaignLauncher(client, SETUP, submit, 5));
    expect(screen.getByText("5 of 10 tasks selected")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry launch" })).toBeEnabled();
    expect(screen.queryByText("Select at least one task.")).not.toBeInTheDocument();
    // Review finding shown invalid: this rerender keeps the range key and moves the live count off
    // the held 5, so a held count that is never released fails here.
    view.rerender(campaignLauncher(client, SETUP, submit, 3));
    expect(screen.getByText("3 of 10 tasks selected")).toBeInTheDocument();
  });

  it("refuses a launch over no open task with that message", async () => {
    stubAgentRoster({ items: [rosterRow()], total: 1, limit: 100, offset: 0 });
    const submit = vi.fn(async () => undefined);
    render(campaignLauncher(testClient(), SETUP, submit, 0));

    expect(await screen.findByText("Select at least one task.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Join campaign" })).toBeDisabled();
    expect(submit).not.toHaveBeenCalled();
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

  it("draws the start's own control in the launch button's row", /** Issue 1797: Run immediately sat far above Start campaign. */ async () => {
    stubAgentRoster({ items: [rosterRow()], total: 1, limit: 100, offset: 0 });
    renderCampaign(null, undefined, <button type="button">Run immediately</button>);

    const launch = await screen.findByRole("button", { name: "Join campaign" });

    expect(screen.getByRole("button", { name: "Run immediately" }).parentElement).toBe(launch.parentElement);
  });
});

describe("grok-build with a default xAI sign-in beside saved keys (STA-1482)", () => {
  const SIGN_IN_ID = "ac335f31-58df-4c91-b841-69373acf9814";
  const OTHER_KEY_ID = "0f8d5f86-9d8a-4f53-9d0e-1d6f7b0b5a11";

  /** One saved key's choice with its list; `preferred` marks the default or only key. */
  function keyChoice(credentialId: string, preferred: boolean) {
    return {
      credentialId,
      provider: "openrouter",
      kind: "api_key" as const,
      source: "byo_api_key" as const,
      label: credentialId,
      preferred,
      modelCatalog: rosterRow().modelCatalog,
    };
  }

  /** The row as the server sends it: the sign-in picked, the saved keys as choices. */
  function grokRow(keys: ReturnType<typeof keyChoice>[]): AgentRosterEntry {
    const served = rosterRow().modelCatalog;
    const listed = {
      ...served,
      choices: ["xai/grok-4.7"],
      userListed: true,
      providerTotal: 1,
      models: [{ ...served.models![0]!, providerModelId: "grok-4.7", harborModelName: "xai/grok-4.7" }],
    };
    return rosterRow({
      name: "grok-build",
      credentialProvider: "xai",
      credentialKinds: ["oauth_subscription"],
      satisfyingCredentialId: SIGN_IN_ID,
      satisfyingCredentialSource: "byo_oauth",
      modelCatalog: listed,
      credentialChoices: [
        {
          credentialId: SIGN_IN_ID,
          provider: "xai",
          kind: "oauth_subscription",
          source: "byo_oauth",
          label: "xAI sign-in",
          preferred: true,
          modelCatalog: listed,
        },
        ...keys,
      ],
    });
  }

  beforeEach(() => {
    vi.spyOn(api, "fetchCredentials").mockResolvedValue([
      credential(CREDENTIAL_ID, "openrouter"),
      credential(OTHER_KEY_ID, "openrouter", { isDefault: false }),
      credential(SIGN_IN_ID, "xai", { kind: "oauth_subscription", credentialSource: "byo_oauth" }),
    ]);
    vi.spyOn(api, "fetchOpenRouterModelSearch").mockResolvedValue({
      items: [], total: 0, limit: 1, offset: 0, providerTotal: 0, freshness: "fresh",
    });
  });

  /** Render the launcher over this row; return its route select, Join button and submit. */
  async function card(row: AgentRosterEntry, setup: CampaignSetup | null) {
    stubAgentRoster({ items: [row], total: 1, limit: 100, offset: 0 });
    const submit = renderCampaign(setup);
    const route = await screen.findByRole("combobox", { name: "grok-build route" });
    const join = screen.getByRole("button", { name: "Join campaign" });
    return { submit, route, join };
  }

  /** Keep these targets as this tab's last campaign start, lane chosen. */
  function keep(targets: LaunchDraft["targets"]) {
    writeLaunchDraft(launchDraftSlot("dev-contributor", sourceKey(datasetSource(DATASET_ID)), "campaign"), {
      targets, rounds: 1, maxConcurrency: null, useActiveSkill: false,
      skillOverlay: { overlayId: "", compare: false }, automaticRetries: 1,
      runLane: "docker", judge: { backend: "", model: "", effort: "", credentialId: "" },
    });
  }

  /** Click Join and return the targets and credential the launch carried. */
  async function sent(join: HTMLElement, submit: ReturnType<typeof renderCampaign>) {
    await waitFor(() => expect(join).toBeEnabled());
    await userEvent.setup().click(join);
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    return (submit.mock.calls[0] as unknown[])[0];
  }

  it("joins a campaign locked on an OpenRouter model with the saved key", async () => {
    const { submit, route, join } = await card(grokRow([keyChoice(CREDENTIAL_ID, true)]), {
      ...SETUP,
      harness: "grok-build",
    });

    await waitFor(() => expect(route).toHaveValue(CREDENTIAL_ID));
    expect(await sent(join, submit)).toMatchObject({
      targets: [{ harness: "grok-build", providerModelId: "vendor/model" }],
      credentialId: CREDENTIAL_ID,
    });
  });

  it("reopens a kept OpenRouter model on the default key, not the sign-in", async () => {
    keep([{ harness: "grok-build", providerModelId: "vendor/other" }]);
    const keys = [keyChoice(CREDENTIAL_ID, true), keyChoice(OTHER_KEY_ID, false)];
    const { submit, route, join } = await card(grokRow(keys), null);

    await waitFor(() => expect(route).toHaveValue(CREDENTIAL_ID));
    expect(await sent(join, submit)).toMatchObject({
      targets: [{ harness: "grok-build", providerModelId: "vendor/other" }],
      credentialId: CREDENTIAL_ID,
    });
  });

  it("keeps a card with no model through a new roster, and launches it once a key is picked", async () => {
    const row = grokRow([keyChoice(CREDENTIAL_ID, true)]);
    /** The row once the sign-in's own list has failed for `reason`; grok-build also holds a gateway proof. */
    const failedRow = (reason: "listing_timed_out" | "provider_unavailable") => {
      const failed = {
        ...row.modelCatalog, choices: [], models: [], providerTotal: 0, freshness: "unavailable" as const, reason,
      };
      return {
        items: [{
          ...row, modelCatalog: failed,
          credentialChoices: [{ ...row.credentialChoices![0]!, modelCatalog: failed }, row.credentialChoices![1]!],
          routing: { ...row.routing, gatewaySmokeProven: true, gatewaySmokeModel: "openrouter/vendor/proof" },
        }],
        total: 1, limit: 100, offset: 0,
      };
    };
    keep([]);
    const roster = stubAgentRoster(failedRow("listing_timed_out"));
    const client = testClient();
    const submit = vi.fn(async () => undefined);
    render(campaignLauncher(client, null, submit, 5));
    const user = userEvent.setup();
    await user.selectOptions(await screen.findByRole("combobox", { name: "Harness" }), "grok-build");
    const route = await screen.findByRole("combobox", { name: "grok-build route" });
    const join = screen.getByRole("button", { name: "Join campaign" });
    expect(route).toHaveValue(SIGN_IN_ID);
    expect(join).toBeDisabled();
    expect(screen.queryByText(/platform gateway has no route/)).not.toBeInTheDocument();

    roster.serve(failedRow("provider_unavailable"));
    await client.invalidateQueries();
    expect((await screen.findAllByText(/The provider is unavailable/)).length).toBeGreaterThan(0);
    expect(screen.getByRole("combobox", { name: "grok-build route" })).toHaveValue(SIGN_IN_ID);
    expect(screen.queryByText(/platform gateway has no route/)).not.toBeInTheDocument();

    await user.selectOptions(screen.getByRole("combobox", { name: "grok-build route" }), CREDENTIAL_ID);
    expect(await sent(join, submit)).toMatchObject({
      targets: [{ harness: "grok-build", providerModelId: "vendor/model" }],
      credentialId: CREDENTIAL_ID,
    });
  });

  it("asks which key when two have no default", async () => {
    const keys = [keyChoice(CREDENTIAL_ID, false), keyChoice(OTHER_KEY_ID, false)];
    const { submit, route, join } = await card(grokRow(keys), { ...SETUP, harness: "grok-build" });

    await waitFor(() => expect(route).toHaveDisplayValue("choose a credential…"));
    expect(join).toBeDisabled();
    await userEvent.setup().selectOptions(route, OTHER_KEY_ID);
    expect(await sent(join, submit)).toMatchObject({ credentialId: OTHER_KEY_ID });
  });

  it("starts a new card on the sign-in", async () => {
    keep([]);
    stubAgentRoster({ items: [grokRow([keyChoice(CREDENTIAL_ID, true)])], total: 1, limit: 100, offset: 0 });
    const submit = renderCampaign(null);
    await userEvent.setup().selectOptions(await screen.findByRole("combobox", { name: "Harness" }), "grok-build");
    const route = await screen.findByRole("combobox", { name: "grok-build route" });
    const join = screen.getByRole("button", { name: "Join campaign" });

    await waitFor(() => expect(route).toHaveValue(SIGN_IN_ID));
    expect(await sent(join, submit)).toMatchObject({
      agents: ["grok-build"],
      models: ["xai/grok-4.7"],
      credentialId: SIGN_IN_ID,
    });
  });
});
