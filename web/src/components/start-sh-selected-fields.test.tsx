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
import { StartShSetup } from "@/components/start-sh-setup";
import { TeamSetup } from "@/components/team-planner";
import { TeamSeatPicker } from "@/components/team-seat-picker";

// Synthetic fixtures matching archived QA reproducer (no real provider, CLI, or live calls).
const TASK = "00000000-0000-4000-8000-0000000000a1";
const DEEPSEEK = "00000000-0000-4000-8000-0000000000d1";
const AGY_PROXY = "00000000-0000-4000-8000-0000000000e1";
const FLASH_ID = "deepseek/deepseek-flash";
const REASONER_ID = "deepseek/deepseek-reasoner";
const ROUTE_LABEL = "DeepSeek · deepseek key";

const VAULT: Credential[] = [
  { id: DEEPSEEK, label: "deepseek key", provider: "deepseek", kind: "api_key", usable: true } as Credential,
  { id: AGY_PROXY, label: "agy proxy", provider: "antigravity", kind: "api_proxy", usable: true } as Credential,
];

const OFFER: StartEnvOptions = {
  names: [{ name: "LANE", optional: false }],
  logins: [],
  gateway_seats: ["agent1", "agent2"],
  agent_logins: [
    { credential_id: DEEPSEEK, clis: ["claude", "claude-code", "pi"], gateway_clis: ["claude", "claude-code", "pi"] },
    { credential_id: AGY_PROXY, clis: ["antigravity-cli"] },
  ],
  judge_logins: [],
};

const FLASH = {
  ...model(FLASH_ID),
  harborModelName: FLASH_ID,
  provider: "deepseek",
  price: null,
  efforts: ["low", "medium", "high"],
};
const REASONER = {
  ...model(REASONER_ID),
  harborModelName: REASONER_ID,
  provider: "deepseek",
  price: null,
  efforts: ["low", "medium", "high"],
};
const AGY_BASE = {
  ...model("gemini-3.8-flash"),
  harborModelName: "antigravity/gemini-3.8-flash",
  provider: "antigravity",
  price: null,
  efforts: ["low", "medium", "high"],
};
const AGY_LOW = {
  ...model("gemini-3.8-flash-low"),
  harborModelName: "antigravity/gemini-3.8-flash-low",
  provider: "antigravity",
  price: null,
  efforts: ["low"],
};

function makeEntry(
  harnessName: string,
  options: {
    includeReasoner?: boolean;
    nativeCatalog?: AgentRosterEntry["modelCatalog"];
    includeByok?: boolean;
    nativeDefaultEffort?: boolean;
    satisfyingCredentialId?: string;
    satisfyingCredentialSource?: AgentRosterEntry["satisfyingCredentialSource"];
  } = {},
): AgentRosterEntry {
  const byokModels = options.includeReasoner ? [FLASH, REASONER] : [FLASH];
  const base = openRouterAgent(harnessName, []);
  return {
    ...base,
    credentialProvider: options.nativeCatalog ? "deepseek" : undefined,
    credentialKinds: ["api_key"],
    credentialChoices: undefined,
    satisfyingCredentialId: options.satisfyingCredentialId,
    satisfyingCredentialSource: options.satisfyingCredentialSource,
    gatewayModels: undefined,
    selfHostedModels: undefined,
    modelCatalog: options.nativeCatalog ?? { state: "unknown", choices: [] },
    launchOptions: [{
      name: "reasoning_effort",
      kind: "enum",
      choices: ["low", "medium", "high"],
      source: "cli_flag",
      ...(options.nativeDefaultEffort ? {} : { gatewayProviders: ["deepseek"] }),
    }],
    modelRoutes: options.includeByok === false ? [] : [{
      provider: "deepseek",
      credentialId: DEEPSEEK,
      credentialLabel: "deepseek key",
      gateway: "litellm",
      catalog: {
        state: "credential_derived",
        freshness: "fresh",
        choices: byokModels.map((item) => item.providerModelId),
        models: byokModels,
      },
    }],
  };
}

