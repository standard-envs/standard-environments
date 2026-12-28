import { chooseModel } from "@/components/loop-model-combobox.test-support";
import { QueryClient, useQueryClient } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { LoopSettingsCard } from "@/components/loop-settings";
import { LoopSettingsAlerts } from "@/components/loop-settings-alert";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  parseRefinementSettings,
  refinementKeys,
  type RefinementSetting,
  type RefinementSettings,
  type SettingModel,
} from "@/data/refinement-client";
import type { TraceFolderDetail } from "@/data/traces-client";
import { announceAccountChange } from "@/lib/early-mint";
import { IdentityProvider } from "@/lib/identity";
import * as identityStore from "@/lib/identity-store";
import { LiveEventsProvider } from "@/lib/live-events";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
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

it("keeps CLI efforts for another addition when a custom model shadows the only Antigravity built-in", async () => {
  const calls = stubModels(() => new Response(JSON.stringify(settingsDoc())));
  renderRow({ cli: "agy", cliLabel: "Antigravity", models: [{ value: "gemini-4-neon", efforts: ["low"], added: true }] });
  expect(screen.queryAllByRole("checkbox").map((box) => (box as HTMLInputElement).value)).toEqual(["low", "medium", "high", "xhigh"]);
  fireEvent.change(screen.getByRole("textbox", { name: "Custom model name" }), { target: { value: "gemini-extra" } });
  fireEvent.click(screen.getByRole("checkbox", { name: "xhigh" }));
  fireEvent.click(screen.getByRole("button", { name: "Add to Antigravity" }));
  await waitFor(() => expect(calls[0]?.body).toEqual({ cli: "agy", model: "gemini-extra", efforts: ["xhigh"] }));
});

it("adds models with engine-ordered efforts (or none for agy) and omits lane and remove", async () => {
  const user = userEvent.setup();
  const calls = stubModels(() => new Response(JSON.stringify(settingsDoc())));
  const { client, rerender } = renderRow({
    efforts: ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"],
  });
  const invalidate = vi.spyOn(client, "invalidateQueries");

  await user.type(screen.getByRole("textbox", { name: "Custom model name" }), "my-claude");
  expect(screen.queryByRole("checkbox", { name: "persistent" })).toBeNull();
  expect(screen.queryByRole("checkbox", { name: "ultra" })).toBeNull();
  await user.click(screen.getByRole("checkbox", { name: "max" }));
  await user.click(screen.getByRole("checkbox", { name: "low" }));
  await user.click(screen.getByRole("button", { name: "Add to Claude Code" }));

  await waitFor(() =>
    expect(calls).toEqual([
      { path: MODELS_PATH, method: "POST", body: { cli: "claude", model: "my-claude", efforts: ["low", "max"] } },
    ]),
  );
  expect(calls[0].body).not.toHaveProperty("lane");
  expect(calls[0].body).not.toHaveProperty("remove");
  await waitFor(() => expect(screen.getByRole("textbox", { name: "Custom model name" })).toHaveValue(""));
  expect(screen.getByRole("checkbox", { name: "low" })).not.toBeChecked();
  expect(screen.getByRole("checkbox", { name: "max" })).not.toBeChecked();
  expect(invalidate).toHaveBeenCalledWith({ queryKey: refinementKeys.settings(USER, WF) });

  // Adding with no efforts checked on agy (model name carries its effort inline) sends [].
  rerender(
    <LoopSettingsAlerts.Provider value={null}>
      <YourModelsRow
        workflowId={WF}
        userId={USER}
        cli="agy"
        cliLabel="Antigravity (agy)"
        models={BUILTIN_AGY_MODELS}
        efforts={["low", "medium", "high", "xhigh"]}
        serviceOn
      />
    </LoopSettingsAlerts.Provider>,
  );
  await user.type(screen.getByRole("textbox", { name: "Custom model name" }), "gemini-4-carbon");
  await user.click(screen.getByRole("button", { name: "Add to Antigravity (agy)" }));
  await waitFor(() =>
    expect(calls.at(-1)?.body).toEqual({ cli: "agy", model: "gemini-4-carbon", efforts: [] }),
  );
});

it("preserves a draft edited while an earlier add POST is still pending", async () => {
  const user = userEvent.setup();
  let resolveFirst!: (response: Response) => void;
  let attempt = 0;
  const calls = stubModels(() => {
    attempt += 1;
    if (attempt === 1) {
      return new Promise<Response>((resolve) => {
        resolveFirst = resolve;
      });
    }
    return new Response(JSON.stringify(settingsDoc()));
  });
  const { client } = renderRow({ efforts: ["low", "high"] });
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const input = screen.getByRole("textbox", { name: "Custom model name" });

  await user.type(input, "first-model");
  await user.click(screen.getByRole("checkbox", { name: "low" }));
  await user.click(screen.getByRole("button", { name: "Add to Claude Code" }));
  await waitFor(() => expect(calls).toHaveLength(1));

  await user.clear(input);
  await user.type(input, "second-model");
  resolveFirst(new Response(JSON.stringify(settingsDoc())));

  await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: refinementKeys.settings(USER, WF) }));
  expect(input).toHaveValue("second-model");
  expect(screen.getByRole("checkbox", { name: "low" })).toBeChecked();

  await user.click(screen.getByRole("button", { name: "Add to Claude Code" }));
  await waitFor(() =>
    expect(calls).toEqual([
      { path: MODELS_PATH, method: "POST", body: { cli: "claude", model: "first-model", efforts: ["low"] } },
      { path: MODELS_PATH, method: "POST", body: { cli: "claude", model: "second-model", efforts: ["low"] } },
    ]),
  );
  await waitFor(() => expect(input).toHaveValue(""));
  expect(screen.getByRole("checkbox", { name: "low" })).not.toBeChecked();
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
  expect(alert).toHaveTextContent("Custom models: Could not change the model list: Claude-opus-5-5 is already in the list.");
  expect(input).toHaveValue("claude-opus-5-5");

  // Editing input resets the refusal.
  await user.type(input, "-x");
  expect(within(outlet!).queryByRole("alert")).toBeNull();

  // 409 carries the service's sentence.
  status = 409;
  payload = { detail: "This change is unavailable right now." };
  await user.click(screen.getByRole("button", { name: "Add to Claude Code" }));
  expect(await waitFor(() => within(outlet!).getByRole("alert"))).toHaveTextContent(
    "Custom models: Could not change the model list: This change is unavailable right now.",
  );

  // 503 reports unavailable without raw server text.
  status = 503;
  payload = { detail: "Internal error" };
  await user.click(screen.getByRole("checkbox", { name: "low" }));
  await user.click(screen.getByRole("button", { name: "Add to Claude Code" }));
  expect(await waitFor(() => within(outlet!).getByRole("alert"))).toHaveTextContent(
    "Custom models: Could not change the model list: Refinement is unavailable. Try again later.",
  );

  // Switching CLI clears draft text/checked efforts and hides the prior CLI's refusal, even if switched back.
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

  rerender(
    <LoopSettingsAlerts.Provider value={outlet}>
      <YourModelsRow
        workflowId={WF}
        userId={USER}
        cli="claude"
        cliLabel="Claude Code"
        models={BUILTIN_CLAUDE_MODELS}
        efforts={["low", "medium", "high", "xhigh", "max", "ultra", "persistent"]}
        serviceOn
      />
    </LoopSettingsAlerts.Provider>,
  );
  expect(screen.getByRole("textbox", { name: "Custom model name" })).toHaveValue("");
  expect(screen.getByRole("checkbox", { name: "low" })).not.toBeChecked();
  expect(within(outlet!).queryByRole("alert")).toBeNull();
  expect(screen.getByRole("button", { name: "Add to Claude Code" })).toBeEnabled();
});

