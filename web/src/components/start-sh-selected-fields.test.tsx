import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { AgentRosterEntry, Credential, RunTargetSelection } from "@/contracts";
import { startRun } from "@/data/client";
import type { StartEnvOptions } from "@/data/start-env-client";
import { wireLineup, type Choices, type SeatPick } from "@/data/team-plans-client";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";
import { startShChoices, startShSelectedFields } from "@/lib/start-sh-picks";

import { AgentSelector } from "@/components/agent-selector";
import { model, openRouterAgent, selectorRoster } from "@/components/agent-selector.test-support";
import { targetForByokRoute, targetForCredential } from "@/components/credential-switch";
import { StartShSetup } from "@/components/start-sh-setup";
import { TeamSetup } from "@/components/team-planner";
import { TeamSeatPicker } from "@/components/team-seat-picker";

const TASK = "00000000-0000-4000-8000-0000000000a1";
const ANTH_A = "00000000-0000-4000-8000-0000000000c1";
const ANTH_B = "00000000-0000-4000-8000-0000000000c2";
const KEY_A = "00000000-0000-4000-8000-0000000000d1";
const KEY_B = "00000000-0000-4000-8000-0000000000d2";
const AGY_PROXY = "00000000-0000-4000-8000-0000000000e1";
const CLAUDE_SONNET = "claude-sonnet-5";
const CLAUDE_OPUS = "claude-opus-5-6";
const FLASH_ID = "deepseek/deepseek-flash";
const REASONER_ID = "deepseek/deepseek-reasoner";
const ROUTE_A = "DeepSeek · key A";
const ROUTE_B = "DeepSeek · key B";

const VAULT: Credential[] = [
  { id: ANTH_A, label: "anthropic key A", provider: "anthropic", kind: "api_key", usable: true } as Credential,
  { id: ANTH_B, label: "anthropic key B", provider: "anthropic", kind: "api_key", usable: true } as Credential,
  { id: KEY_A, label: "key A", provider: "deepseek", kind: "api_key", usable: true } as Credential,
  { id: KEY_B, label: "key B", provider: "deepseek", kind: "api_key", usable: true } as Credential,
  { id: AGY_PROXY, label: "agy proxy", provider: "antigravity", kind: "api_proxy", usable: true } as Credential,
];

const OFFER: StartEnvOptions = {
  names: [{ name: "LANE", optional: false }],
  logins: [],
  gateway_seats: ["agent1", "agent2"],
  agent_logins: [
    { credential_id: ANTH_A, clis: ["claude", "claude-code"] },
    { credential_id: ANTH_B, clis: ["claude", "claude-code"] },
    { credential_id: KEY_A, clis: ["claude", "claude-code", "pi"], gateway_clis: ["claude", "claude-code", "pi"] },
    { credential_id: KEY_B, clis: ["claude", "claude-code", "pi"], gateway_clis: ["claude", "claude-code", "pi"] },
    { credential_id: AGY_PROXY, clis: ["antigravity-cli"] },
  ],
  judge_logins: [],
};

/** Build a synthetic catalog model row with effort tiers. */
const mkModel = (id: string, provider = "deepseek", efforts = ["low", "medium", "high"], harbor = id) => ({
  ...model(id), providerModelId: id, harborModelName: harbor, provider, price: null, efforts,
});
const BYOK_MODELS = [mkModel(FLASH_ID), mkModel(REASONER_ID)];
const NATIVE_MODELS = [mkModel(CLAUDE_SONNET, "anthropic"), mkModel(CLAUDE_OPUS, "anthropic")];
const AGY_BASE = mkModel("gemini-3.8-flash", "antigravity", ["low", "medium", "high"], "antigravity/gemini-3.8-flash");
const AGY_LOW = mkModel("gemini-3.8-flash-low", "antigravity", ["low"], "antigravity/gemini-3.8-flash-low");

