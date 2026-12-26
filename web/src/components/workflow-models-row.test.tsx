import { useQueryClient } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { LoopSettingsAlerts } from "@/components/loop-settings-alert";
import {
  parseRefinementSettings,
  refinementKeys,
  type RefinementSetting,
  type RefinementSettings,
  type SettingModel,
} from "@/data/refinement-client";
import { IdentityProvider } from "@/lib/identity";
import * as identityStore from "@/lib/identity-store";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";
import { ViewerQueryClient } from "@/lib/viewer-cache";

import { effortChoicesOf, YourModelsRow } from "./workflow-models-row";

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";
const MODELS_PATH = `/refinement/workflows/${WF}/models`;

interface RawSetting {
  workflow: string;
  lane: string | null;
  name: string;
  type: string;
  label: string;
  help: string;
  placeholder: string | null;
  choices: { value: string; label: string; models?: SettingModel[] }[] | null;
  value: unknown;
  instead?: string | null;
  set: boolean;
  inherited_from: string;
  withheld: { code?: string; summary: string } | null;
}

interface RawSettingsDoc {
  format: number;
  settings: RawSetting[];
  setting_texts: { workflow: string; lane: string | null; field: string; value: string }[];
  setting_defaults?: { field: string; value: string }[];
  setting_efforts?: { value: string }[];
}

const BUILTIN_CLAUDE_MODELS: SettingModel[] = [
  { value: "claude-opus-5-5", efforts: ["low", "medium", "high", "xhigh", "max"] },
  { value: "claude-sonnet-5-5", efforts: ["low", "medium", "high", "xhigh", "max"] },
];

const BUILTIN_CODEX_MODELS: SettingModel[] = [
  { value: "gpt-6.3-astra", efforts: ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"] },
  { value: "gpt-6.2-sol", efforts: ["low", "medium", "high", "xhigh", "max", "ultra"] },
];

const BUILTIN_AGY_MODELS: SettingModel[] = [
  { value: "gemini-4-neon", efforts: ["low", "medium", "high", "xhigh"] },
];

/** Build one minimal records-v1 CLI setting record with optional added/shadowed models. */
function cliRaw(
  over: {
    claude?: SettingModel[];
    codex?: SettingModel[];
    agy?: SettingModel[];
  } = {},
): RawSetting {
  return {
    workflow: WF,
    lane: null,
    name: "cli",
    type: "choice",
    label: "Agent CLI",
    help: "What each round runs on.",
    placeholder: null,
    choices: [
      { value: "claude", label: "Claude Code", models: over.claude ?? BUILTIN_CLAUDE_MODELS },
      { value: "codex", label: "Codex", models: over.codex ?? BUILTIN_CODEX_MODELS },
      { value: "agy", label: "Antigravity (agy)", models: over.agy ?? BUILTIN_AGY_MODELS },
    ],
    value: "claude",
    set: true,
    inherited_from: "workflow",
    withheld: null,
  };
}

/** Build a workflow-only settings document matching hosted GET/POST replies. */
function settingsDoc(opts: {
  cli?: RawSetting;
  modelValue?: string;
  modelInstead?: string | null;
  effortValue?: string;
  settingEfforts?: { value: string }[];
  includeEfforts?: boolean;
  lane?: string;
} = {}): RawSettingsDoc {
  const wfCli = opts.cli ?? cliRaw();
  const wfModel: RawSetting = {
    workflow: WF,
    lane: null,
    name: "model",
    type: "model",
    label: "Model",
    help: "The model.",
    placeholder: null,
    choices: null,
    value: opts.modelValue ?? "claude-opus-5-5",
    set: true,
    inherited_from: "workflow",
    withheld: null,
    ...(opts.modelInstead ? { instead: opts.modelInstead } : {}),
  };
  const wfEffort: RawSetting = {
    workflow: WF,
    lane: null,
    name: "effort",
    type: "effort",
    label: "Effort",
    help: "The effort.",
    placeholder: null,
    choices: null,
    value: opts.effortValue ?? "medium",
    set: Boolean(opts.effortValue ?? "medium"),
    inherited_from: "workflow",
    withheld: null,
  };
  const wf = [wfCli, wfModel, wfEffort];
  const laneRows = opts.lane
    ? wf.map((row) => ({ ...row, lane: opts.lane!, inherited_from: "workflow" }))
    : [];
  return {
    format: 1,
    settings: [...wf, ...laneRows],
    setting_texts: [],
    setting_defaults: [{ field: "brief", value: "Synthetic default brief." }],
    ...(opts.includeEfforts === false
      ? {}
      : {
          setting_efforts:
            opts.settingEfforts ??
            ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"].map((value) => ({ value })),
        }),
  };
}

/** Parse the workflow CLI record out of a raw settings fixture. */
function cliSettingOf(doc: RawSettingsDoc): RefinementSetting {
  return parseRefinementSettings(doc).workflow.find((each) => each.name === "cli")!;
}

/** Stub fetch for POST /models and record every outgoing call. */
function stubModels(reply: () => Response | Promise<Response>) {
  const calls: { path: string; method: string; body: Record<string, unknown> }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path !== MODELS_PATH || init?.method !== "POST") {
        throw new Error(`unexpected fetch ${init?.method ?? "GET"} ${String(input)}`);
      }
      calls.push({ path, method: init.method, body: JSON.parse(String(init.body)) as Record<string, unknown> });
      return reply();
    }),
  );
  return calls;
}