it("forwards 401/403/404 to onAccessLost and suppresses writes and invalidations when inactive or retired", async () => {
  const user = userEvent.setup();
  for (const status of [401, 403, 404] as const) {
    stubModels(() => new Response(JSON.stringify({ detail: "Refused." }), { status }));
    const onAccessLost = vi.fn();
    const view = renderRow({ onAccessLost });
    await user.type(screen.getByRole("textbox", { name: "Custom model name" }), "m1");
    await user.click(screen.getByRole("button", { name: "Add to Claude Code" }));
    await waitFor(() => expect(onAccessLost).toHaveBeenCalledWith(expect.any(DatasetRequestError)));
    expect((onAccessLost.mock.calls[0]?.[0] as DatasetRequestError).status).toBe(status);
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

  expect(screen.queryByRole("textbox", { name: "Custom model name" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Add to Claude Code" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Take legacy-added off Claude Code's list" })).toBeNull();
  expect(screen.queryAllByRole("checkbox")).toEqual([]);
  expect(calls).toEqual([]);
  offView.unmount();

  // Legacy payload omitting added, instead and setting_efforts shows zero chips and no errors.
  const legacyDoc = settingsDoc({ includeEfforts: false });
  const legacyCli = cliSettingOf(legacyDoc);
  renderRow({ cliRecord: legacyCli, efforts: effortChoicesOf(legacyCli, parseRefinementSettings(legacyDoc).efforts) });
  expect(screen.queryByRole("button", { name: /^Take / })).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
  await user.click(screen.getByText("Custom models"));
  expect(screen.queryByRole("checkbox", { name: "persistent" })).toBeNull();
  expect(screen.getByRole("checkbox", { name: "max" })).toBeVisible();
});

const SETTINGS_PATH = `/refinement/workflows/${WF}/settings`;
const MODELS_NOTICE = `refinement_models:${USER}`;

/** Build one folder detail record for mounted LoopSettingsCard integration tests. */
function cardFolder(over: Partial<TraceFolderDetail> = {}): TraceFolderDetail {
  return {
    folder_id: WF,
    owner_id: USER,
    name: "Shop workflow",
    created_at: "2026-12-25T10:00:00Z",
    groups: [],
    refinement: { repository: null },
    ...over,
  };
}

/** Build workflow and optional lane settings rows matching MODEL-REPLAY (with optional app redaction). */
function cardDoc(opts: {
  claudeModels?: SettingModel[];
  codexModels?: SettingModel[];
  wfCli?: string;
  wfModel?: string;
  wfInstead?: string | null;
  wfEffort?: string;
  lane?: string;
  overrideLane?: boolean;
  owner?: boolean;
  settingEfforts?: { value: string }[];
  notesText?: string;
} = {}): RawSettingsDoc {
  const owner = opts.owner ?? true;
  const rawChoices = [
    { value: "claude", label: "Claude Code", models: opts.claudeModels ?? BUILTIN_CLAUDE_MODELS },
    { value: "codex", label: "Codex", models: opts.codexModels ?? BUILTIN_CODEX_MODELS },
    { value: "agy", label: "Antigravity (agy)", models: BUILTIN_AGY_MODELS },
  ];
  const choices = owner ? rawChoices : rawChoices.map(({ value, label }) => ({ value, label }));
  const makeRows = (scope: string | null, overrides?: { cli: string; model: string; effort: string; instead?: string | null; from: string }): RawSetting[] => {
    const cliVal = overrides?.cli ?? opts.wfCli ?? "claude";
    const modelVal = overrides?.model ?? opts.wfModel ?? "claude-opus-5-5";
    const effortVal = overrides?.effort ?? opts.wfEffort ?? "high";
    const insteadVal = overrides ? overrides.instead : opts.wfInstead;
    const from = overrides?.from ?? "workflow";
    return [
      { workflow: WF, lane: scope, name: "cli", type: "choice", label: "Agent CLI", help: "What each round runs on.", placeholder: null, choices, value: cliVal, set: true, inherited_from: from, withheld: null },
      { workflow: WF, lane: scope, name: "model", type: "model", label: "Model", help: "The model.", placeholder: null, choices: null, value: modelVal, set: true, inherited_from: from, withheld: null, ...(insteadVal ? { instead: insteadVal } : {}) },
      { workflow: WF, lane: scope, name: "effort", type: "effort", label: "Effort", help: "The effort.", placeholder: null, choices: null, value: effortVal, set: Boolean(effortVal), inherited_from: from, withheld: null },
      { workflow: WF, lane: scope, name: "notes", type: "long_text", label: "Notes", help: "Extra context.", placeholder: null, choices: null, value: null, set: Boolean(opts.notesText), inherited_from: from, withheld: null },
    ];
  };
  const laneRows = opts.lane
    ? makeRows(
        opts.lane,
        opts.overrideLane
          ? { cli: "codex", model: "gpt-6.2-sol", effort: "medium", from: "lane" }
          : { cli: opts.wfCli ?? "claude", model: opts.wfModel ?? "claude-opus-5-5", effort: opts.wfEffort ?? "high", instead: opts.wfInstead, from: "workflow" },
      )
    : [];
  const doc: RawSettingsDoc = {
    format: 1,
    settings: [...makeRows(null), ...laneRows],
    setting_texts: opts.notesText ? [{ workflow: WF, lane: null, field: "notes", value: opts.notesText }] : [],
    ...(owner ? { setting_defaults: [{ field: "brief", value: "Synthetic default brief." }] } : {}),
  };
  if (owner) {
    doc.setting_efforts =
      opts.settingEfforts ??
      ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"].map((value) => ({ value }));
  }
  return doc;
}

/** Stub settings, POST /models, credentials, and database endpoints for mounted card tests. */
function stubCardService(
  getDoc: (lane: string | null) => RawSettingsDoc,
  onModelPost?: (body: Record<string, unknown>) => Response | Promise<Response>,
) {
  const reads: string[] = [];
  const modelPosts: Record<string, unknown>[] = [];
  const settingPosts: { field: string; body: Record<string, unknown> }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const path = url.pathname.replace(/^.*?(\/refinement\/)/, "$1");
      if (path === MODELS_PATH && init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as Record<string, unknown>;
        modelPosts.push(body);
        return onModelPost ? onModelPost(body) : Response.json(getDoc(null));
      }
      if (path === SETTINGS_PATH && (!init?.method || init.method === "GET")) {
        const lane = url.searchParams.get("lane");
        reads.push(lane ?? "");
        return Response.json(getDoc(lane));
      }
      if (path.startsWith(`${SETTINGS_PATH}/`) && init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as Record<string, unknown>;
        settingPosts.push({ field: path.slice(SETTINGS_PATH.length + 1), body });
        return Response.json(getDoc(typeof body.lane === "string" ? body.lane : null));
      }
      if (url.pathname.endsWith("/database")) return Response.json({ is_set: false, connections: [] });
      if (url.pathname.endsWith("/credentials")) return Response.json({ clis: [], choices: [], picks: [] });
      throw new Error(`unexpected fetch ${init?.method ?? "GET"} ${url.pathname}${url.search}`);
    }),
  );
  return { reads, modelPosts, settingPosts };
}