function makeNativeEntry(options: {
  withSatisfying?: boolean;
  fresh?: boolean;
  models?: AgentRosterEntry["modelCatalog"]["models"];
} = {}): AgentRosterEntry {
  const models = options.models ?? [
    { ...FLASH, providerModelId: "deepseek-flash", harborModelName: "deepseek-flash", provider: "deepseek" },
    { ...REASONER, providerModelId: "deepseek-reasoner", harborModelName: "deepseek-reasoner", provider: "deepseek" },
  ];
  return makeEntry("claude-code", {
    includeByok: false,
    nativeDefaultEffort: true,
    satisfyingCredentialId: options.withSatisfying ? DEEPSEEK : undefined,
    satisfyingCredentialSource: options.withSatisfying ? "byo_api_key" : undefined,
    nativeCatalog: {
      state: "credential_derived",
      freshness: options.fresh === false ? "stale" : "fresh",
      userListed: true,
      choices: models.map((item) => item.providerModelId),
      models,
    },
  });
}

function makeAgyEntry(models: AgentRosterEntry["modelCatalog"]["models"] = [AGY_BASE, AGY_LOW]): AgentRosterEntry {
  return {
    ...openRouterAgent("antigravity-cli", []),
    credentialProvider: "antigravity",
    credentialKinds: ["api_proxy"],
    satisfyingCredentialId: AGY_PROXY,
    satisfyingCredentialSource: "byo_api_key",
    modelRoutes: [],
    modelCatalog: {
      state: "credential_derived",
      freshness: "fresh",
      userListed: true,
      choices: models.map((item) => item.providerModelId),
      models,
    },
    launchOptions: [{
      name: "reasoning_effort",
      kind: "enum",
      source: "cli_flag",
      catalogField: "efforts",
      choices: ["low", "medium", "high"],
      required: true,
    }],
  };
}

const MAJOR_PLAN = {
  members: [
    {
      name: "agent1", role: "worker-1", cli: "claude", harnesses: ["claude-code"],
      model: "deepseek-flash", start: "now", reasoning: "xhigh" as string | null,
      own_command: true, model_in_command: true, reasoning_in_command: false,
    },
    {
      name: "agent2", role: "worker-2", cli: "claude", harnesses: ["claude-code"],
      model: "deepseek-flash", start: "now", reasoning: "xhigh" as string | null,
      own_command: true, model_in_command: true, reasoning_in_command: false,
    },
  ],
  lineups: "1",
  trials: "1",
  experiment: "",
  compute: null,
  pricing: null,
};

let activePlan = MAJOR_PLAN;
let roster = selectorRoster([makeEntry("claude-code", { includeReasoner: true })]);
let lastPanelSeats: Choices["seats"] | undefined;
let lastPanelRefusal: string | null = null;
const start = vi.fn();
const capturedPosts: Record<string, unknown>[] = [];

vi.mock("@/data/hooks", async (original) => ({
  ...(await original<object>()),
  useJudgeCatalog: () => ({ data: [] }),
  useVault: () => ({ resources: { credentials: VAULT, endpoints: [] } }),
  usePickerRoster: () => ({
    ...roster,
    verdicts: roster.agents,
    loadAgentModels: roster.onLoadAgentModels,
    heldAgentModels: () => undefined,
    rowErrors: new Map(),
    unreadable: [],
    isPending: false,
    isError: false,
  }),
}));
vi.mock("@/data/agent-catalog-hooks", () => ({ useAgentCatalog: () => ({}) }));