/** Render YourModelsRow with liveWrapper and optional folded alert outlet. */
function renderRow(props: Partial<Parameters<typeof YourModelsRow>[0]> & { cliRecord?: RefinementSetting; folded?: boolean } = {}) {
  const { Wrapper, client } = liveWrapper();
  const baseDoc = settingsDoc();
  const cliRecord = props.cliRecord ?? cliSettingOf(baseDoc);
  const cli = props.cli ?? "claude";
  const models = props.models ?? cliRecord.choices.find((each) => each.value === cli)?.models ?? [];
  const efforts = props.efforts ?? effortChoicesOf(cliRecord, parseRefinementSettings(baseDoc).efforts);
  const outlet = props.folded ? document.createElement("div") : null;
  if (outlet) {
    outlet.setAttribute("data-testid", "folded-outlet");
    document.body.appendChild(outlet);
  }
  const onAccessLost = props.onAccessLost ?? vi.fn();
  const view = render(
    <LoopSettingsAlerts.Provider value={outlet}>
      <YourModelsRow
        workflowId={WF}
        userId={USER}
        cli={cli}
        cliLabel={props.cliLabel ?? "Claude Code"}
        models={models}
        efforts={efforts}
        serviceOn={props.serviceOn ?? true}
        onAccessLost={onAccessLost}
        canKeepWriting={props.canKeepWriting}
      />
    </LoopSettingsAlerts.Provider>,
    { wrapper: Wrapper },
  );
  return { ...view, client, onAccessLost, outlet };
}

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  cleanup();
  document.querySelectorAll('[data-testid="folded-outlet"]').forEach((node) => node.remove());
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("uses setting_efforts in engine order, preserves empty arrays, and orders built-ins before added-only efforts when absent", () => {
  // Engine order wins even when custom order reverses built-ins.
  const ordered = parseRefinementSettings(
    settingsDoc({
      settingEfforts: [{ value: "persistent" }, { value: "low" }, { value: "ultra" }],
    }),
  );
  expect(ordered.efforts).toEqual(["persistent", "low", "ultra"]);
  expect(effortChoicesOf(cliSettingOf(settingsDoc()), ordered.efforts)).toEqual(["persistent", "low", "ultra"]);

  // Explicit empty array is preserved rather than falling back to CLI models.
  const empty = parseRefinementSettings(settingsDoc({ settingEfforts: [] }));
  expect(empty.efforts).toEqual([]);
  expect(effortChoicesOf(cliSettingOf(settingsDoc()), empty.efforts)).toEqual([]);

  // Absent setting_efforts: added Claude model carrying persistent must NOT jump ahead of Codex's ultra.
  const claudeAddedPersistent = cliRaw({
    claude: [
      ...BUILTIN_CLAUDE_MODELS,
      { value: "my-claude", efforts: ["low", "persistent"], added: true },
    ],
  });
  const absentPersistent = parseRefinementSettings(settingsDoc({ cli: claudeAddedPersistent, includeEfforts: false }));
  expect(absentPersistent.efforts).toBeNull();
  expect(effortChoicesOf(cliSettingOf(settingsDoc({ cli: claudeAddedPersistent, includeEfforts: false })), absentPersistent.efforts)).toEqual([
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "ultra",
    "persistent",
  ]);

  // Older-service shadow limitation: shadowing the sole built-in carrying persistent moves persistent to the added-only pass.
  const shadowedSolePersistent = cliRaw({
    codex: [
      { value: "gpt-6.3-astra", efforts: ["low", "persistent"], added: true },
      { value: "gpt-6.2-sol", efforts: ["low", "medium", "high", "xhigh", "max", "ultra"] },
    ],
  });
  const withEngineList = parseRefinementSettings(
    settingsDoc({
      cli: shadowedSolePersistent,
      settingEfforts: ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"].map((value) => ({ value })),
    }),
  );
  expect(effortChoicesOf(cliSettingOf(settingsDoc({ cli: shadowedSolePersistent })), withEngineList.efforts)).toEqual([
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "ultra",
    "persistent",
  ]);
  const shadowWithLaterBuiltin = cliRaw({
    codex: [
      { value: "gpt-6.3-astra", efforts: ["low", "persistent"], added: true },
      { value: "gpt-6.2-sol", efforts: ["low", "medium", "high", "xhigh", "max", "ultra"] },
    ],
    agy: [
      { value: "gemini-4-neon", efforts: ["low", "medium", "high", "xhigh", "beta-effort"] },
    ],
  });
  expect(effortChoicesOf(cliSettingOf(settingsDoc({ cli: shadowWithLaterBuiltin, includeEfforts: false })), null)).toEqual([
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "ultra",
    "beta-effort",
    "persistent",
  ]);
});