/** Create a QueryClient matching the app's staleTime and no-retry defaults. */
function freshClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
}

it("places Custom models right after Effort on owner workflow cards, hides it on lanes and shared reads, and preserves empty setting_efforts", async () => {
  const withAdded = [...BUILTIN_CLAUDE_MODELS, { value: "custom-claude-only", efforts: ["low", "high"], added: true }];
  const service = stubCardService((lane) => cardDoc({ claudeModels: withAdded, lane: lane ?? undefined, settingEfforts: [] }));
  const client = freshClient();
  const { Wrapper } = liveWrapper(client);

  const wfView = render(<LoopSettingsCard folder={cardFolder()} userId={USER} />, { wrapper: Wrapper });
  const yours = await screen.findByRole("group", { name: "Custom models" });
  const effort = screen.getByRole("group", { name: "Effort" });
  expect(effort.nextElementSibling).toBe(yours);
  expect(within(yours).queryAllByRole("checkbox")).toEqual([]);
  expect(within(yours).getByRole("button", { name: "Take custom-claude-only off Claude Code's list" })).toBeInTheDocument();
  await userEvent.setup().type(within(yours).getByRole("textbox", { name: "Custom model name" }), "no-effort-model");
  await userEvent.setup().click(within(yours).getByRole("button", { name: "Add to Claude Code" }));
  await waitFor(() =>
    expect(service.modelPosts).toEqual([{ cli: "claude", model: "no-effort-model", efforts: [] }]),
  );
  wfView.unmount();

  const laneView = render(<LoopSettingsCard folder={cardFolder()} userId={USER} lane="inherit-lane" />, { wrapper: Wrapper });
  await screen.findByRole("button", { name: /^Model:/ });
  expect(screen.queryByRole("group", { name: "Custom models" })).toBeNull();
  laneView.unmount();

  const sharedService = stubCardService((lane) => cardDoc({ owner: false, claudeModels: withAdded, lane: lane ?? undefined }));
  const sharedView = render(
    <LoopSettingsCard folder={cardFolder({ owner_id: "other-owner" })} userId={USER} />,
    { wrapper: liveWrapper(freshClient()).Wrapper },
  );
  await screen.findByRole("group", { name: "Model" });
  expect(screen.queryByRole("group", { name: "Custom models" })).toBeNull();
  expect(screen.queryByRole("button", { name: /^Take / })).toBeNull();
  expect(sharedService.modelPosts).toEqual([]);
  expect(sharedService.settingPosts).toEqual([]);
  sharedView.unmount();

  const sharedLaneView = render(
    <LoopSettingsCard folder={cardFolder({ owner_id: "other-owner" })} userId={USER} lane="inherit-lane" />,
    { wrapper: liveWrapper(freshClient()).Wrapper },
  );
  await screen.findByRole("group", { name: "Model" });
  expect(screen.queryByRole("group", { name: "Custom models" })).toBeNull();
  expect(sharedService.modelPosts).toEqual([]);
  expect(sharedService.settingPosts).toEqual([]);
  sharedLaneView.unmount();
});