beforeEach(() => {
  installFakeEventSource();
  activePlan = MAJOR_PLAN;
  roster = selectorRoster([makeEntry("claude-code", { includeReasoner: true })]);
  lastPanelSeats = undefined;
  lastPanelRefusal = null;
  capturedPosts.length = 0;
  start.mockReset().mockResolvedValue(undefined);
  vi.stubGlobal("fetch", vi.fn(async (url: string | URL | Request, init?: RequestInit) => {
    const u = String(url);
    if (u.endsWith("/start-env")) return Response.json(OFFER);
    if (u.endsWith("/tasks/team-plans")) return Response.json({ tasks: { [TASK]: activePlan }, trials: "1" });
    if (u.endsWith(`/tasks/${TASK}`)) return Response.json({ task_id: TASK });
    if (u.endsWith("/jobs") && init?.method === "POST") {
      capturedPosts.push(JSON.parse(String(init.body)) as Record<string, unknown>);
      return Response.json({
        job_id: "00000000-0000-4000-8000-0000000000f1",
        status: "pending",
        submitted_at: "2026-12-27T00:00:00Z",
        kind: "harbor",
      });
    }
    return Response.json({});
  }));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function Page() {
  const [on, setOn] = useState(false);
  return (
    <StartShSetup taskId={TASK} contributorId="me" devUserId="me" on={on} onToggle={setOn}
      start={start} disabled={false} refusal={null}>
      {(startSh) => (
        <TeamSetup devUserId="me" startSh={startSh && {
          ...startSh,
          form: (panel) => {
            lastPanelSeats = panel?.seats;
            lastPanelRefusal = panel?.refusal ?? null;
            return startSh.form(panel);
          },
        }}
          tasks={[{ id: TASK, title: "Team", version: 1, tags: ["team-harness"] }]}>
          Ordinary
        </TeamSetup>
      )}
    </StartShSetup>
  );
}

async function openStartSh() {
  render(<Page />, { wrapper: liveWrapper().Wrapper });
  await screen.findByRole("region", { name: "Team lineup" });
  await userEvent.click(await screen.findByRole("checkbox", { name: "Run the package's start.sh" }));
}

async function serializeViaStartRun(teamSeats?: Choices["seats"], startEnv: Record<string, never> = {}) {
  await startRun({
    taskId: TASK,
    agent: "team-harness",
    sandbox: "gcpbatch",
    startEnv,
    teamSeats,
  });
  const postBody = capturedPosts.at(-1)!;
  return {
    teamSeats,
    derivedSelectedFields: startShSelectedFields(teamSeats),
    wire: teamSeats ? wireLineup(teamSeats) : undefined,
    postStartSh: postBody.start_sh as Record<string, unknown> | undefined,
    postTeamLineup: postBody.team_lineup as Record<string, unknown> | undefined,
  };
}

async function captureRunOrDisabled() {
  const button = screen.getByRole("button", { name: "▸ Run start.sh" });
  await act(async () => { await Promise.resolve(); });
  if (button.hasAttribute("disabled")) {
    return {
      runDisabled: true,
      refusal: lastPanelRefusal,
      ...(await serializeViaStartRun(lastPanelSeats)),
    };
  }
  await userEvent.click(button);
  const req = start.mock.lastCall?.[0];
  return {
    runDisabled: false,
    refusal: lastPanelRefusal,
    ...(await serializeViaStartRun(req?.teamSeats)),
  };
}

async function pickModelViaRealControl(harness: string, modelId: string) {
  const modelControl = await screen.findByRole("combobox", { name: `${harness} model` });
  if (modelControl.tagName === "SELECT") {
    await userEvent.selectOptions(modelControl, modelId);
  } else {
    await userEvent.click(modelControl);
    await userEvent.click(await screen.findByRole("option", { name: new RegExp(modelId) }));
  }
}

it("distinguishes BYOK combobox autofill+effort from deliberate same model+effort in state and start_sh.selected_fields", async () => {
  await openStartSh();
  await userEvent.click(screen.getByLabelText("Configure agent1"));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "claude-code");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code route" }), ROUTE_LABEL);
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "high");
  const m3a = await captureRunOrDisabled();

  cleanup();
  await openStartSh();
  await userEvent.click(screen.getByLabelText("Configure agent1"));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "claude-code");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code route" }), ROUTE_LABEL);
  await pickModelViaRealControl("claude-code", REASONER_ID);
  await pickModelViaRealControl("claude-code", FLASH_ID);
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "high");
  const m3b = await captureRunOrDisabled();

  expect(m3a.runDisabled).toBe(false);
  expect(m3b.runDisabled).toBe(false);
  expect(m3a.wire).toEqual(m3b.wire);
  expect(m3a.postTeamLineup).toEqual(m3b.postTeamLineup);
  expect((m3a.teamSeats?.agent1 as RunTargetSelection).selectedFields).toEqual(["reasoning"]);
  expect((m3b.teamSeats?.agent1 as RunTargetSelection).selectedFields).toEqual(["model", "reasoning"]);
  expect(m3a.postStartSh).toEqual({ env: {}, selected_fields: { agent1: ["reasoning"] } });
  expect(m3b.postStartSh).toEqual({ env: {}, selected_fields: { agent1: ["model", "reasoning"] } });
  expect(JSON.stringify(m3a.postTeamLineup)).not.toContain("selected");
  expect(JSON.stringify(m3b.postTeamLineup)).not.toContain("selected");

  // Switching gateway model after deliberate effort drops stale "reasoning".
  await pickModelViaRealControl("claude-code", REASONER_ID);
  const switchedModel = await captureRunOrDisabled();
  expect((switchedModel.teamSeats?.agent1 as RunTargetSelection).options).toBeUndefined();
  expect((switchedModel.teamSeats?.agent1 as RunTargetSelection).selectedFields).toEqual(["model"]);
  expect(switchedModel.postStartSh).toEqual({ env: {}, selected_fields: { agent1: ["model"] } });
});