it("adds models with engine-ordered efforts (or none for agy) and omits lane and remove", async () => {
  const user = userEvent.setup();
  const calls = stubModels(() => new Response(JSON.stringify(settingsDoc())));
  const { client } = renderRow({
    efforts: ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"],
  });
  const invalidate = vi.spyOn(client, "invalidateQueries");

  await user.type(screen.getByRole("textbox", { name: "Custom model name" }), "my-claude");
  await user.click(screen.getByRole("checkbox", { name: "persistent" }));
  await user.click(screen.getByRole("checkbox", { name: "low" }));
  await user.click(screen.getByRole("button", { name: "Add to Claude Code" }));

  await waitFor(() =>
    expect(calls).toEqual([
      { path: MODELS_PATH, method: "POST", body: { cli: "claude", model: "my-claude", efforts: ["low", "persistent"] } },
    ]),
  );
  expect(calls[0].body).not.toHaveProperty("lane");
  expect(calls[0].body).not.toHaveProperty("remove");
  await waitFor(() => expect(screen.getByRole("textbox", { name: "Custom model name" })).toHaveValue(""));
  expect(screen.getByRole("checkbox", { name: "low" })).not.toBeChecked();
  expect(screen.getByRole("checkbox", { name: "persistent" })).not.toBeChecked();
  expect(invalidate).toHaveBeenCalledWith({ queryKey: refinementKeys.settings(USER, WF) });

  // Adding with no efforts checked (agy model naming its effort inline) sends [].
  await user.type(screen.getByRole("textbox", { name: "Custom model name" }), "gemini-4-carbon");
  await user.click(screen.getByRole("button", { name: "Add to Claude Code" }));
  await waitFor(() =>
    expect(calls.at(-1)?.body).toEqual({ cli: "claude", model: "gemini-4-carbon", efforts: [] }),
  );
});