/** Build a BYOK DeepSeek roster entry for the given harness. */
function makeByok(name = "claude-code", twoKeys = true): AgentRosterEntry {
  const routes = (twoKeys ? [[KEY_A, "key A", BYOK_MODELS], [KEY_B, "key B", BYOK_MODELS]] : [[KEY_A, "key A", BYOK_MODELS]]) as [string, string, typeof BYOK_MODELS][];
  return {
    ...openRouterAgent(name, []),
    credentialProvider: undefined, credentialKinds: ["api_key"], credentialChoices: undefined,
    satisfyingCredentialId: undefined, satisfyingCredentialSource: undefined,
    gatewayModels: undefined, selfHostedModels: undefined,
    modelCatalog: { state: "unknown", choices: [] },
    launchOptions: [{ name: "reasoning_effort", kind: "enum", choices: ["low", "medium", "high"], source: "cli_flag", gatewayProviders: ["deepseek"] }],
    modelRoutes: routes.map(([credentialId, credentialLabel, models]) => ({
      provider: "deepseek", credentialId, credentialLabel, gateway: "litellm",
      catalog: { state: "credential_derived", freshness: "fresh", choices: models.map((m) => m.providerModelId), models },
    })),
  };
}

/** Build a native Anthropic roster entry for Claude Code. */
function makeNative(opts: { twoCreds?: boolean; satisfying?: boolean; fresh?: boolean; models?: typeof NATIVE_MODELS } = {}): AgentRosterEntry {
  const models = opts.models ?? NATIVE_MODELS;
  const catalog = {
    state: "credential_derived" as const, freshness: opts.fresh === false ? "stale" as const : "fresh" as const,
    userListed: true, choices: models.map((m) => m.providerModelId), models,
  };
  return {
    ...makeByok("claude-code", false),
    credentialProvider: "anthropic", modelRoutes: [], modelCatalog: catalog,
    satisfyingCredentialId: opts.satisfying ? ANTH_A : undefined,
    satisfyingCredentialSource: opts.satisfying ? "byo_api_key" : undefined,
    credentialChoices: opts.twoCreds ? [
      { credentialId: ANTH_A, label: "anthropic key A", kind: "api_key", source: "byo_api_key", preferred: true, modelCatalog: catalog },
      { credentialId: ANTH_B, label: "anthropic key B", kind: "api_key", source: "byo_api_key", preferred: false, modelCatalog: catalog },
    ] : undefined,
    launchOptions: [{ name: "reasoning_effort", kind: "enum", choices: ["low", "medium", "high"], source: "cli_flag" }],
  };
}

/** Build a native AGY roster entry with fixed-effort model tiers. */
function makeAgy(models = [AGY_BASE, AGY_LOW]): AgentRosterEntry {
  return {
    ...openRouterAgent("antigravity-cli", []),
    credentialProvider: "antigravity", credentialKinds: ["api_proxy"],
    satisfyingCredentialId: AGY_PROXY, satisfyingCredentialSource: "byo_api_key",
    modelRoutes: [],
    modelCatalog: { state: "credential_derived", freshness: "fresh", userListed: true, choices: models.map((m) => m.providerModelId), models },
    launchOptions: [{ name: "reasoning_effort", kind: "enum", source: "cli_flag", catalogField: "efforts", choices: ["low", "medium", "high"], required: true }],
  };
}

/** Build a two-member package plan with the given default model. */
const makePlan = (defaultModel: string) => ({
  members: ["agent1", "agent2"].map((name, i) => ({
    name, role: `worker-${i + 1}`, cli: "claude", harnesses: ["claude-code"],
    model: defaultModel, start: "now", reasoning: "xhigh" as string | null,
    own_command: true, model_in_command: true, reasoning_in_command: false,
  })),
  lineups: "1", trials: "1", experiment: "", compute: null, pricing: null,
});
const BYOK_PLAN = makePlan("deepseek-flash");
const NATIVE_PLAN = makePlan(CLAUDE_SONNET);

let activePlan = BYOK_PLAN;
let roster = selectorRoster([makeByok()]);
let lastPanelSeats: Choices["seats"] | undefined;
let lastPanelRefusal: string | null = null;
const start = vi.fn();
const capturedPosts: Record<string, unknown>[] = [];
const planPosts: Record<string, unknown>[] = [];