it("handles MODEL-REPLAY Case A unique removal across workflow, inherit-lane and override-lane with workflow-only POST reply", async () => {
  let removed = false;
  const service = stubCardService(
    (lane) =>
      cardDoc({
        claudeModels: removed
          ? BUILTIN_CLAUDE_MODELS
          : [...BUILTIN_CLAUDE_MODELS, { value: "custom-claude-only", efforts: ["low", "high"], added: true }],
        wfModel: "custom-claude-only",
        wfEffort: "high",
        lane: lane ?? undefined,
        overrideLane: lane === "override-lane",
      }),
    () => {
      removed = true;
      return Response.json(
        cardDoc({ claudeModels: BUILTIN_CLAUDE_MODELS, wfModel: "custom-claude-only", wfEffort: "high" }),
      );
    },
  );
  const { Wrapper } = liveWrapper(freshClient());
  render(
    <>
      <div data-testid="wf"><LoopSettingsCard folder={cardFolder()} userId={USER} /></div>
      <div data-testid="inherit"><LoopSettingsCard folder={cardFolder()} userId={USER} lane="inherit-lane" /></div>
      <div data-testid="override"><LoopSettingsCard folder={cardFolder()} userId={USER} lane="override-lane" /></div>
    </>,
    { wrapper: Wrapper },
  );

  const wf = within(screen.getByTestId("wf"));
  const inherit = within(screen.getByTestId("inherit"));
  const override = within(screen.getByTestId("override"));
  const removeBtn = await wf.findByRole("button", { name: "Take custom-claude-only off Claude Code's list" });
  await inherit.findByRole("button", { name: /^Model:/ });
  await override.findByRole("button", { name: /^Model:/ });
  const readsBefore = service.reads.length;

  await userEvent.setup().click(removeBtn);
  await waitFor(() =>
    expect(wf.queryByRole("button", { name: "Take custom-claude-only off Claude Code's list" })).toBeNull(),
  );
  await waitFor(() => expect(service.reads.length).toBeGreaterThanOrEqual(readsBefore + 3));
  expect(service.modelPosts).toEqual([{ cli: "claude", model: "custom-claude-only", remove: true }]);
  expect(service.settingPosts).toEqual([]);
  expect(wf.getByRole("button", { name: /^Model:/ })).toHaveTextContent("custom-claude-only");
  expect(wf.getByRole("combobox", { name: "Effort" })).toHaveValue("high");
  expect(inherit.getByRole("button", { name: /^Model:/ })).toHaveTextContent("Same as Shop workflow: custom-claude-only");
  expect(inherit.getByRole("button", { name: "Model: Same as Shop workflow: custom-claude-only" })).toBeInTheDocument();
  expect(override.getByRole("button", { name: /^Model:/ })).toHaveTextContent("gpt-6.2-sol");
  expect(override.getByRole("combobox", { name: "Effort" })).toHaveValue("medium");
});

it("handles MODEL-REPLAY Case B cross-CLI removal without writes while mounted and repairs on reopen", async () => {
  let removed = false;
  const shared = { value: "shared-model", efforts: ["low", "medium"], added: true };
  const codexShared = { value: "shared-model", efforts: ["high", "xhigh"], added: true };
  const docFor = (lane: string | null) =>
    cardDoc({
      claudeModels: removed ? BUILTIN_CLAUDE_MODELS : [...BUILTIN_CLAUDE_MODELS, shared],
      codexModels: [...BUILTIN_CODEX_MODELS, codexShared],
      wfModel: "shared-model",
      wfInstead: removed ? "claude-opus-5-5" : null,
      wfEffort: "medium",
      lane: lane ?? undefined,
      overrideLane: lane === "override-lane",
    });
  const service = stubCardService(docFor, () => {
    removed = true;
    return Response.json(docFor(null));
  });
  const client = freshClient();
  const { Wrapper } = liveWrapper(client);
  const mounted = render(
    <>
      <div data-testid="wf"><LoopSettingsCard folder={cardFolder()} userId={USER} /></div>
      <div data-testid="inherit"><LoopSettingsCard folder={cardFolder()} userId={USER} lane="inherit-lane" /></div>
      <div data-testid="override"><LoopSettingsCard folder={cardFolder()} userId={USER} lane="override-lane" /></div>
    </>,
    { wrapper: Wrapper },
  );

  const wf = within(screen.getByTestId("wf"));
  const inherit = within(screen.getByTestId("inherit"));
  const override = within(screen.getByTestId("override"));
  const removeBtn = await wf.findByRole("button", { name: "Take shared-model off Claude Code's list" });
  await inherit.findByRole("button", { name: /^Model:/ });
  await override.findByRole("button", { name: /^Model:/ });

  await userEvent.setup().click(removeBtn);
  await waitFor(() =>
    expect(wf.queryByRole("button", { name: "Take shared-model off Claude Code's list" })).toBeNull(),
  );
  await waitFor(() =>
    expect(inherit.getByRole("button", { name: "Model: Same as Shop workflow: claude-opus-5-5" })).toBeInTheDocument(),
  );
  expect(wf.getByRole("button", { name: /^Model:/ })).toHaveTextContent("shared-model");
  expect(wf.getByRole("combobox", { name: "Effort" })).toHaveValue("medium");
  expect(override.getByRole("button", { name: /^Model:/ })).toHaveTextContent("gpt-6.2-sol");
  expect(service.settingPosts).toEqual([]);
  mounted.unmount();

  render(<LoopSettingsCard folder={cardFolder()} userId={USER} />, { wrapper: Wrapper });
  await waitFor(() =>
    expect(service.settingPosts).toEqual([{ field: "model", body: { value: "claude-opus-5-5" } }]),
  );
});