it("distinguishes native select autofill+effort from deliberate same model+effort and keeps model through effort edits", async () => {
  roster = selectorRoster([makeNativeEntry()]);
  await openStartSh();
  await userEvent.click(screen.getByLabelText("Configure agent1"));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "claude-code");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "high");
  const m4a = await captureRunOrDisabled();

  cleanup();
  await openStartSh();
  await userEvent.click(screen.getByLabelText("Configure agent1"));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "claude-code");
  await pickModelViaRealControl("claude-code", "deepseek-reasoner");
  await pickModelViaRealControl("claude-code", "deepseek-flash");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "high");
  const m4b = await captureRunOrDisabled();

  expect(m4a.wire).toEqual(m4b.wire);
  expect(m4a.postTeamLineup).toEqual(m4b.postTeamLineup);
  expect((m4a.teamSeats?.agent1 as RunTargetSelection).selectedFields).toEqual(["reasoning"]);
  expect((m4b.teamSeats?.agent1 as RunTargetSelection).selectedFields).toEqual(["model", "reasoning"]);
  expect(m4a.postStartSh).toEqual({ env: {}, selected_fields: { agent1: ["reasoning"] } });
  expect(m4b.postStartSh).toEqual({ env: {}, selected_fields: { agent1: ["model", "reasoning"] } });

  // Clearing effort drops "reasoning" while preserving deliberate "model".
  const effortSelect = await screen.findByRole("combobox", { name: "claude-code reasoning effort" });
  await userEvent.selectOptions(effortSelect, "");
  const clearedEffort = await captureRunOrDisabled();
  expect((clearedEffort.teamSeats?.agent1 as RunTargetSelection).selectedFields).toEqual(["model"]);
  expect(clearedEffort.postStartSh).toEqual({ env: {}, selected_fields: { agent1: ["model"] } });
});

it("keeps selectedFields absent on untouched, cred-only, harness-only, autofill, and late native listing", async () => {
  await openStartSh();
  const untouched = await captureRunOrDisabled();
  expect(untouched.postStartSh).toEqual({ env: {} });
  expect(untouched.derivedSelectedFields).toBeUndefined();

  await userEvent.click(screen.getByLabelText("Configure agent1"));
  await userEvent.click(screen.getByRole("button", { name: "Keep task harness" }));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Credential" }), DEEPSEEK);
  const credOnly = await captureRunOrDisabled();
  expect(credOnly.postStartSh).toEqual({ env: {} });

  cleanup();
  await openStartSh();
  await userEvent.click(screen.getByLabelText("Configure agent1"));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "claude-code");
  const harnessOnly = await captureRunOrDisabled();
  expect(harnessOnly.postStartSh).toEqual({ env: {} });

  const routeSelect = await screen.findByRole("combobox", { name: "claude-code route" });
  await userEvent.selectOptions(routeSelect, ROUTE_LABEL);
  await waitFor(() => expect(routeSelect).toHaveDisplayValue(ROUTE_LABEL));
  await waitFor(() => expect(lastPanelRefusal).toMatch(/reasoning_effort/));
  const routeAutofill = await captureRunOrDisabled();
  expect((routeAutofill.teamSeats?.agent1 as RunTargetSelection).selectedFields).toBeUndefined();
  expect(routeAutofill.postStartSh).toEqual({ env: {} });

  // Late native targetsOnListedModels autofill must not mark "model".
  cleanup();
  const emittedNative: RunTargetSelection[][] = [];
  const staleNative = makeNativeEntry({ fresh: false, models: [] });
  const freshNative = makeNativeEntry({ fresh: true });
  const initialTargets: RunTargetSelection[] = [{ harness: "claude-code" }];
  const { rerender } = render(
    <AgentSelector
      agents={selectorRoster([staleNative]).agents}
      rows={new Map([["claude-code", staleNative]])}
      targets={initialTargets}
      onTargetsChange={(next) => emittedNative.push([...next])}
      devUserId="me"
      credentials={VAULT}
      maxTargets={1}
      offerCompaction={false}
      unpickedLogin="Task default"
      trackSelectionIntent
      onLoadAgentModels={async () => freshNative}
    />,
    { wrapper: liveWrapper().Wrapper },
  );
  rerender(
    <AgentSelector
      agents={selectorRoster([freshNative]).agents}
      rows={new Map([["claude-code", freshNative]])}
      targets={initialTargets}
      onTargetsChange={(next) => emittedNative.push([...next])}
      devUserId="me"
      credentials={VAULT}
      maxTargets={1}
      offerCompaction={false}
      unpickedLogin="Task default"
      trackSelectionIntent
      onLoadAgentModels={async () => freshNative}
    />,
  );
  await waitFor(() => expect(emittedNative.length).toBeGreaterThan(0));
  expect(emittedNative[0][0].providerModelId).toBe("deepseek-flash");
  expect(emittedNative[0][0].selectedFields).toBeUndefined();
  const lateChoices = startShChoices({ seats: { agent1: emittedNative[0][0] } }, activePlan.members, OFFER, VAULT);
  expect(startShSelectedFields(lateChoices.seats)).toBeUndefined();
});