vi.mock("@/data/hooks", async (original) => ({
  ...(await original<object>()),
  useJudgeCatalog: () => ({ data: [] }),
  useVault: () => ({ resources: { credentials: VAULT, endpoints: [] } }),
  usePickerRoster: () => ({
    ...roster, verdicts: roster.agents, loadAgentModels: roster.onLoadAgentModels,
    heldAgentModels: () => undefined, rowErrors: new Map(), unreadable: [], isPending: false, isError: false,
  }),
}));
vi.mock("@/data/agent-catalog-hooks", () => ({ useAgentCatalog: () => ({}) }));

beforeEach(() => {
  installFakeEventSource();
  activePlan = BYOK_PLAN;
  roster = selectorRoster([makeByok()]);
  lastPanelSeats = undefined;
  lastPanelRefusal = null;
  capturedPosts.length = 0;
  planPosts.length = 0;
  start.mockReset().mockResolvedValue(undefined);
  vi.stubGlobal("fetch", vi.fn(async (url: string | URL | Request, init?: RequestInit) => {
    const u = String(url);
    if (u.endsWith("/start-env")) return Response.json(OFFER);
    if (u.endsWith("/tasks/team-plans")) {
      planPosts.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
      return Response.json({ tasks: { [TASK]: activePlan }, trials: "1" });
    }
    if (u.endsWith(`/tasks/${TASK}`)) return Response.json({ task_id: TASK });
    if (u.endsWith("/jobs") && init?.method === "POST") {
      capturedPosts.push(JSON.parse(String(init.body)) as Record<string, unknown>);
      return Response.json({ job_id: "00000000-0000-4000-8000-0000000000f1", status: "pending", submitted_at: "2026-12-27T00:00:00Z", kind: "harbor" });
    }
    return Response.json({});
  }));
});

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

/** Render `StartShSetup` wrapping `TeamSetup` and record the latest panel state. */
function Page() {
  const [on, setOn] = useState(false);
  return (
    <StartShSetup taskId={TASK} contributorId="me" devUserId="me" on={on} onToggle={setOn} start={start} disabled={false} refusal={null}>
      {(startSh) => (
        <TeamSetup devUserId="me" startSh={startSh && {
          ...startSh,
          form: (panel) => { lastPanelSeats = panel?.seats; lastPanelRefusal = panel?.refusal ?? null; return startSh.form(panel); },
        }} tasks={[{ id: TASK, title: "Team", version: 1, tags: ["team-harness"] }]}>
          Ordinary
        </TeamSetup>
      )}
    </StartShSetup>
  );
}

/** Mount `Page` and optionally enable package `start.sh` mode. */
async function openStartSh(toggleOn = true) {
  render(<Page />, { wrapper: liveWrapper().Wrapper });
  await screen.findByRole("region", { name: "Team lineup" });
  if (toggleOn) await userEvent.click(await screen.findByRole("checkbox", { name: "Run the package's start.sh" }));
}

/** Select a model through the rendered native `<select>` or combobox control. */
async function pickModel(harness: string, modelId: string) {
  const el = await screen.findByRole("combobox", { name: `${harness} model` });
  if (el.tagName === "SELECT") await userEvent.selectOptions(el, modelId);
  else {
    await userEvent.click(el);
    await userEvent.click(await screen.findByRole("option", { name: new RegExp(modelId) }));
  }
}

/** Assert Run is enabled, click it, and serialize the actual `start` callback request. */
async function captureEnabledSubmit() {
  const btn = screen.getByRole("button", { name: "▸ Run start.sh" });
  await act(async () => { await Promise.resolve(); });
  expect(btn).toBeEnabled();
  const callsBefore = start.mock.calls.length;
  await userEvent.click(btn);
  expect(start).toHaveBeenCalledTimes(callsBefore + 1);
  const startArg = start.mock.lastCall![0] as {
    selection: string; sandbox: "gcpbatch"; startEnv: Record<string, never>;
    startArgs?: readonly string[]; teamSeats?: Choices["seats"];
  };
  await startRun({
    taskId: TASK,
    agent: startArg.selection,
    sandbox: startArg.sandbox,
    startEnv: startArg.startEnv,
    ...(startArg.startArgs !== undefined ? { startArgs: startArg.startArgs } : {}),
    ...(startArg.teamSeats ? { teamSeats: startArg.teamSeats } : {}),
  });
  const post = capturedPosts.at(-1)!;
  return {
    enabled: true as const,
    startArg,
    teamSeats: startArg.teamSeats,
    wire: startArg.teamSeats ? wireLineup(startArg.teamSeats) : undefined,
    rawPost: post,
    postStartSh: post.start_sh as Record<string, unknown> | undefined,
    postTeamLineup: post.team_lineup as Record<string, unknown> | undefined,
  };
}