it("latches 403 from POST /models through refuseSettings, drops queued debounced saves, and renders pre-switch-on read-only", async () => {
  const user = userEvent.setup();
  const service = stubCardService(
    () => cardDoc(),
    () => Response.json({ detail: "Forbidden." }, { status: 403 }),
  );
  const view = render(<LoopSettingsCard folder={cardFolder()} userId={USER} />, { wrapper: liveWrapper(freshClient()).Wrapper });
  const input = await screen.findByRole("textbox", { name: "Custom model name" });
  const notes = screen.getByRole("textbox", { name: "Notes" });

  await user.type(input, "blocked");
  vi.useFakeTimers();
  try {
    fireEvent.change(notes, { target: { value: "unsaved note" } });
    fireEvent.click(screen.getByRole("button", { name: "Add to Claude Code" }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("You don't have access to these settings.");
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByRole("group", { name: "Custom models" })).toBeNull();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(service.settingPosts).toEqual([]);
  } finally {
    vi.useRealTimers();
  }
  view.unmount();

  const offService = stubCardService(() => cardDoc());
  render(<LoopSettingsCard folder={cardFolder({ refinement: undefined })} userId={USER} />, { wrapper: liveWrapper(freshClient()).Wrapper });
  expect(screen.queryByRole("group", { name: "Custom models" })).toBeNull();
  expect(offService.reads).toEqual([]);
  expect(offService.modelPosts).toEqual([]);
  expect(offService.settingPosts).toEqual([]);
});

it("resets Custom models draft and error on Agent CLI switch and refreshes workflow and lane scopes on refinement_models notice", async () => {
  const user = userEvent.setup();
  const reads: string[] = [];
  let added = false;
  let currentCli = "claude";
  // Echo updated CLI/model on settings POST so the mounted selects reflect the switch.
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const path = url.pathname.replace(/^.*?(\/refinement\/)/, "$1");
      if (path === MODELS_PATH && init?.method === "POST") {
        return Response.json({ detail: "Name the model as its CLI takes it." }, { status: 422 });
      }
      if (path === SETTINGS_PATH && (!init?.method || init.method === "GET")) {
        const lane = url.searchParams.get("lane");
        reads.push(lane ?? "");
        return Response.json(
          cardDoc({
            wfCli: currentCli,
            wfModel: currentCli === "codex" ? "gpt-6.3-astra" : "claude-opus-5-5",
            claudeModels: added
              ? [...BUILTIN_CLAUDE_MODELS, { value: "remote-added", efforts: ["high"], added: true }]
              : BUILTIN_CLAUDE_MODELS,
            lane: lane ?? undefined,
            notesText: "saved note",
          }),
        );
      }
      if (path.startsWith(`${SETTINGS_PATH}/`) && init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { value: string };
        if (path.endsWith("/cli")) currentCli = body.value;
        return Response.json(
          cardDoc({
            wfCli: currentCli,
            wfModel: currentCli === "codex" ? "gpt-6.3-astra" : "claude-opus-5-5",
            lane: undefined,
            notesText: "saved note",
          }),
        );
      }
      if (url.pathname.endsWith("/database")) return Response.json({ is_set: false, connections: [] });
      if (url.pathname.endsWith("/credentials")) return Response.json({ clis: [], choices: [], picks: [] });
      throw new Error(`unexpected fetch ${url.pathname}`);
    }),
  );

  render(
    <>
      <div data-testid="wf"><LoopSettingsCard folder={cardFolder()} userId={USER} /></div>
      <div data-testid="lane"><LoopSettingsCard folder={cardFolder()} userId={USER} lane="inherit-lane" /></div>
    </>,
    { wrapper: liveWrapper(freshClient()).Wrapper },
  );
  const wf = within(screen.getByTestId("wf"));
  const input = await wf.findByRole("textbox", { name: "Custom model name" });
  const notes = wf.getByRole("textbox", { name: "Notes" });
  fireEvent.change(notes, { target: { value: "draft kept across notice" } });

  await user.type(input, "bad model!");
  await user.click(wf.getByRole("checkbox", { name: "low" }));
  await user.click(wf.getByRole("button", { name: "Add to Claude Code" }));
  expect(await wf.findByRole("alert")).toHaveTextContent("Name the model as its CLI takes it.");

  const cliSelect = wf.getByRole("combobox", { name: "Agent CLI" });
  await user.selectOptions(cliSelect, "codex");
  await waitFor(() => expect(wf.getByRole("button", { name: "Add to Codex" })).toBeInTheDocument());
  expect(input).toHaveValue("");
  expect(wf.getByRole("checkbox", { name: "low" })).not.toBeChecked();
  expect(wf.queryByRole("alert")).toBeNull();

  await user.selectOptions(cliSelect, "claude");
  await waitFor(() => expect(wf.getByRole("button", { name: "Add to Claude Code" })).toBeInTheDocument());
  expect(input).toHaveValue("");
  expect(wf.getByRole("checkbox", { name: "low" })).not.toBeChecked();
  expect(wf.queryByRole("alert")).toBeNull();

  added = true;
  await waitFor(() => expect(streamSubjects()).toContain(MODELS_NOTICE));
  await act(async () => emitChange([MODELS_NOTICE]));
  await wf.findByRole("button", { name: "Take remote-added off Claude Code's list" });
  expect(notes).toHaveValue("draft kept across notice");
  expect(reads.filter((lane) => lane === "inherit-lane").length).toBeGreaterThanOrEqual(2);
});