it("removes an added chip without efforts or lane and invalidates scoped settings without overwriting lane cache", async () => {
  const user = userEvent.setup();
  const wfOnlyReply = settingsDoc({
    cli: cliRaw({ claude: BUILTIN_CLAUDE_MODELS }),
    modelValue: "custom-claude-only",
    effortValue: "high",
  });
  const calls = stubModels(() => new Response(JSON.stringify(wfOnlyReply)));
  const wfKey = [...refinementKeys.settings(USER, WF), ""];
  const laneKey = [...refinementKeys.settings(USER, WF), "override-lane"];
  const withAdded = cliRaw({
    claude: [...BUILTIN_CLAUDE_MODELS, { value: "custom-claude-only", efforts: ["low", "high"], added: true }],
  });
  const { client } = renderRow({ cliRecord: cliSettingOf(settingsDoc({ cli: withAdded })) });
  const wfOnlyWithoutEfforts = settingsDoc({
    cli: cliRaw({ claude: BUILTIN_CLAUDE_MODELS }),
    modelValue: "custom-claude-only",
    effortValue: "high",
    includeEfforts: false,
  });
  const wfSeed: RefinementSettings = {
    ...parseRefinementSettings(wfOnlyReply),
    efforts: ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"],
  };
  const laneSeed: RefinementSettings = {
    workflow: parseRefinementSettings(wfOnlyReply).workflow,
    lane: parseRefinementSettings(settingsDoc({ lane: "override-lane", modelValue: "gpt-6.2-sol", effortValue: "medium" }), "override-lane").lane,
    efforts: [],
  };
  client.setQueryData(wfKey, wfSeed);
  client.setQueryData(laneKey, laneSeed);
  const invalidate = vi.spyOn(client, "invalidateQueries");
  wfOnlyReply.settings = wfOnlyWithoutEfforts.settings;
  delete wfOnlyReply.setting_efforts;

  const remove = screen.getByRole("button", { name: "Take custom-claude-only off Claude Code's list" });
  expect(remove).toHaveAttribute("title", "Take custom-claude-only off Claude Code's list");
  await user.click(remove);

  await waitFor(() =>
    expect(calls).toEqual([
      { path: MODELS_PATH, method: "POST", body: { cli: "claude", model: "custom-claude-only", remove: true } },
    ]),
  );
  expect(calls[0].body).not.toHaveProperty("efforts");
  expect(calls[0].body).not.toHaveProperty("lane");
  await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: refinementKeys.settings(USER, WF) }));
  // Workflow-only POST response (and omitted setting_efforts) must never overwrite cached lane records or owner GET efforts.
  expect(client.getQueryData<RefinementSettings>(laneKey)?.lane.find((row) => row.name === "model")?.value).toBe("gpt-6.2-sol");
  expect(client.getQueryData<RefinementSettings>(wfKey)?.efforts).toEqual(["low", "medium", "high", "xhigh", "max", "ultra", "persistent"]);
});

it("shows 422/409/503 refusals even when folded, keeps draft text, and clears errors on edit or CLI switch", async () => {
  const user = userEvent.setup();
  let status = 422;
  let payload: object = { detail: "Claude-opus-5-5 is already in the list." };
  stubModels(() => new Response(JSON.stringify(payload), { status }));
  const { rerender, outlet } = renderRow({ folded: true });

  const input = screen.getByRole("textbox", { name: "Custom model name" });
  await user.type(input, "claude-opus-5-5");
  await user.click(screen.getByRole("button", { name: "Add to Claude Code" }));

  const alert = await waitFor(() => within(outlet!).getByRole("alert"));
  expect(alert).toHaveTextContent("Your models: Could not change the model list: Claude-opus-5-5 is already in the list.");
  expect(input).toHaveValue("claude-opus-5-5");

  // Editing input resets the refusal.
  await user.type(input, "-x");
  expect(within(outlet!).queryByRole("alert")).toBeNull();

  // 409 carries the service's sentence.
  status = 409;
  payload = { detail: "This change is unavailable right now." };
  await user.click(screen.getByRole("button", { name: "Add to Claude Code" }));
  expect(await waitFor(() => within(outlet!).getByRole("alert"))).toHaveTextContent(
    "Your models: Could not change the model list: This change is unavailable right now.",
  );

  // 503 reports unavailable without raw server text.
  status = 503;
  payload = { detail: "Internal error" };
  await user.click(screen.getByRole("checkbox", { name: "low" }));
  await user.click(screen.getByRole("button", { name: "Add to Claude Code" }));
  expect(await waitFor(() => within(outlet!).getByRole("alert"))).toHaveTextContent(
    "Your models: Could not change the model list: Refinement is unavailable. Try again later.",
  );

  // Switching CLI clears draft text/checked efforts and hides the prior CLI's refusal.

  rerender(
    <LoopSettingsAlerts.Provider value={outlet}>
      <YourModelsRow
        workflowId={WF}
        userId={USER}
        cli="codex"
        cliLabel="Codex"
        models={BUILTIN_CODEX_MODELS}
        efforts={["low", "medium", "high", "xhigh", "max", "ultra", "persistent"]}
        serviceOn
      />
    </LoopSettingsAlerts.Provider>,
  );
  expect(screen.getByRole("textbox", { name: "Custom model name" })).toHaveValue("");
  expect(screen.getByRole("checkbox", { name: "low" })).not.toBeChecked();
  expect(within(outlet!).queryByRole("alert")).toBeNull();
  expect(screen.getByRole("button", { name: "Add to Codex" })).toBeEnabled();
});