/** Assert Run is disabled and clicking it does not invoke the `start` callback. */
async function captureDisabledState() {
  const btn = screen.getByRole("button", { name: "▸ Run start.sh" });
  await act(async () => { await Promise.resolve(); });
  const callsBefore = start.mock.calls.length;
  expect(btn).toBeDisabled();
  await userEvent.click(btn);
  expect(start).toHaveBeenCalledTimes(callsBefore);
  return {
    enabled: false as const,
    refusal: lastPanelRefusal,
    panelSeats: lastPanelSeats,
  };
}

it("M3a/M3b BYOK & model-switch drop stale reasoning while keeping wireLineup identical", async () => {
  await openStartSh();
  await userEvent.click(screen.getByLabelText("Configure agent1"));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "claude-code");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code route" }), ROUTE_A);
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "high");
  const m3a = await captureEnabledSubmit();

  cleanup();
  await openStartSh();
  await userEvent.click(screen.getByLabelText("Configure agent1"));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "claude-code");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code route" }), ROUTE_A);
  await pickModel("claude-code", REASONER_ID);
  await pickModel("claude-code", FLASH_ID);
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "high");
  const m3b = await captureEnabledSubmit();

  expect(m3a.wire).toEqual(m3b.wire);
  expect(m3a.postTeamLineup).toEqual(m3b.postTeamLineup);
  expect(m3a.postStartSh).toEqual({ env: {}, selected_fields: { agent1: ["reasoning"] } });
  expect(m3b.postStartSh).toEqual({ env: {}, selected_fields: { agent1: ["model", "reasoning"] } });
  expect(JSON.stringify(m3b.postTeamLineup)).not.toContain("selected");

  // Switching gateway model drops effort, so Run stays disabled until an effort is re-picked.
  await pickModel("claude-code", REASONER_ID);
  const switched = await captureDisabledState();
  expect(switched.refusal).toMatch(/reasoning_effort/i);
  expect((switched.panelSeats?.agent1 as RunTargetSelection).options).toBeUndefined();
  expect((switched.panelSeats?.agent1 as RunTargetSelection).selectedFields).toEqual(["model"]);
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "high");
  expect((await captureEnabledSubmit()).postStartSh).toEqual({ env: {}, selected_fields: { agent1: ["model", "reasoning"] } });
});

it("M4a/M4b native Anthropic & clearing effort preserves deliberate model", async () => {
  activePlan = NATIVE_PLAN;
  roster = selectorRoster([makeNative()]);
  await openStartSh();
  await userEvent.click(screen.getByLabelText("Configure agent1"));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "claude-code");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "high");
  const m4a = await captureEnabledSubmit();

  cleanup();
  await openStartSh();
  await userEvent.click(screen.getByLabelText("Configure agent1"));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "claude-code");
  await pickModel("claude-code", CLAUDE_OPUS);
  await pickModel("claude-code", CLAUDE_SONNET);
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "high");
  const m4b = await captureEnabledSubmit();

  expect(m4a.wire).toEqual(m4b.wire);
  expect(m4a.postStartSh).toEqual({ env: {}, selected_fields: { agent1: ["reasoning"] } });
  expect(m4b.postStartSh).toEqual({ env: {}, selected_fields: { agent1: ["model", "reasoning"] } });

  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "");
  expect((await captureEnabledSubmit()).postStartSh).toEqual({ env: {}, selected_fields: { agent1: ["model"] } });
});