it("persists a retired-client 403 from POST /models across an unmount-to-remount gap and repeated 503s until a real 200", async () => {
  const user = userEvent.setup();
  let releaseModel!: (response: Response) => void;
  let settingsStatus = 200;
  let settings503Count = 0;

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const path = url.pathname.replace(/^.*?(\/refinement\/)/, "$1");
      if (path === MODELS_PATH && init?.method === "POST") {
        return new Promise<Response>((resolve) => {
          releaseModel = resolve;
        });
      }
      if (path === SETTINGS_PATH && (!init?.method || init.method === "GET")) {
        if (settingsStatus !== 200) {
          settings503Count += 1;
          return Response.json({ detail: "Unavailable" }, { status: settingsStatus });
        }
        return Response.json(cardDoc());
      }
      if (url.pathname.endsWith("/database")) return Response.json({ is_set: false, connections: [] });
      if (url.pathname.endsWith("/credentials")) return Response.json({ clis: [], choices: [], picks: [] });
      throw new Error(`unexpected fetch ${init?.method ?? "GET"} ${url.pathname}`);
    }),
  );

  /** Disable retry delay for settings GET in this test while preserving refusal persistence semantics. */
  function ZeroSettingsRetry() {
    const client = useQueryClient();
    client.setQueryDefaults(refinementKeys.settings(USER, WF), { retry: false });
    return null;
  }

  const tree = (role: "contributor" | "admin", mounted: boolean) => (
    <IdentityProvider initialIdentity={{ userId: USER, displayName: "Owner", role, canReview: role === "admin" }}>
      <ViewerQueryClient>
        <ZeroSettingsRetry />
        <LiveEventsProvider>
          {mounted ? <LoopSettingsCard folder={cardFolder()} userId={USER} /> : <div data-testid="away" />}
        </LiveEventsProvider>
      </ViewerQueryClient>
    </IdentityProvider>
  );

  const view = render(tree("contributor", true));
  const input = await screen.findByRole("textbox", { name: "Custom model name" });
  await user.type(input, "custom-blocked");
  await user.click(screen.getByRole("button", { name: "Add to Claude Code" }));
  await waitFor(() => expect(releaseModel).toBeDefined());

  // Retire client1 (same-user role switch -> new ViewerQueryClient) while leaving view unmounted during the 403 reply.
  view.rerender(tree("admin", false));
  await act(async () => {
    releaseModel(Response.json({ detail: "Forbidden." }, { status: 403 }));
    await Promise.resolve();
  });

  // Remount 1 on client2 while GET /settings returns 503 MUST latch the buffered 403 even before YourModelsRow mounts.
  settingsStatus = 503;
  view.rerender(tree("admin", true));
  expect(await screen.findByText("You don't have access to these settings.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  expect(screen.queryByRole("group", { name: "Custom models" })).toBeNull();

  // Remount 2 on the same client2 while GET /settings still returns 503 MUST stay refused via zero-revocation-gate.
  view.rerender(tree("admin", false));
  view.rerender(tree("admin", true));
  await waitFor(() => expect(settings503Count).toBeGreaterThanOrEqual(1));
  expect(screen.getByText("You don't have access to these settings.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  expect(screen.queryByRole("group", { name: "Custom models" })).toBeNull();

  // Real 200 GET /settings lifts the refusal and restores Custom models.
  settingsStatus = 200;
  view.rerender(tree("admin", false));
  view.rerender(tree("admin", true));
  expect(await screen.findByRole("group", { name: "Custom models" })).toBeInTheDocument();
});

it("cancels an in-flight pre-refusal GET /settings on same-client POST /models 403 and keeps refusal across remount + 503 until 200", async () => {
  const user = userEvent.setup();
  let settingsStatus = 200;
  let holdSecondRead = false;
  let abortedPreRefusal = false;
  let releaseSecondRead: ((response: Response) => void) | undefined;
  let readCount = 0;

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const path = url.pathname.replace(/^.*?(\/refinement\/)/, "$1");
      if (path === MODELS_PATH && init?.method === "POST") {
        return Response.json({ detail: "Forbidden." }, { status: 403 });
      }
      if (path === SETTINGS_PATH && (!init?.method || init.method === "GET")) {
        readCount += 1;
        if (holdSecondRead && readCount === 2) {
          return new Promise<Response>((resolve, reject) => {
            init?.signal?.addEventListener("abort", () => {
              abortedPreRefusal = true;
              reject(new DOMException("Aborted", "AbortError"));
            });
            releaseSecondRead = resolve;
          });
        }
        if (settingsStatus !== 200) return Response.json({ detail: "Unavailable" }, { status: settingsStatus });
        return Response.json(cardDoc());
      }
      if (url.pathname.endsWith("/database")) return Response.json({ is_set: false, connections: [] });
      if (url.pathname.endsWith("/credentials")) return Response.json({ clis: [], choices: [], picks: [] });
      throw new Error(`unexpected fetch ${init?.method ?? "GET"} ${url.pathname}`);
    }),
  );

  const client = freshClient();
  const { Wrapper } = liveWrapper(client);
  const view = render(<LoopSettingsCard folder={cardFolder()} userId={USER} />, { wrapper: Wrapper });
  const input = await screen.findByRole("textbox", { name: "Custom model name" });

  // Start a pre-refusal GET /settings that stays in flight while POST /models returns 403.
  holdSecondRead = true;
  void client.invalidateQueries({ queryKey: refinementKeys.settings(USER, WF) });
  await waitFor(() => expect(releaseSecondRead).toBeDefined());

  await user.type(input, "blocked-same-client");
  await user.click(screen.getByRole("button", { name: "Add to Claude Code" }));

  expect(await screen.findByText("You don't have access to these settings.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  expect(screen.queryByRole("group", { name: "Custom models" })).toBeNull();
  await waitFor(() => expect(abortedPreRefusal).toBe(true));

  // Remount on same client while GET /settings returns 503 stays refused.
  holdSecondRead = false;
  settingsStatus = 503;
  view.unmount();
  const remount1 = render(<LoopSettingsCard folder={cardFolder()} userId={USER} />, { wrapper: Wrapper });
  expect(await screen.findByText("You don't have access to these settings.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  expect(screen.queryByRole("group", { name: "Custom models" })).toBeNull();
  remount1.unmount();

  // Real 200 GET /settings lifts the refusal.
  settingsStatus = 200;
  render(<LoopSettingsCard folder={cardFolder()} userId={USER} />, { wrapper: Wrapper });
  expect(await screen.findByRole("group", { name: "Custom models" })).toBeInTheDocument();
});

it("skips retired-client cancelQueries on 200 commit and reconciles replacement client, while dropping stale outcomes on account change", async () => {
  const user = userEvent.setup();
  let releaseModel!: (response: Response) => void;
  let added = false;
  let retiredCancelCalls = 0;
  const capturedClients: QueryClient[] = [];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const path = url.pathname.replace(/^.*?(\/refinement\/)/, "$1");
      if (path === MODELS_PATH && init?.method === "POST") {
        return new Promise<Response>((resolve) => {
          releaseModel = resolve;
        });
      }
      if (path === SETTINGS_PATH && (!init?.method || init.method === "GET")) {
        return Response.json(
          cardDoc({
            claudeModels: added
              ? [...BUILTIN_CLAUDE_MODELS, { value: "handed-over-model", efforts: ["high"], added: true }]
              : BUILTIN_CLAUDE_MODELS,
          }),
        );
      }
      if (url.pathname.endsWith("/database")) return Response.json({ is_set: false, connections: [] });
      if (url.pathname.endsWith("/credentials")) return Response.json({ clis: [], choices: [], picks: [] });
      throw new Error(`unexpected fetch ${init?.method ?? "GET"} ${url.pathname}`);
    }),
  );

  /** Spy on client1 cancelQueries without strongly retaining retired clients outside this test array. */
  function SpyClient() {
    const client = useQueryClient();
    if (!capturedClients.includes(client)) {
      client.setQueryDefaults(refinementKeys.settings(USER, WF), { retry: false });
      if (capturedClients.length === 0) {
        const origCancel = client.cancelQueries.bind(client);
        client.cancelQueries = (...args) => {
          retiredCancelCalls += 1;
          return origCancel(...args);
        };
      }
      capturedClients.push(client);
    }
    return null;
  }

  const tree = (role: "contributor" | "admin", mounted: boolean) => (
    <IdentityProvider initialIdentity={{ userId: USER, displayName: "Owner", role, canReview: role === "admin" }}>
      <ViewerQueryClient>
        <SpyClient />
        <LiveEventsProvider>
          {mounted ? <LoopSettingsCard folder={cardFolder()} userId={USER} /> : <div data-testid="away" />}
        </LiveEventsProvider>
      </ViewerQueryClient>
    </IdentityProvider>
  );

  const view = render(tree("contributor", true));
  const input = await screen.findByRole("textbox", { name: "Custom model name" });
  await user.type(input, "handed-over-model");
  await user.click(screen.getByRole("button", { name: "Add to Claude Code" }));
  await waitFor(() => expect(releaseModel).toBeDefined());

  // Switch role (retires client1, mounts client2 with pre-commit settings) before POST settles.
  view.rerender(tree("admin", true));
  await screen.findByRole("textbox", { name: "Custom model name" });
  retiredCancelCalls = 0;

  added = true;
  await act(async () => {
    releaseModel(Response.json(cardDoc({ claudeModels: [...BUILTIN_CLAUDE_MODELS, { value: "handed-over-model", efforts: ["high"], added: true }] })));
    await Promise.resolve();
  });

  expect(retiredCancelCalls).toBe(0);
  expect(await screen.findByRole("button", { name: "Take handed-over-model off Claude Code's list" })).toBeInTheDocument();

  // Now verify announceAccountChange clears a buffered 403 across unmount-to-remount gap.
  releaseModel = undefined as unknown as (response: Response) => void;
  await user.click(screen.getByRole("button", { name: "Take handed-over-model off Claude Code's list" }));
  await waitFor(() => expect(releaseModel).toBeDefined());
  view.rerender(tree("contributor", false));
  await act(async () => {
    releaseModel(Response.json({ detail: "Forbidden." }, { status: 403 }));
    await Promise.resolve();
  });
  // Account change fires before remount -> buffered 403 must be dropped!
  await act(async () => {
    announceAccountChange("other-scope");
  });
  view.rerender(tree("contributor", true));
  expect(await screen.findByRole("group", { name: "Custom models" })).toBeInTheDocument();
  expect(screen.queryByText("You don't have access to these settings.")).toBeNull();
});