it("clears selectedFields on route reset, incompatible route, harness reset, and sibling Use task default", async () => {
  await openStartSh();
  for (const name of ["agent1", "agent2"]) {
    await userEvent.click(screen.getByLabelText(`Configure ${name}`));
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "claude-code");
    await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code route" }), ROUTE_LABEL);
    await pickModelViaRealControl("claude-code", REASONER_ID);
    await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "high");
  }
  const both = await captureRunOrDisabled();
  expect(both.postStartSh).toEqual({
    env: {},
    selected_fields: { agent1: ["model", "reasoning"], agent2: ["model", "reasoning"] },
  });

  // Reset only agent1 via Use task default; agent2 keeps its deliberate fields.
  await userEvent.click(screen.getByLabelText("Configure agent1"));
  await userEvent.click(screen.getByRole("button", { name: "Use task default" }));
  const afterSiblingReset = await captureRunOrDisabled();
  expect(afterSiblingReset.teamSeats?.agent1).toBeUndefined();
  expect((afterSiblingReset.teamSeats?.agent2 as RunTargetSelection).selectedFields).toEqual(["model", "reasoning"]);
  expect(afterSiblingReset.postStartSh).toEqual({
    env: {},
    selected_fields: { agent2: ["model", "reasoning"] },
  });

  // Switch agent2 back to Task default route (incompatible stripped route -> bare { harness }).
  await userEvent.click(screen.getByLabelText("Configure agent2"));
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code route" }), "Task default");
  const afterRouteReset = await captureRunOrDisabled();
  expect(afterRouteReset.teamSeats?.agent2).toEqual({ harness: "claude-code" });
  expect(afterRouteReset.postStartSh).toEqual({ env: {} });

  // Picking a different route clears any stale marker; switching harness resets.
  roster = selectorRoster([
    makeEntry("claude-code", { includeReasoner: true }),
    makeEntry("pi", { includeReasoner: true }),
  ]);
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code route" }), ROUTE_LABEL);
  await pickModelViaRealControl("claude-code", REASONER_ID);
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "pi");
  const afterHarnessSwitch = await captureRunOrDisabled();
  expect((afterHarnessSwitch.teamSeats?.agent2 as RunTargetSelection).selectedFields).toBeUndefined();
  expect(afterHarnessSwitch.postStartSh).toEqual({ env: {} });
});