it("A1/A2 preserve deliberate picks made before toggling start.sh ON without extra plan requests or selectedFields in query", async () => {
  activePlan = NATIVE_PLAN;
  roster = selectorRoster([makeNative({ twoCreds: true, satisfying: true })]);
  await openStartSh(false);
  const initialPlanCalls = planPosts.length;
  await userEvent.click(screen.getByLabelText("Configure agent1"));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "claude-code");
  await pickModel("claude-code", CLAUDE_OPUS);
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "high");
  expect(planPosts.length).toBe(initialPlanCalls);
  expect(JSON.stringify(planPosts)).not.toContain("selected");
  await userEvent.click(await screen.findByRole("checkbox", { name: "Run the package's start.sh" }));
  expect((await captureEnabledSubmit()).postStartSh).toEqual({ env: {}, selected_fields: { agent1: ["model", "reasoning"] } });

  cleanup();
  activePlan = BYOK_PLAN;
  roster = selectorRoster([makeByok()]);
  await openStartSh(false);
  await userEvent.click(screen.getByLabelText("Configure agent1"));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "claude-code");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code route" }), ROUTE_A);
  await pickModel("claude-code", REASONER_ID);
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "high");
  await userEvent.click(await screen.findByRole("checkbox", { name: "Run the package's start.sh" }));
  expect((await captureEnabledSubmit()).postStartSh).toEqual({ env: {}, selected_fields: { agent1: ["model", "reasoning"] } });
});

it("B1/B2/B3 retain markers only when exact model/effort is kept, and drop them on fallback or real reset", async () => {
  activePlan = NATIVE_PLAN;
  roster = selectorRoster([makeNative({ twoCreds: true, satisfying: true })]);
  await openStartSh();
  await userEvent.click(screen.getByLabelText("Configure agent1"));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "claude-code");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code route" }), ANTH_A);
  await pickModel("claude-code", CLAUDE_OPUS);
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "high");
  // B1: native ANTH_A -> ANTH_B retains exact Claude model and effort.
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code route" }), ANTH_B);
  await waitFor(() => expect(screen.getByRole("combobox", { name: "claude-code route" })).toHaveValue(ANTH_B));
  expect((await captureEnabledSubmit()).postStartSh).toEqual({ env: {}, selected_fields: { agent1: ["model", "reasoning"] } });
  // B2: native ANTH_B -> Task default retains exact Claude model and effort.
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code route" }), "unpicked");
  await waitFor(() => expect(screen.getByRole("combobox", { name: "claude-code route" })).toHaveValue("unpicked"));
  expect((await captureEnabledSubmit()).postStartSh).toEqual({ env: {}, selected_fields: { agent1: ["model", "reasoning"] } });

  // B3: BYOK KEY_A -> KEY_B retains exact model, genuinely resets effort (Run disabled until effort picked).
  cleanup();
  activePlan = BYOK_PLAN;
  roster = selectorRoster([makeByok()]);
  await openStartSh();
  await userEvent.click(screen.getByLabelText("Configure agent1"));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "claude-code");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code route" }), ROUTE_A);
  await pickModel("claude-code", REASONER_ID);
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "high");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code route" }), ROUTE_B);
  await waitFor(() => expect(screen.getByRole("combobox", { name: "claude-code route" })).toHaveValue(`byok:${KEY_B}`));
  const b3Disabled = await captureDisabledState();
  expect(b3Disabled.refusal).toMatch(/reasoning_effort/i);
  expect((b3Disabled.panelSeats?.agent1 as RunTargetSelection).options).toBeUndefined();
  expect((b3Disabled.panelSeats?.agent1 as RunTargetSelection).selectedFields).toEqual(["model"]);
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "high");
  expect((await captureEnabledSubmit()).postStartSh).toEqual({ env: {}, selected_fields: { agent1: ["model", "reasoning"] } });

  // Fallback replacement on native->BYOK and BYOK->native switch must NOT retain "model".
  const onlyFlash = makeByok("claude-code", true);
  const keyBRouteFallback = {
    ...onlyFlash.modelRoutes![1]!,
    catalog: { state: "credential_derived" as const, freshness: "fresh" as const, choices: [FLASH_ID], models: [mkModel(FLASH_ID)] },
  };
  const fallbackByok = targetForByokRoute(
    { ...onlyFlash, modelRoutes: [onlyFlash.modelRoutes![0]!, keyBRouteFallback] },
    { harness: "claude-code", providerModelId: CLAUDE_OPUS, selectedFields: ["model", "reasoning"] },
    keyBRouteFallback,
  );
  expect(fallbackByok.providerModelId).toBe(FLASH_ID);
  expect(fallbackByok.selectedFields).toBeUndefined();

  const nativeOther = makeNative({ twoCreds: true, satisfying: true });
  const credBOnlySonnet = {
    ...nativeOther.credentialChoices![1]!,
    modelCatalog: { state: "credential_derived" as const, freshness: "fresh" as const, userListed: true, choices: [CLAUDE_SONNET], models: [mkModel(CLAUDE_SONNET, "anthropic")] },
  };
  const fallbackNative = targetForCredential(
    { ...nativeOther, credentialChoices: [nativeOther.credentialChoices![0]!, credBOnlySonnet] },
    { harness: "claude-code", providerModelId: REASONER_ID, gateway: "litellm", credentialId: KEY_A, options: { reasoning_effort: "high" }, selectedFields: ["model", "reasoning"] },
    VAULT[1],
  );
  expect(fallbackNative.providerModelId).toBe(CLAUDE_SONNET);
  expect(fallbackNative.selectedFields).toBeUndefined();
});