it("serializes overlapping POST /models writes across mounted controls, clears saving state, and reconciles earlier commits on later 422", async () => {
  const user = userEvent.setup();
  const resolvers: Array<(response: Response) => void> = [];
  const posts: Record<string, unknown>[] = [];
  let addedA = false;

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const path = url.pathname.replace(/^.*?(\/refinement\/)/, "$1");
      if (path === MODELS_PATH && init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as Record<string, unknown>;
        posts.push(body);
        return new Promise<Response>((resolve) => {
          resolvers.push(resolve);
        });
      }
      if (path === SETTINGS_PATH && (!init?.method || init.method === "GET")) {
        return Response.json(
          cardDoc({
            claudeModels: addedA
              ? [...BUILTIN_CLAUDE_MODELS, { value: "model-a", efforts: ["low"], added: true }]
              : BUILTIN_CLAUDE_MODELS,
          }),
        );
      }
      if (url.pathname.endsWith("/database")) return Response.json({ is_set: false, connections: [] });
      if (url.pathname.endsWith("/credentials")) return Response.json({ clis: [], choices: [], picks: [] });
      throw new Error(`unexpected fetch ${init?.method ?? "GET"} ${url.pathname}`);
    }),
  );

  const client = freshClient();
  const { Wrapper } = liveWrapper(client);
  render(
    <>
      <div data-testid="card-a"><LoopSettingsCard folder={cardFolder()} userId={USER} /></div>
      <div data-testid="card-b"><LoopSettingsCard folder={cardFolder()} userId={USER} /></div>
    </>,
    { wrapper: Wrapper },
  );

  const cardA = within(screen.getByTestId("card-a"));
  const cardB = within(screen.getByTestId("card-b"));
  await user.type(await cardA.findByRole("textbox", { name: "Custom model name" }), "model-a");
  await user.click(cardA.getByRole("button", { name: "Add to Claude Code" }));
  await waitFor(() => expect(posts).toHaveLength(1));
  expect(cardA.getByRole("button", { name: "Add to Claude Code" })).toBeDisabled();

  await user.type(cardB.getByRole("textbox", { name: "Custom model name" }), "bad-model!");
  await user.click(cardB.getByRole("button", { name: "Add to Claude Code" }));
  expect(cardB.getByRole("button", { name: "Add to Claude Code" })).toBeDisabled();
  // Queued second POST does not fire until the first settles.
  expect(posts).toHaveLength(1);

  addedA = true;
  await act(async () => {
    resolvers.shift()?.(Response.json(cardDoc({ claudeModels: [...BUILTIN_CLAUDE_MODELS, { value: "model-a", efforts: ["low"], added: true }] })));
  });
  await waitFor(() => expect(posts).toHaveLength(2));
  // First control's saving state clears even while second write is still pending.
  await waitFor(() => expect(cardA.getByRole("button", { name: "Add to Claude Code" })).toBeEnabled());

  // Second write fails with 422 -> shows inline error on B AND still reconciles A's committed model!
  await act(async () => {
    resolvers.shift()?.(Response.json({ detail: "Name the model as its CLI takes it." }, { status: 422 }));
  });
  expect(await cardB.findByRole("alert")).toHaveTextContent("Name the model as its CLI takes it.");
  expect(await cardA.findByRole("button", { name: "Take model-a off Claude Code's list" })).toBeInTheDocument();

  // Earlier 403 prevents queued second POST /models from firing at all.
  const postsBefore403 = posts.length;
  await user.click(cardA.getByRole("button", { name: "Take model-a off Claude Code's list" }));
  await waitFor(() => expect(posts).toHaveLength(postsBefore403 + 1));
  await user.click(cardB.getByRole("button", { name: "Take model-a off Claude Code's list" }));
  await act(async () => {
    resolvers.shift()?.(Response.json({ detail: "Forbidden." }, { status: 403 }));
  });
  await waitFor(() => expect(cardA.getByText("You don't have access to these settings.")).toBeInTheDocument());
  expect(posts).toHaveLength(postsBefore403 + 1);
});