it("keeps AGY fixed effort unmarked and leaves native satisfyingCredentialId model pick marked", async () => {
  const agy = makeAgyEntry();
  const agyEmpty = makeAgyEntry([]);
  roster = selectorRoster([agyEmpty]);
  const change = vi.fn<(pick?: SeatPick) => void>();
  const first: RunTargetSelection = {
    harness: "antigravity-cli",
    providerModelId: AGY_LOW.providerModelId,
    credentialId: AGY_PROXY,
    credentialSource: "byo_api_key",
  };
  function AgySeat() {
    const [pick, setPick] = useState<SeatPick | undefined>(first);
    return (
      <TeamSeatPicker
        user="me"
        credentials={VAULT}
        endpoints={[]}
        vaultError={false}
        pick={pick}
        startSh={{ seat: activePlan.members[0], offer: OFFER }}
        change={(next) => { change(next); setPick(next); }}
      />
    );
  }
  const { rerender } = render(<AgySeat />, { wrapper: liveWrapper().Wrapper });
  roster = selectorRoster([agy]);
  rerender(<AgySeat />);
  await waitFor(() => expect(change).toHaveBeenCalledTimes(1));
  const derived = change.mock.lastCall?.[0] as RunTargetSelection;
  expect(derived.options).toEqual({ reasoning_effort: "low" });
  expect(derived.selectedFields).toBeUndefined();

  // Picking AGY base then low explicitly marks only "model", never fixed "reasoning".
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "antigravity-cli model" }), AGY_BASE.providerModelId);
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "antigravity-cli reasoning effort" }), "high");
  expect((change.mock.lastCall?.[0] as RunTargetSelection).selectedFields).toEqual(["model", "reasoning"]);
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "antigravity-cli model" }), AGY_LOW.providerModelId);
  const pickedLow = change.mock.lastCall?.[0] as RunTargetSelection;
  expect(pickedLow.options).toEqual({ reasoning_effort: "low" });
  expect(pickedLow.selectedFields).toEqual(["model"]);

  // Native harness with satisfyingCredentialId still keeps "model" when route is left on Task default.
  cleanup();
  roster = selectorRoster([makeNativeEntry({ withSatisfying: true })]);
  await openStartSh();
  await userEvent.click(screen.getByLabelText("Configure agent1"));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "claude-code");
  await pickModelViaRealControl("claude-code", "deepseek-reasoner");
  const nativeSat = await captureRunOrDisabled();
  expect((nativeSat.teamSeats?.agent1 as RunTargetSelection).selectedFields).toEqual(["model"]);
  expect(nativeSat.postStartSh).toEqual({ env: {}, selected_fields: { agent1: ["model"] } });
});

it("drops orphaned selectedFields in startShChoices and sends selected_fields when only startArgs requests package mode", async () => {
  const orphan = startShChoices(
    { seats: { agent1: { harness: "claude-code", selectedFields: ["model", "reasoning"] } } },
    MAJOR_PLAN.members,
    OFFER,
    VAULT,
  );
  expect((orphan.seats?.agent1 as RunTargetSelection).selectedFields).toBeUndefined();
  expect(startShSelectedFields(orphan.seats)).toBeUndefined();

  await startRun({
    taskId: TASK,
    agent: "team-harness",
    sandbox: "gcpbatch",
    startArgs: [],
    teamSeats: {
      agent1: {
        harness: "claude-code",
        providerModelId: "deepseek-reasoner",
        options: { reasoning_effort: "high" },
        selectedFields: ["model", "reasoning"],
      },
    },
  });
  expect(capturedPosts.at(-1)?.start_sh).toEqual({
    args: [],
    literal_args: true,
    selected_fields: { agent1: ["model", "reasoning"] },
  });
});

it("emits zero selectedFields in ordinary mode and omits start_sh when no package start is requested", async () => {
  roster = selectorRoster([makeNativeEntry()]);
  const change = vi.fn<(pick?: SeatPick) => void>();
  function OrdinarySeat() {
    const [pick, setPick] = useState<SeatPick | undefined>({
      harness: "claude-code",
      providerModelId: "deepseek-flash",
    });
    return (
      <TeamSeatPicker
        user="me"
        credentials={VAULT}
        endpoints={[]}
        vaultError={false}
        pick={pick}
        change={(next) => { change(next); setPick(next); }}
      />
    );
  }
  render(<OrdinarySeat />, { wrapper: liveWrapper().Wrapper });
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code model" }), "deepseek-reasoner");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "high");
  expect(change.mock.lastCall?.[0]).not.toHaveProperty("selectedFields");

  // Ordinary startRun (no startEnv, no startArgs) omits start_sh even if a seat has selectedFields.
  await startRun({
    taskId: TASK,
    agent: "team-harness",
    sandbox: "gcpbatch",
    teamSeats: {
      agent1: {
        harness: "claude-code",
        providerModelId: "deepseek-reasoner",
        options: { reasoning_effort: "high" },
        selectedFields: ["model", "reasoning"],
      },
    },
  });
  expect(capturedPosts.at(-1)).not.toHaveProperty("start_sh");
});