it("keeps markers absent on untouched, cred-only, autofill, late native listing, and clears on real resets", async () => {
  await openStartSh();
  expect((await captureEnabledSubmit()).postStartSh).toEqual({ env: {} });

  await userEvent.click(screen.getByLabelText("Configure agent1"));
  await userEvent.click(screen.getByRole("button", { name: "Keep task harness" }));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Credential" }), KEY_A);
  expect((await captureEnabledSubmit()).postStartSh).toEqual({ env: {} });

  cleanup();
  await openStartSh();
  await userEvent.click(screen.getByLabelText("Configure agent1"));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "claude-code");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code route" }), ROUTE_A);
  await waitFor(() => expect(lastPanelRefusal).toMatch(/reasoning_effort/));
  const autofillDisabled = await captureDisabledState();
  expect(autofillDisabled.refusal).toMatch(/reasoning_effort/);
  expect((autofillDisabled.panelSeats?.agent1 as RunTargetSelection).selectedFields).toBeUndefined();

  // Late native targetsOnListedModels autofill must not mark "model".
  cleanup();
  const emitted: RunTargetSelection[][] = [];
  const stale = makeNative({ fresh: false, models: [] });
  const fresh = makeNative({ fresh: true });
  const init: RunTargetSelection[] = [{ harness: "claude-code" }];
  const { rerender } = render(
    <AgentSelector agents={selectorRoster([stale]).agents} rows={new Map([["claude-code", stale]])} targets={init}
      onTargetsChange={(next) => emitted.push([...next])} devUserId="me" credentials={VAULT} maxTargets={1}
      offerCompaction={false} unpickedLogin="Task default" trackSelectionIntent onLoadAgentModels={async () => fresh} />,
    { wrapper: liveWrapper().Wrapper },
  );
  rerender(
    <AgentSelector agents={selectorRoster([fresh]).agents} rows={new Map([["claude-code", fresh]])} targets={init}
      onTargetsChange={(next) => emitted.push([...next])} devUserId="me" credentials={VAULT} maxTargets={1}
      offerCompaction={false} unpickedLogin="Task default" trackSelectionIntent onLoadAgentModels={async () => fresh} />,
  );
  await waitFor(() => expect(emitted.length).toBeGreaterThan(0));
  expect(emitted[0][0].selectedFields).toBeUndefined();

  // Sibling reset, incompatible BYOK Task default reset, and harness switch.
  cleanup();
  roster = selectorRoster([makeByok("claude-code"), makeByok("pi")]);
  await openStartSh();
  for (const name of ["agent1", "agent2"]) {
    await userEvent.click(screen.getByLabelText(`Configure ${name}`));
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "claude-code");
    await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code route" }), ROUTE_A);
    await pickModel("claude-code", REASONER_ID);
    await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "high");
  }
  await userEvent.click(screen.getByLabelText("Configure agent1"));
  await userEvent.click(screen.getByRole("button", { name: "Use task default" }));
  expect((await captureEnabledSubmit()).postStartSh).toEqual({ env: {}, selected_fields: { agent2: ["model", "reasoning"] } });

  await userEvent.click(screen.getByLabelText("Configure agent2"));
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code route" }), "Task default");
  const resetByok = await captureEnabledSubmit();
  expect(resetByok.teamSeats?.agent2).toEqual({ harness: "claude-code" });
  expect(resetByok.postStartSh).toEqual({ env: {} });

  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code route" }), ROUTE_A);
  await pickModel("claude-code", REASONER_ID);
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "pi");
  const switchedPi = await captureDisabledState();
  expect(switchedPi.refusal).toMatch(/needs a reasoning effort/i);
  expect((switchedPi.panelSeats?.agent2 as RunTargetSelection).selectedFields).toBeUndefined();
});