it("keeps stored model and replacement effort options on refused Case B opening repair without auto-retry and allows explicit recovery", async () => {
  const codexShared = { value: "shared-model", efforts: ["low"], added: true };
  let refuseFirstRepair = true;
  let savedModel = "shared-model";
  const settingPosts: { field: string; body: Record<string, unknown> }[] = [];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const path = url.pathname.replace(/^.*?(\/refinement\/)/, "$1");
      if (path === SETTINGS_PATH && (!init?.method || init.method === "GET")) {
        return Response.json(
          cardDoc({
            claudeModels: [
              { value: "claude-opus-5-5", efforts: ["high", "max"] },
              { value: "claude-sonnet-5-5", efforts: ["low", "medium"] },
            ],
            codexModels: [...BUILTIN_CODEX_MODELS, codexShared],
            wfModel: savedModel,
            wfInstead: savedModel === "shared-model" ? "claude-opus-5-5" : null,
            wfEffort: "medium",
          }),
        );
      }
      if (path.startsWith(`${SETTINGS_PATH}/`) && init?.method === "POST") {
        const field = path.slice(SETTINGS_PATH.length + 1);
        const body = JSON.parse(String(init.body)) as Record<string, unknown>;
        settingPosts.push({ field, body });
        if (field === "model" && refuseFirstRepair) {
          refuseFirstRepair = false;
          return Response.json({ detail: "Model repair refused." }, { status: 422 });
        }
        if (field === "model") savedModel = String(body.value);
        return Response.json(
          cardDoc({
            claudeModels: [
              { value: "claude-opus-5-5", efforts: ["high", "max"] },
              { value: "claude-sonnet-5-5", efforts: ["low", "medium"] },
            ],
            codexModels: [...BUILTIN_CODEX_MODELS, codexShared],
            wfModel: savedModel,
            wfInstead: null,
            wfEffort: "medium",
          }),
        );
      }
      if (url.pathname.endsWith("/database")) return Response.json({ is_set: false, connections: [] });
      if (url.pathname.endsWith("/credentials")) return Response.json({ clis: [], choices: [], picks: [] });
      throw new Error(`unexpected fetch ${init?.method ?? "GET"} ${url.pathname}`);
    }),
  );

  const client = freshClient();
  const { Wrapper } = liveWrapper(client);
  const view = render(<LoopSettingsCard folder={cardFolder()} userId={USER} />, { wrapper: Wrapper });

  // Opening repair attempts model=claude-opus-5-5, receives 422, stops without posting effort or auto-retrying.
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Not saved: Model repair refused."));
  expect(settingPosts).toEqual([{ field: "model", body: { value: "claude-opus-5-5" } }]);

  // Displayed stored model stays shared-model while Effort options reflect effective replacement (instead = claude-opus-5-5: high, max) plus kept saved medium.
  const modelSelect = screen.getByRole("button", { name: /^Model:/ });
  const effortSelect = screen.getByRole("combobox", { name: "Effort" });
  expect(modelSelect).toHaveTextContent("shared-model");
  expect([...effortSelect.querySelectorAll("option")].map((o) => o.getAttribute("value"))).toEqual([
    "medium",
    "",
    "high",
    "max",
  ]);

  // Remount does not start an automatic retry loop while repair is suppressed.
  view.unmount();
  render(<LoopSettingsCard folder={cardFolder()} userId={USER} />, { wrapper: Wrapper });
  await screen.findByRole("button", { name: /^Model:/ });
  expect(settingPosts).toHaveLength(1);

  // Explicit user selection recovers cleanly (saving model and clearing incompatible effort).
  chooseModel(screen.getByRole("button", { name: /^Model:/ }), "claude-opus-5-5");
  await waitFor(() => expect(screen.getByText("Saved.")).toBeInTheDocument());
  expect(settingPosts).toEqual([
    { field: "model", body: { value: "claude-opus-5-5" } },
    { field: "model", body: { value: "claude-opus-5-5" } },
    { field: "effort", body: { value: "" } },
  ]);
});