it("forwards 401/403/404 to onAccessLost and suppresses writes and invalidations when inactive or retired", async () => {
  const user = userEvent.setup();
  for (const status of [401, 403, 404] as const) {
    stubModels(() => new Response(JSON.stringify({ detail: "Refused." }), { status }));
    const onAccessLost = vi.fn();
    const view = renderRow({ onAccessLost });
    await user.type(screen.getByRole("textbox", { name: "Custom model name" }), "m1");
    await user.click(screen.getByRole("button", { name: "Add to Claude Code" }));
    await waitFor(() => expect(onAccessLost).toHaveBeenCalledWith(status));
    expect(screen.queryByRole("alert")).toBeNull();
    view.unmount();
  }

  const blockedCalls = stubModels(() => new Response(JSON.stringify(settingsDoc())));
  const inactiveView = renderRow({ canKeepWriting: () => false });
  await user.type(screen.getByRole("textbox", { name: "Custom model name" }), "m2");
  await user.click(screen.getByRole("button", { name: "Add to Claude Code" }));
  expect(blockedCalls).toEqual([]);
  inactiveView.unmount();

  let release = () => {};
  stubModels(
    () =>
      new Promise<Response>((resolve) => {
        release = () => resolve(new Response(JSON.stringify(settingsDoc())));
      }),
  );
  let capturedInvalidate: ReturnType<typeof vi.spyOn> | null = null;
  /** Capture the active viewer's QueryClient before an identity switch retires it. */
  function Probe() {
    const client = useQueryClient();
    if (!capturedInvalidate) capturedInvalidate = vi.spyOn(client, "invalidateQueries");
    return (
      <YourModelsRow
        workflowId={WF}
        userId={USER}
        cli="claude"
        cliLabel="Claude Code"
        models={BUILTIN_CLAUDE_MODELS}
        efforts={["low", "high"]}
        serviceOn
      />
    );
  }
  render(
    <IdentityProvider>
      <ViewerQueryClient>
        <Probe />
      </ViewerQueryClient>
    </IdentityProvider>,
  );
  await user.type(screen.getByRole("textbox", { name: "Custom model name" }), "m3");
  await user.click(screen.getByRole("button", { name: "Add to Claude Code" }));
  // Switch viewer under ViewerQueryClient to retire the original QueryClient while POST is held.
  await act(async () => {
    identityStore.setIdentity(identityStore.PRESETS.admin);
  });
  await act(async () => release());
  expect(capturedInvalidate).not.toHaveBeenCalled();
});

it("renders read-only with zero writes before switch-on and handles legacy payloads without added flags", async () => {
  const user = userEvent.setup();
  const calls = stubModels(() => new Response(JSON.stringify(settingsDoc())));
  const withAdded = cliRaw({
    claude: [...BUILTIN_CLAUDE_MODELS, { value: "legacy-added", efforts: ["high"], added: true }],
  });
  const offView = renderRow({ serviceOn: false, cliRecord: cliSettingOf(settingsDoc({ cli: withAdded })) });

  const input = screen.getByRole("textbox", { name: "Custom model name" });
  const add = screen.getByRole("button", { name: "Add to Claude Code" });
  const remove = screen.getByRole("button", { name: "Take legacy-added off Claude Code's list" });
  expect(input).toHaveAttribute("readonly");
  expect(input).toHaveAttribute("title", "Refinement is not switched on yet");
  expect(add).toBeDisabled();
  expect(add).toHaveAttribute("title", "Refinement is not switched on yet");
  expect(remove).toBeDisabled();
  expect(remove).toHaveAttribute("title", "Refinement is not switched on yet");
  for (const box of screen.getAllByRole("checkbox")) expect(box).toBeDisabled();
  await user.type(input, "should-not-write");
  expect(input).toHaveValue("");
  expect(calls).toEqual([]);
  offView.unmount();

  // Legacy payload omitting added, instead and setting_efforts shows zero chips and no errors.
  const legacyDoc = settingsDoc({ includeEfforts: false });
  const legacyCli = cliSettingOf(legacyDoc);
  renderRow({ cliRecord: legacyCli, efforts: effortChoicesOf(legacyCli, parseRefinementSettings(legacyDoc).efforts) });
  expect(screen.queryByRole("button", { name: /^Take / })).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.getByRole("checkbox", { name: "persistent" })).toBeInTheDocument();
});