it("keeps AGY fixed effort unmarked, drops orphan markers, and keeps ordinary mode unchanged", async () => {
  roster = selectorRoster([makeAgy([])]);
  const change = vi.fn<(pick?: SeatPick) => void>();
  const first: RunTargetSelection = { harness: "antigravity-cli", providerModelId: AGY_LOW.providerModelId, credentialId: AGY_PROXY, credentialSource: "byo_api_key" };
  /** Hold AGY seat pick state across re-renders. */
  function AgySeat() {
    const [pick, setPick] = useState<SeatPick | undefined>(first);
    return <TeamSeatPicker user="me" credentials={VAULT} endpoints={[]} vaultError={false} pick={pick}
      startSh={{ seat: NATIVE_PLAN.members[0], offer: OFFER }} change={(next) => { change(next); setPick(next); }} />;
  }
  const { rerender } = render(<AgySeat />, { wrapper: liveWrapper().Wrapper });
  roster = selectorRoster([makeAgy()]);
  rerender(<AgySeat />);
  await waitFor(() => expect(change).toHaveBeenCalledTimes(1));
  expect((change.mock.lastCall?.[0] as RunTargetSelection).selectedFields).toBeUndefined();

  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "antigravity-cli model" }), AGY_BASE.providerModelId);
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "antigravity-cli reasoning effort" }), "high");
  expect((change.mock.lastCall?.[0] as RunTargetSelection).selectedFields).toEqual(["model", "reasoning"]);
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "antigravity-cli model" }), AGY_LOW.providerModelId);
  expect((change.mock.lastCall?.[0] as RunTargetSelection).selectedFields).toEqual(["model"]);

  const orphan = startShChoices({ seats: { agent1: { harness: "claude-code", selectedFields: ["model", "reasoning"] } } }, NATIVE_PLAN.members, OFFER, VAULT);
  expect(startShSelectedFields(orphan.seats)).toBeUndefined();

  // Standalone ordinary TeamSeatPicker emits zero selectedFields; ordinary startRun omits start_sh.
  cleanup();
  roster = selectorRoster([makeNative()]);
  const ordChange = vi.fn<(pick?: SeatPick) => void>();
  /** Hold ordinary native seat pick state across re-renders. */
  function OrdinarySeat() {
    const [pick, setPick] = useState<SeatPick | undefined>({ harness: "claude-code", providerModelId: CLAUDE_SONNET });
    return <TeamSeatPicker user="me" credentials={VAULT} endpoints={[]} vaultError={false} pick={pick} change={(next) => { ordChange(next); setPick(next); }} />;
  }
  render(<OrdinarySeat />, { wrapper: liveWrapper().Wrapper });
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code model" }), CLAUDE_OPUS);
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "high");
  expect(ordChange.mock.lastCall?.[0]).not.toHaveProperty("selectedFields");

  await startRun({ taskId: TASK, agent: "team-harness", sandbox: "gcpbatch", startArgs: [], teamSeats: { agent1: { harness: "claude-code", providerModelId: CLAUDE_OPUS, options: { reasoning_effort: "high" }, selectedFields: ["model", "reasoning"] } } });
  expect(capturedPosts.at(-1)?.start_sh).toEqual({ args: [], literal_args: true, selected_fields: { agent1: ["model", "reasoning"] } });

  await startRun({ taskId: TASK, agent: "team-harness", sandbox: "gcpbatch", teamSeats: { agent1: { harness: "claude-code", providerModelId: CLAUDE_OPUS, options: { reasoning_effort: "high" }, selectedFields: ["model", "reasoning"] } } });
  expect(capturedPosts.at(-1)).not.toHaveProperty("start_sh");
});
