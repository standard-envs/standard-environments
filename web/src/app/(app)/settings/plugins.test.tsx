import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { AgentCatalogModel, AgentModelCatalog, AgentRosterEntry, Credential } from "@/contracts";
import * as api from "@/data/client";
import * as namesApi from "@/data/person-names-client";
import { answerNames } from "@/data/person-names.test-support";
import * as pluginsApi from "@/data/plugin-settings-client";
import * as refinementSessionsApi from "@/data/refinement-sessions-client";
import * as workflowRunsApi from "@/data/workflow-runs-client";
import { makeRun, RUN_ID, WORKFLOW_ID } from "@/data/workflow-runs.test-support";
import { stubAgentRoster } from "@/data/roster.test-support";
import * as download from "@/lib/download";
import * as identityStore from "@/lib/identity-store";
import { clearPendingWrites } from "@/lib/pending-writes";
import { paletteForEntity } from "@/components/ui/entity-chip";
import { loads, visitFresh } from "@/test/beacons";
import { appears } from "@/test/events";
import { markCases } from "@/test/mark-cases";
import { openWithRetainedFailure } from "@/test/retained-failure";

/** The page's URL as Next's router would hold it: push changes it and re-renders readers. */
const nav = vi.hoisted(() => {
  let search = new URLSearchParams();
  const listeners = new Set<() => void>();
  return {
    search: () => search,
    go(href: string) {
      search = new URLSearchParams(href.split("?")[1] ?? "");
      listeners.forEach((listener) => listener());
    },
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
  };
});
vi.mock("next/navigation", async () => {
  const { useSyncExternalStore } = await import("react");
  return {
    useSearchParams: () => useSyncExternalStore(nav.subscribe, nav.search),
    useRouter: () => ({ push: nav.go }),
    usePathname: () => "/settings",
  };
});

/** The stored cards Zero answers for a test that opens on one; unset, the real (off) read answers. */
const zeroCards = vi.hoisted(() => ({ answer: undefined as unknown }));
vi.mock("@/lib/zero-reads", async (original) => {
  const real = await original<typeof import("@/lib/zero-reads")>();
  return {
    ...real,
    useZeroAgentPickCards: (...args: Parameters<typeof real.useZeroAgentPickCards>) => {
      const read = real.useZeroAgentPickCards(...args);
      return zeroCards.answer ?? read;
    },
  };
});

import { Plugins } from "./plugins";

afterEach(() => {
  vi.useRealTimers();
  clearPendingWrites();
  vi.restoreAllMocks();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});
beforeEach(() => {
  zeroCards.answer = undefined;
  vi.spyOn(pluginsApi, "fetchPluginRuns").mockResolvedValue([]);
  vi.spyOn(pluginsApi, "fetchPluginConversations").mockResolvedValue([]);
  vi.spyOn(pluginsApi, "fetchHarborChecksPick").mockResolvedValue(NO_CHECKER);
  vi.spyOn(refinementSessionsApi, "fetchRefinementSessions").mockResolvedValue({ collecting: false, workflow_id: null });
  // The names request has its own fetch-level test; here it answers, as the endpoint does, only for the ids asked.
  vi.spyOn(namesApi, "fetchPersonNames").mockImplementation(answerNames(new Map([
    ["dev-contributor", { name: "Dev Contributor", role: "contributor" }],
    ["dev-admin", { name: null, role: "admin" }],
  ])));
  identityStore.setIdentity(identityStore.PRESETS.admin);
  nav.go("/settings?section=plugins&plugin=run-analysis");
});

const CREDENTIAL_ID = "3f2a1b0c-9d8e-4f7a-8b6c-5d4e3f2a1b0c";

/** A Harbor checks pick never saved, as `GET /settings/harbor-checks` answers it. */
const NO_CHECKER: pluginsApi.HarborChecksPick = {
  agent: null,
  model: null,
  credentialId: null,
  agentOptions: {},
  pickedModel: null,
  clis: ["antigravity-cli"],
  gateway: null,
  launch: "everyone",
};
const AGY_SECOND_CREDENTIAL_ID = "9b2f9c1e-3f0a-4a8e-9a55-2f4f5d0e6c11";

/** The shipped run-analysis plugin with nothing saved yet. */
const UNSET: pluginsApi.PluginSettings = {
  plugin: "run-analysis",
  title: "Run analysis",
  version: "0.3.0",
  description: "Explain why tasks passed or failed.",
  launch: "everyone",
  agent: null,
  model: null,
  credentialId: null,
  agentOptions: {},
  pickedModel: null,
  clis: ["codex"],
  updatedAt: null,
};

const AGY_MODEL: AgentCatalogModel = {
  providerModelId: "gemini-3.8-flash",
  harborModelName: "antigravity/gemini-3.8-flash",
  displayName: "Gemini 3.8 Flash",
  contextLength: null,
  inputModalities: ["text"],
  outputModalities: ["text"],
  supportedParameters: [],
  price: null,
  efforts: ["high", "medium", "low"],
  isFree: true,
  available: true,
};

const AGY_ROSTER: AgentRosterEntry = {
  name: "antigravity-cli",
  state: "available",
  credentialProvider: "antigravity",
  credentialKinds: ["oauth_subscription"],
  satisfyingCredentialId: CREDENTIAL_ID,
  satisfyingCredentialSource: "byo_oauth",
  credentialChoices: [
    {
      credentialId: CREDENTIAL_ID,
      kind: "oauth_subscription",
      source: "byo_oauth",
      label: "AGY sign-in",
      preferred: true,
      modelCatalog: {
        state: "credential_derived",
        choices: [AGY_MODEL.providerModelId],
        freshness: "fresh",
        models: [AGY_MODEL],
      },
    },
    {
      credentialId: AGY_SECOND_CREDENTIAL_ID,
      kind: "oauth_subscription",
      source: "byo_oauth",
      label: "AGY work sign-in",
      preferred: false,
      modelCatalog: {
        state: "credential_derived",
        choices: [AGY_MODEL.providerModelId],
        freshness: "fresh",
        models: [AGY_MODEL],
      },
    },
  ],
  launchOptions: [
    {
      name: "reasoning_effort",
      kind: "enum",
      choices: ["high", "medium", "low"],
      source: "cli_flag",
      catalogField: "efforts",
      required: true,
    },
  ],
  routing: {
    classification: "subscription-cli",
    routingMechanism: "external_cli",
    acceptedProviders: ["antigravity"],
    modelNameSeparator: "/",
    credentialChannel: "model_connection",
    sourceSha256: "agy-fixture",
    evidenceFreshness: "fresh",
  },
  modelCatalog: {
    state: "credential_derived",
    choices: [AGY_MODEL.providerModelId],
    freshness: "fresh",
    models: [AGY_MODEL],
  },
};

const AGY_CREDENTIAL: Credential = {
  id: CREDENTIAL_ID,
  provider: "antigravity",
  kind: "oauth_subscription",
  label: "AGY sign-in",
  fingerprint: "agy-fixture-fingerprint",
  hint: "auth.json",
  credentialSource: "byo_oauth",
  health: "valid",
  usable: true,
  isDefault: true,
  createdAt: "2026-10-01T00:00:00Z",
};

const AGY_SECOND_CREDENTIAL: Credential = {
  ...AGY_CREDENTIAL,
  id: AGY_SECOND_CREDENTIAL_ID,
  label: "AGY work sign-in",
  fingerprint: "agy-second-fixture-fingerprint",
  isDefault: false,
};

it("starts the vault and verdict reads with the list, before it answers", async () => {
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockReturnValue(new Promise(() => {}));
  const credentials = vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  const verdicts = vi.spyOn(api, "fetchAgentVerdicts").mockReturnValue(new Promise(() => {}));
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  await waitFor(() => expect(verdicts).toHaveBeenCalledWith(expect.anything(), true));
  expect(credentials).toHaveBeenCalled();
});

it("saves who may launch a plugin, and an unpicked plugin as waiting", async () => {
  const user = userEvent.setup();
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([UNSET]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([
    { id: CREDENTIAL_ID, label: "Analysis key", hint: "sk-ant-…4f2a", usable: true } as Credential,
  ]);
  const save = vi.spyOn(pluginsApi, "savePluginSettings").mockResolvedValue(UNSET);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  expect(await screen.findByText("Launches wait until a CLI, model and credential are picked.")).toBeInTheDocument();
  expect(screen.getByText("Supported harnesses: codex.")).toBeInTheDocument();
  expect(screen.getByRole("group", { name: "How your runs are made" })).toBeInTheDocument();
  await user.selectOptions(screen.getByLabelText("Who can launch it"), "admins");
  await user.click(screen.getByRole("button", { name: "Save" }));

  expect(save).toHaveBeenCalledWith("run-analysis", {
    launch: "admins",
    agent: null,
    model: null,
    credentialId: null,
    agentOptions: {},
    pickedModel: null,
  });
  expect(await screen.findByRole("status")).toHaveTextContent("Saved.");
});

it.each([
  { conversational: true, launch: "everyone", expected: "everyone" },
  { conversational: true, launch: "off", expected: "off" },
  { conversational: false, launch: "everyone", expected: "everyone" },
  { conversational: false, launch: "off", expected: "off" },
] as const)("saves the displayed launch policy for conversational=$conversational with saved $launch", async ({ conversational, launch, expected }) => {
  const user = userEvent.setup();
  const settings: pluginsApi.PluginSettings = {
    ...UNSET,
    plugin: conversational ? "task-qa" : "run-analysis",
    conversational,
    launch,
  };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([settings]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  const save = vi.spyOn(pluginsApi, "savePluginSettings").mockResolvedValue({ ...settings, launch: expected });
  nav.go(`/settings?section=plugins&plugin=${settings.plugin}`);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  expect(await screen.findByLabelText("Who can launch it")).toHaveValue(expected);
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(save).toHaveBeenCalledWith(settings.plugin, expect.objectContaining({ launch: expected }));
  expect(await screen.findByRole("status")).toHaveTextContent("Saved.");
});

it("saves Off even when the saved pick is no longer runnable", async () => {
  const user = userEvent.setup();
  const broken: pluginsApi.PluginSettings = {
    ...UNSET,
    agent: "codex",
    model: "openai/gpt-6-luna",
    pickedModel: "gpt-6-luna",
    credentialId: CREDENTIAL_ID,
  };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([broken]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  const save = vi.spyOn(pluginsApi, "savePluginSettings").mockResolvedValue(UNSET);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const button = await screen.findByRole("button", { name: "Save" });
  expect(button).toBeDisabled();
  await user.selectOptions(screen.getByLabelText("Who can launch it"), "off");
  await user.click(button);

  expect(save).toHaveBeenCalledWith("run-analysis", expect.objectContaining({ launch: "off" }));
});

it("reopens the picker on the card's own pick once the switch has moved", async () => {
  const user = userEvent.setup();
  const shared: pluginsApi.PluginSettings = {
    ...UNSET,
    launch: "admins",
    agent: "codex",
    model: "openai/gpt-6-luna",
    pickedModel: "gpt-6-luna",
    credentialId: CREDENTIAL_ID,
  };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValueOnce([UNSET]).mockResolvedValue([shared]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  vi.spyOn(pluginsApi, "savePluginSettings").mockResolvedValue(shared);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  expect(await screen.findByRole("button", { name: "Save" })).toBeEnabled();
  await user.selectOptions(screen.getByLabelText("Who can launch it"), "admins");
  await user.click(screen.getByRole("button", { name: "Save" }));

  // The admin holds no such credential, so a picker reopened on it blocks the save.
  await waitFor(() => expect(screen.getByRole("button", { name: "Save" })).toBeDisabled());
});

/** AGY's model, credential and required effort persist through every plugin settings page. */
it.each([
  { plugin: "run-analysis", title: "Run analysis", conversational: false },
  { plugin: "skill-refinement", title: "Skill refinement", conversational: false },
  { plugin: "task-qa", title: "Task QA", conversational: true },
])("offers and restores the AGY pick for $plugin", async ({ plugin, title, conversational }) => {
  const user = userEvent.setup();
  let savedSettings: pluginsApi.PluginSettings[] = [
    {
      ...UNSET,
      plugin,
      title,
      conversational,
      version: "0.1.0",
      description: "Test plugin.",
      launch: "admins",
      clis: ["antigravity-cli"],
      agent: "antigravity-cli",
      model: AGY_MODEL.harborModelName,
      credentialId: CREDENTIAL_ID,
      agentOptions: { reasoning_effort: "medium" },
      pickedModel: AGY_MODEL.providerModelId,
    },
  ];
  const readSettings = vi.spyOn(pluginsApi, "fetchPluginSettings").mockImplementation(async () => savedSettings);
  const save = vi.spyOn(pluginsApi, "savePluginSettings").mockImplementation(async (name, write) => {
    const current = savedSettings.find((setting) => setting.plugin === name)!;
    const updated = { ...current, ...write };
    savedSettings = [updated];
    return updated;
  });
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([AGY_CREDENTIAL, AGY_SECOND_CREDENTIAL]);
  stubAgentRoster({ items: [AGY_ROSTER] });
  identityStore.setIdentity(identityStore.PRESETS.admin);
  nav.go(`/settings?section=plugins&plugin=${plugin}`);
  const renderPlugins = () => render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );
  const first = renderPlugins();

  const route = await screen.findByRole("combobox", { name: "Credential / route" });
  expect(screen.getByRole("combobox", { name: "Harness" })).toHaveValue("antigravity-cli");
  expect(route).toHaveValue(CREDENTIAL_ID);
  const { choices } = await openPicker(user);
  expect(await choices.findByRole("option", { name: /Gemini 3.8 Flash/ })).toHaveAttribute("aria-selected", "true");
  await user.keyboard("{Escape}");
  await user.selectOptions(route, AGY_SECOND_CREDENTIAL_ID);
  await waitFor(() => expect(route).toHaveValue(AGY_SECOND_CREDENTIAL_ID));
  const effort = screen.getByRole("combobox", { name: "antigravity-cli reasoning effort" });
  expect(effort).toHaveValue("medium");
  await user.selectOptions(effort, "low");
  await user.click(screen.getByRole("button", { name: "Save" }));

  const expected = {
    launch: "admins",
    agent: "antigravity-cli",
    model: AGY_MODEL.harborModelName,
    credentialId: AGY_SECOND_CREDENTIAL_ID,
    agentOptions: { reasoning_effort: "low" },
    pickedModel: AGY_MODEL.providerModelId,
  };
  expect(save).toHaveBeenCalledWith(plugin, expected);
  expect(await screen.findByText("Saved.")).toBeInTheDocument();

  first.unmount();
  renderPlugins();
  expect(await screen.findByRole("combobox", { name: "Credential / route" })).toHaveValue(AGY_SECOND_CREDENTIAL_ID);
  expect(await screen.findByRole("button", { name: "Model: Gemini 3.8 Flash" })).toBeInTheDocument();
  expect(screen.getByRole("combobox", { name: "antigravity-cli reasoning effort" })).toHaveValue("low");
  expect(readSettings).toHaveBeenCalled();
});

const AGY_PRO: AgentCatalogModel = {
  ...AGY_MODEL,
  providerModelId: "gemini-3.8-pro",
  harborModelName: "antigravity/gemini-3.8-pro",
  displayName: "Gemini 3.8 Pro",
};

/** A sign-in's own fresh list of these models. */
const listedModels = (models: AgentCatalogModel[]): AgentModelCatalog => ({
  state: "credential_derived", choices: models.map((model) => model.providerModelId), freshness: "fresh", models,
});

/** antigravity-cli with a list on each of its two sign-ins. */
const agyListing = (first: AgentModelCatalog, second: AgentModelCatalog = first): AgentRosterEntry => ({
  ...AGY_ROSTER,
  modelCatalog: first,
  credentialChoices: [
    { ...AGY_ROSTER.credentialChoices![0]!, modelCatalog: first },
    { ...AGY_ROSTER.credentialChoices![1]!, modelCatalog: second },
  ],
});

/** Picks `name` in the harness box found within `scope`. */
async function pickHarness(user: ReturnType<typeof userEvent.setup>, name: string, scope: Pick<typeof screen, "findByRole"> = screen) {
  const harness = await scope.findByRole("combobox", { name: "Harness" });
  await waitFor(() => expect(harness).toBeEnabled());
  await user.selectOptions(harness, name);
}

/** Opens the Model drop-down found within `scope`; returns its button and the choices in it. */
async function openPicker(
  user: ReturnType<typeof userEvent.setup>,
  scope: Pick<typeof screen, "findByRole" | "getByRole"> = screen,
) {
  const button = await scope.findByRole("button", { name: /^Model: / });
  await waitFor(() => expect(button).toBeEnabled());
  await user.click(button);
  return { button, choices: within(scope.getByRole("dialog", { name: "Model choices" })) };
}

/** Render the settings page on a fresh client, as a reload does. */
const renderPage = () => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <Plugins />
  </QueryClientProvider>,
);

it("picks the harness and credential in their own selects, then the model from its drop-down, with effort beside it", async () => {
  const user = userEvent.setup();
  let stored: pluginsApi.PluginSettings[] = [{ ...UNSET, launch: "admins", clis: ["antigravity-cli"] }];
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockImplementation(async () => stored);
  const save = vi.spyOn(pluginsApi, "savePluginSettings").mockImplementation(async (_name, write) => {
    stored = [{ ...stored[0]!, ...write } as pluginsApi.PluginSettings];
    return stored[0]!;
  });
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([AGY_CREDENTIAL, AGY_SECOND_CREDENTIAL]);
  stubAgentRoster({ items: [agyListing(listedModels([AGY_MODEL, AGY_PRO]))] });
  const first = renderPage();

  await pickHarness(user, "antigravity-cli");
  const route = await screen.findByRole("combobox", { name: "Credential / route" });
  await user.selectOptions(route, AGY_SECOND_CREDENTIAL_ID);
  const { button, choices } = await openPicker(user);
  expect(choices.queryByRole("option", { name: "antigravity-cli" })).not.toBeInTheDocument();
  expect(choices.queryByRole("group", { name: "Credential / route" })).not.toBeInTheDocument();
  await user.click(await choices.findByRole("option", { name: /Gemini 3\.8 Pro/ }));
  expect(button).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByRole("combobox", { name: /antigravity-cli (route|model)/ })).not.toBeInTheDocument();
  await user.selectOptions(screen.getByRole("combobox", { name: "antigravity-cli reasoning effort" }), "low");
  await user.click(screen.getByRole("button", { name: "Save" }));

  expect(save).toHaveBeenCalledWith("run-analysis", {
    launch: "admins",
    agent: "antigravity-cli",
    model: AGY_PRO.harborModelName,
    credentialId: AGY_SECOND_CREDENTIAL_ID,
    agentOptions: { reasoning_effort: "low" },
    pickedModel: AGY_PRO.providerModelId,
  });
  expect(await screen.findByText("Saved.")).toBeInTheDocument();

  first.unmount();
  renderPage();
  expect(await screen.findByRole("combobox", { name: "Credential / route" })).toHaveValue(AGY_SECOND_CREDENTIAL_ID);
  expect(await screen.findByRole("button", { name: "Model: Gemini 3.8 Pro" })).toBeInTheDocument();
  expect(screen.getByRole("combobox", { name: "antigravity-cli reasoning effort" })).toHaveValue("low");
});

it("sends no request when the drop-down opens", async () => {
  const user = userEvent.setup();
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([{
    ...UNSET, clis: ["antigravity-cli"], agent: "antigravity-cli", model: AGY_MODEL.harborModelName,
    credentialId: CREDENTIAL_ID, agentOptions: { reasoning_effort: "medium" }, pickedModel: AGY_MODEL.providerModelId,
  }]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([AGY_CREDENTIAL, AGY_SECOND_CREDENTIAL]);
  const listing = vi.spyOn(api, "fetchCredentialModels");
  const search = vi.spyOn(api, "fetchOpenRouterModelSearch");
  const roster = stubAgentRoster({ items: [agyListing(listedModels([AGY_MODEL, AGY_PRO]))] });
  renderPage();

  const button = await screen.findByRole("button", { name: "Model: Gemini 3.8 Flash" });
  const before = [roster.verdicts.mock.calls.length, roster.models.mock.calls.length];
  const fetches = vi.spyOn(globalThis, "fetch");
  await user.click(button);

  const choices = within(screen.getByRole("dialog", { name: "Model choices" }));
  expect(choices.getByRole("option", { name: /Gemini 3\.8 Flash/ })).toHaveAttribute("aria-selected", "true");
  expect([roster.verdicts.mock.calls.length, roster.models.mock.calls.length]).toEqual(before);
  expect(listing).not.toHaveBeenCalled();
  expect(search).not.toHaveBeenCalled();
  expect(fetches).not.toHaveBeenCalled();
});

it("says what is missing when switching to a sign-in with no model picked", async () => {
  const user = userEvent.setup();
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([{
    ...UNSET, clis: ["antigravity-cli"], agent: "antigravity-cli", model: AGY_MODEL.harborModelName,
    credentialId: CREDENTIAL_ID, agentOptions: { reasoning_effort: "medium" }, pickedModel: AGY_MODEL.providerModelId,
  }]);
  const save = vi.spyOn(pluginsApi, "savePluginSettings");
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([AGY_CREDENTIAL, AGY_SECOND_CREDENTIAL]);
  stubAgentRoster({ items: [agyListing(listedModels([AGY_MODEL]), {
    state: "credential_derived", choices: [], models: [], freshness: "unavailable", reason: "provider_timeout",
  })] });
  renderPage();

  const route = await screen.findByRole("combobox", { name: "Credential / route" });
  const button = await screen.findByRole("button", { name: "Model: Gemini 3.8 Flash" });
  await user.selectOptions(route, AGY_SECOND_CREDENTIAL_ID);
  await waitFor(() => expect(button).toHaveAccessibleName("Model: Choose a model"));
  await user.click(button);
  await user.keyboard("{Escape}");

  expect(button).toHaveAttribute("aria-expanded", "false");
  expect(button).toHaveFocus();
  expect(button).toHaveAccessibleName("Model: Choose a model");
  expect(route).toHaveValue(AGY_SECOND_CREDENTIAL_ID);
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  expect(save).not.toHaveBeenCalled();
});

it("says why a harness pick was refused", async () => {
  const user = userEvent.setup();
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([{ ...UNSET, clis: ["antigravity-cli"] }]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([AGY_CREDENTIAL]);
  stubAgentRoster({ items: [agyListing(listedModels([AGY_MODEL]))] }).models
    .mockRejectedValue(new Error("the roster read failed"));
  renderPage();

  await pickHarness(user, "antigravity-cli");

  expect(await screen.findByRole("alert")).toHaveTextContent("antigravity-cli: the roster read failed");
  expect(screen.getByRole("combobox", { name: "Harness" })).toHaveValue("");
});

it("asks for a model in words about saving, not about a run", async () => {
  const user = userEvent.setup();
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([{ ...UNSET, clis: ["antigravity-cli"] }]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([AGY_CREDENTIAL]);
  const roster = agyListing(listedModels([AGY_MODEL]));
  // A CLI API proxy starts on no model, so the card asks for one.
  stubAgentRoster({ items: [{ ...roster, credentialChoices: [{ ...roster.credentialChoices![0]!, kind: "api_proxy" }] }] });
  renderPage();

  await pickHarness(user, "antigravity-cli");

  expect(await screen.findByRole("alert")).toHaveTextContent("Pick a model to save this pick.");
});

it("separates Credential / route from Model with 11+ credentials on an api_proxy pick", async () => {
  const user = userEvent.setup();
  const proxyId = "a1000000-0000-4000-8000-000000000001";
  const proxyCred: Credential = {
    ...AGY_CREDENTIAL,
    id: proxyId,
    provider: "anthropic",
    kind: "api_proxy",
    label: "anthropic",
    credentialSource: "byo_api_key",
    isDefault: true,
  };
  const extraCreds: Credential[] = Array.from({ length: 10 }, (_, idx) => ({
    ...AGY_CREDENTIAL,
    id: `a1000000-0000-4000-8000-0000000000${String(idx + 2).padStart(2, "0")}`,
    provider: "anthropic",
    kind: "api_key",
    label: `extra-key-${idx + 1}`,
    fingerprint: `extra-fp-${idx + 1}`,
    credentialSource: "byo_api_key",
    isDefault: false,
  }));
  const opus: AgentCatalogModel = {
    ...AGY_MODEL,
    providerModelId: "claude-opus-5-5",
    harborModelName: "anthropic/claude-opus-5-5",
    displayName: "Claude Opus 5.5",
    isFree: false,
    efforts: ["high", "medium", "low"],
  };
  const sonnet: AgentCatalogModel = {
    ...opus,
    providerModelId: "claude-sonnet-5-5",
    harborModelName: "anthropic/claude-sonnet-5-5",
    displayName: "Claude Sonnet 5.5",
  };
  const catalog = listedModels([opus, sonnet]);
  const claudeRoster: AgentRosterEntry = {
    ...AGY_ROSTER,
    name: "claude-code",
    credentialProvider: "anthropic",
    credentialKinds: ["oauth_subscription", "api_key", "api_proxy"],
    satisfyingCredentialId: proxyId,
    satisfyingCredentialSource: "byo_api_key",
    launchOptions: [{ name: "reasoning_effort", kind: "enum", choices: ["high", "medium", "low"], source: "cli_flag", catalogField: "efforts", required: false }],
    modelCatalog: catalog,
    credentialChoices: [
      { credentialId: proxyId, kind: "api_proxy", source: "byo_api_key", label: "anthropic", preferred: true, modelCatalog: catalog },
      ...extraCreds.map((cred) => ({
        credentialId: cred.id, kind: "api_key" as const, source: "byo_api_key" as const, label: cred.label, preferred: false, modelCatalog: catalog,
      })),
    ],
  };
  const card: pluginsApi.PluginSettings = { ...UNSET, clis: ["claude-code"] };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([card]);
  const save = vi.spyOn(pluginsApi, "savePluginSettings").mockResolvedValue(card);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([proxyCred, ...extraCreds]);
  stubAgentRoster({ items: [claudeRoster] });
  renderPage();

  await pickHarness(user, "claude-code");
  expect(await screen.findByRole("alert")).toHaveTextContent("Pick a model to save this pick.");
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();

  const routeSelect = await screen.findByRole("combobox", { name: "Credential / route" });
  expect(routeSelect).toHaveValue(proxyId);
  expect(within(routeSelect).getAllByRole("option")).toHaveLength(11);

  const modelButton = screen.getByRole("button", { name: "Model: Choose a model" });
  await user.click(modelButton);
  const dialog = within(screen.getByRole("dialog", { name: "Model choices" }));
  expect(dialog.queryByRole("group", { name: "Credential / route" })).not.toBeInTheDocument();
  expect(dialog.queryByRole("checkbox", { name: "Free only" })).not.toBeInTheDocument();
  const options = dialog.getAllByRole("option");
  expect(options).toHaveLength(2);
  expect(options[0]).toHaveAccessibleName(/Claude Opus 5\.5/);
  expect(options[1]).toHaveAccessibleName(/Claude Sonnet 5\.5/);

  await user.click(options[0]!);
  expect(modelButton).toHaveAccessibleName("Model: Claude Opus 5.5");
  expect(screen.queryByText("Pick a model to save this pick.")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();

  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(save).toHaveBeenCalledWith("run-analysis", expect.objectContaining({
    agent: "claude-code",
    model: "anthropic/claude-opus-5-5",
    pickedModel: "claude-opus-5-5",
    credentialId: proxyId,
  }));
});

it("tabs from the search box past the rows, which the arrows walk", async () => {
  const user = userEvent.setup();
  renderSavedAgyPick(AGY_MODEL, CREDENTIAL_ID);
  const { button, choices } = await openPicker(user);
  expect(choices.getByRole("searchbox")).toHaveFocus();

  await user.tab();
  expect(choices.getByRole("checkbox", { name: "Free only" })).toHaveFocus();
  await user.tab();

  expect(screen.getByRole("combobox", { name: "antigravity-cli reasoning effort" })).toHaveFocus();
  expect(button).toHaveAttribute("aria-expanded", "false");
});

it("keeps a saved effort the model no longer offers, beside the drop-down", async () => {
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([{
    ...UNSET, clis: ["antigravity-cli"], agent: "antigravity-cli", model: AGY_MODEL.harborModelName,
    credentialId: CREDENTIAL_ID, agentOptions: { reasoning_effort: "ultra" }, pickedModel: AGY_MODEL.providerModelId,
  }]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([AGY_CREDENTIAL, AGY_SECOND_CREDENTIAL]);
  stubAgentRoster({ items: [agyListing(listedModels([AGY_MODEL]))] });
  renderPage();

  const effort = await screen.findByRole("combobox", { name: "antigravity-cli reasoning effort" });
  expect(effort).toHaveValue("ultra");
  expect(within(effort).getByRole("option", { name: "ultra (no longer offered)" })).toBeDisabled();
});

it("shows every option the harness has, effort beside the drop-down and the rest under it", async () => {
  const options: NonNullable<AgentRosterEntry["launchOptions"]> = [
    ...AGY_ROSTER.launchOptions!,
    ...["disable_web_search", "kill_leftover_processes"].map((name) => ({ name, kind: "bool" as const, choices: [], source: "cli_flag" as const })),
    ...["thinking_display", "reasoning_summary", "web_search"].map((name) => ({ name, kind: "enum" as const, choices: ["a", "b"], source: "cli_flag" as const })),
    ...["max_turns", "max_thinking_tokens", "background_wait_sec"].map((name) => ({ name, kind: "int" as const, choices: [], source: "cli_flag" as const })),
  ];
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([{
    ...UNSET, clis: ["antigravity-cli"], agent: "antigravity-cli", model: AGY_MODEL.harborModelName,
    credentialId: CREDENTIAL_ID, agentOptions: { reasoning_effort: "medium" }, pickedModel: AGY_MODEL.providerModelId,
  }]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([AGY_CREDENTIAL, AGY_SECOND_CREDENTIAL]);
  stubAgentRoster({ items: [{ ...agyListing(listedModels([AGY_MODEL])), launchOptions: options }] });
  renderPage();

  await screen.findByRole("button", { name: "Model: Gemini 3.8 Flash" });
  for (const { name } of options) {
    expect(screen.getByLabelText(`antigravity-cli ${name.replaceAll("_", " ")}`)).toBeVisible();
  }
});

it("leaves an input method's Enter to the input method", async () => {
  const user = userEvent.setup();
  renderSavedAgyPick(AGY_MODEL, CREDENTIAL_ID);
  const { button, choices } = await openPicker(user);

  await user.type(choices.getByRole("searchbox"), "Pro");
  fireEvent.keyDown(choices.getByRole("searchbox"), { key: "Enter", isComposing: true });

  expect(button).toHaveAccessibleName("Model: Gemini 3.8 Flash");
  expect(button).toHaveAttribute("aria-expanded", "true");
});

it("names a saved paid model in the list while Free only hides it", async () => {
  const user = userEvent.setup();
  const paid = { ...AGY_PRO, isFree: false };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([{
    ...UNSET, clis: ["antigravity-cli"], agent: "antigravity-cli", model: paid.harborModelName,
    credentialId: CREDENTIAL_ID, agentOptions: { reasoning_effort: "medium" }, pickedModel: paid.providerModelId,
  }]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([AGY_CREDENTIAL, AGY_SECOND_CREDENTIAL]);
  stubAgentRoster({ items: [agyListing(listedModels([AGY_MODEL, paid]))] });
  renderPage();
  const { choices } = await openPicker(user);

  await user.click(choices.getByRole("checkbox", { name: "Free only" }));

  const kept = choices.getByRole("option", { name: /Gemini 3\.8 Pro/ });
  expect(kept).toHaveAttribute("aria-selected", "true");
  expect(kept).toBeDisabled();
});

/** A run-analysis page whose saved pick is `model` on `credentialId`, both sign-ins listing Flash and Pro. */
function renderSavedAgyPick(model: AgentCatalogModel, credentialId: string, userListed = false) {
  const saved: pluginsApi.PluginSettings = {
    ...UNSET, clis: ["antigravity-cli"], agent: "antigravity-cli", model: model.harborModelName,
    credentialId, agentOptions: { reasoning_effort: "medium" }, pickedModel: model.providerModelId,
  };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([saved]);
  const save = vi.spyOn(pluginsApi, "savePluginSettings").mockResolvedValue(saved);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([AGY_CREDENTIAL, AGY_SECOND_CREDENTIAL]);
  stubAgentRoster({ items: [agyListing({ ...listedModels([AGY_MODEL, AGY_PRO]), userListed })] });
  renderPage();
  return save;
}

it("opens, searches and picks from the drop-down by keyboard, with no request", async () => {
  const user = userEvent.setup();
  renderSavedAgyPick(AGY_MODEL, CREDENTIAL_ID);
  const button = await screen.findByRole("button", { name: "Model: Gemini 3.8 Flash" });
  // Safari's Tab skips a button that states no tab index, and the selects this replaced were reachable.
  expect(button).toHaveAttribute("tabindex", "0");
  const fetches = vi.spyOn(globalThis, "fetch");

  button.focus();
  await user.keyboard("{Enter}");
  const search = screen.getByRole("searchbox", { name: "Search models" });
  expect(search).toHaveFocus();
  await user.keyboard("{ArrowDown}");
  expect(screen.getByRole("option", { name: /^Gemini 3\.8 Flash/ })).toHaveFocus();
  // A letter typed on a row lands in the search box, which narrows the models.
  await user.keyboard("pro");
  expect(search).toHaveValue("pro");
  const choices = within(screen.getByRole("dialog", { name: "Model choices" }));
  // The current model stays listed above the match, and Enter passes it over.
  expect(choices.getAllByRole("option").map((option) => option.textContent)).toEqual([
    expect.stringContaining("Gemini 3.8 Flash"), expect.stringContaining("Gemini 3.8 Pro"),
  ]);
  await user.keyboard("{Enter}");

  expect(button).toHaveAccessibleName("Model: Gemini 3.8 Pro");
  expect(button).toHaveAttribute("aria-expanded", "false");
  expect(button).toHaveFocus();
  await user.keyboard("{ArrowDown}");
  expect(screen.getByRole("searchbox", { name: "Search models" })).toHaveValue("");
  await user.keyboard("{Escape}");
  expect(button).toHaveAttribute("aria-expanded", "false");
  expect(button).toHaveFocus();
  expect(fetches).not.toHaveBeenCalled();
});

it.each([
  [true, " — not offered"],
  [false, ""],
])("keeps a saved model the list lacks, and changes nothing, account list=%s", async (userListed, flag) => {
  const user = userEvent.setup();
  const gone = { ...AGY_MODEL, providerModelId: "gemini-2.5-gone", harborModelName: "antigravity/gemini-2.5-gone" };
  const save = renderSavedAgyPick(gone, CREDENTIAL_ID, userListed);
  const name = `Model: gemini-2.5-gone${flag}`;
  const button = await screen.findByRole("button", { name });

  await user.click(button);
  const kept = within(screen.getByRole("dialog", { name: "Model choices" })).getByRole("option", { name: /gemini-2\.5-gone/ });
  expect(kept.textContent?.includes("not offered")).toBe(userListed);
  expect(kept).toHaveAttribute("aria-selected", "true");
  expect(kept).toBeDisabled();
  await user.keyboard("{Escape}");

  expect(button).toHaveAccessibleName(name);
  expect(save).not.toHaveBeenCalled();
});

it("changes nothing when the sign-in or model already picked is picked again", async () => {
  const user = userEvent.setup();
  const save = renderSavedAgyPick(AGY_PRO, AGY_SECOND_CREDENTIAL_ID);
  const name = "Model: Gemini 3.8 Pro";
  const route = await screen.findByRole("combobox", { name: "Credential / route" });
  const button = await screen.findByRole("button", { name });
  await user.selectOptions(route, AGY_SECOND_CREDENTIAL_ID);
  await act(async () => {});
  expect(route).toHaveValue(AGY_SECOND_CREDENTIAL_ID);
  await user.click(button);
  const choices = within(screen.getByRole("dialog", { name: "Model choices" }));
  await user.click(choices.getByRole("option", { name: /Gemini 3\.8 Pro/ }));
  await act(async () => {});
  expect(button).toHaveAccessibleName(name);
  await user.click(screen.getByRole("button", { name: "Save" }));

  expect(save).toHaveBeenCalledWith("run-analysis", expect.objectContaining({
    model: AGY_PRO.harborModelName, credentialId: AGY_SECOND_CREDENTIAL_ID, pickedModel: AGY_PRO.providerModelId,
  }));
});

/** Where picking the current row again would rebuild a different pick: the drop-down, like a
 *  select, does nothing. */
it.each([
  ["the route, before the vault answers", CREDENTIAL_ID, () => new Promise<Credential[]>(() => {}), "route"],
  ["the model, on a pick saved with no sign-in", null, async () => [AGY_CREDENTIAL, AGY_SECOND_CREDENTIAL], "model"],
])("keeps the pick when the current choice is re-selected: %s", async (_case, credentialId, vault, which) => {
  const user = userEvent.setup();
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([{
    ...UNSET, clis: ["antigravity-cli"], agent: "antigravity-cli", model: AGY_PRO.harborModelName,
    credentialId, agentOptions: { reasoning_effort: "medium" }, pickedModel: AGY_PRO.providerModelId,
  }]);
  vi.spyOn(api, "fetchCredentials").mockImplementation(vault);
  stubAgentRoster({ items: [agyListing(listedModels([AGY_MODEL, AGY_PRO]))] });
  renderPage();

  const route = await screen.findByRole("combobox", { name: "Credential / route" });
  const button = await screen.findByRole("button", { name: "Model: Gemini 3.8 Pro" });
  if (credentialId === null) await waitFor(() => expect(route).toHaveDisplayValue("choose a credential…"));
  const beforeRoute = (route as HTMLSelectElement).value;
  if (which === "route") {
    fireEvent.change(route, { target: { value: beforeRoute } });
  } else {
    await user.click(button);
    const rows = within(screen.getByRole("group", { name: /Antigravity/ }));
    await user.click(rows.getByRole("option", { name: /Gemini 3\.8 Pro/ }));
  }
  await act(async () => {});

  expect(route).toHaveValue(beforeRoute);
  expect(button).toHaveAccessibleName("Model: Gemini 3.8 Pro");
});

const REMOVED_CREDENTIAL_ID = "5d2b8a40-6c3e-4f19-9b0a-2e7c1d4f8a90";

/** A `GET /settings/credentials` row, as the API sends it. */
const wireCredential = (id: string, label: string, revokedAt: string | null = null) => ({
  credential_id: id,
  provider: "antigravity",
  kind: "oauth_subscription",
  label,
  fingerprint: `fingerprint-${label}`,
  hint: "auth.json",
  credential_source: "byo_oauth",
  health: revokedAt ? "revoked" : "valid",
  usable: !revokedAt,
  is_default: false,
  unusable_reason: null,
  created_at: "2026-10-01T00:00:00Z",
  last_used_at: null,
  expires_at: null,
  revoked_at: revokedAt,
});

const REMOVED_ROW = wireCredential(REMOVED_CREDENTIAL_ID, "AGY old sign-in", "2026-12-01T00:00:00Z");
/** Another removed sign-in of the viewer's: never the name of the one the pick holds. */
const OTHER_REMOVED_ROW = wireCredential("7c4e1f02-8a5b-4d6c-a3f9-0b1e2d3c4a5f", "AGY retired sign-in", "2026-12-02T00:00:00Z");

/** STA-1464: a saved sign-in that is gone is named from the viewer's own rows, which the API
 *  alone decides: a person who may not see that sign-in gets no row for it. */
it.each([
  ["their own removed sign-in by its name", REMOVED_CREDENTIAL_ID, [OTHER_REMOVED_ROW, REMOVED_ROW], "AGY old sign-in — removed", 1],
  ["no name for a sign-in their rows do not hold", REMOVED_CREDENTIAL_ID, [OTHER_REMOVED_ROW], "choose a credential…", 1],
  ["a live sign-in, with no second read", CREDENTIAL_ID, [REMOVED_ROW], /^AGY sign-in — /, 0],
])("shows %s on the Credential / route select", async (_case, credentialId, removed, shown, reads) => {
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([{
    ...UNSET, clis: ["antigravity-cli"], agent: "antigravity-cli", model: AGY_MODEL.harborModelName,
    credentialId, agentOptions: { reasoning_effort: "medium" }, pickedModel: AGY_MODEL.providerModelId,
  }]);
  stubAgentRoster({ items: [agyListing(listedModels([AGY_MODEL]))] });
  const live = [wireCredential(CREDENTIAL_ID, "AGY sign-in"), wireCredential(AGY_SECOND_CREDENTIAL_ID, "AGY work sign-in")];
  const urls: string[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(async (url) => {
    urls.push(String(url));
    if (String(url).endsWith("/settings/credentials")) return Response.json(live);
    if (String(url).endsWith("/settings/credentials?include_revoked=true")) return Response.json([...live, ...removed]);
    throw new Error(`Unexpected request: ${String(url)}`);
  });
  /** How often the removed sign-ins were read. */
  const removedReads = () => urls.filter((url) => url.endsWith("/settings/credentials?include_revoked=true")).length;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><Plugins /></QueryClientProvider>);

  const route = await screen.findByRole("combobox", { name: "Credential / route" });
  await waitFor(() => expect(route).toHaveDisplayValue(shown));
  await waitFor(() => expect(removedReads()).toBe(reads));
  // Again once every read has answered: a late row must not change what the select says.
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(route).toHaveDisplayValue(shown);
  expect(removedReads()).toBe(reads);
  expect(screen.queryByText(/AGY retired sign-in/)).not.toBeInTheDocument();
});

it.each([
  ["a saved pick with no credentials left", REMOVED_CREDENTIAL_ID, null, "no credential"],
  ["a platform-routed saved pick with no own credentials", null, "litellm" as const, "choose your API key or sign-in…"],
])("keeps Credential / route visible when routeOptions is empty: %s", async (_case, credentialId, gateway, expected) => {
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([{
    ...UNSET,
    clis: ["antigravity-cli"],
    agent: "antigravity-cli",
    model: AGY_MODEL.harborModelName,
    credentialId,
    gateway,
    agentOptions: { reasoning_effort: "medium" },
    pickedModel: AGY_MODEL.providerModelId,
  }]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  stubAgentRoster({
    items: [{
      ...AGY_ROSTER,
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      credentialChoices: [],
      modelRoutes: [],
    }],
  });
  renderPage();

  const route = await screen.findByRole("combobox", { name: "Credential / route" });
  expect(route).toBeDisabled();
  expect(route).toHaveDisplayValue(expected);
});

/** A plugin that declares roles shows one picker per role and saves each role's pick. */
it("saves a separate pick for each role a plugin declares", async () => {
  const user = userEvent.setup();
  const picked = {
    agent: "antigravity-cli",
    model: AGY_MODEL.harborModelName,
    credentialId: CREDENTIAL_ID,
    agentOptions: { reasoning_effort: "medium" },
    pickedModel: AGY_MODEL.providerModelId,
  };
  const roled: pluginsApi.PluginSettings = {
    ...UNSET,
    plugin: "alert-triage",
    title: "Alert triage",
    launch: "admins",
    clis: ["antigravity-cli"],
    roles: [
      { role: "graph", clis: ["antigravity-cli"], ...picked },
      { role: "executor", clis: ["antigravity-cli"], ...picked },
    ],
  };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([roled]);
  const save = vi.spyOn(pluginsApi, "savePluginSettings").mockResolvedValue(roled);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([AGY_CREDENTIAL, AGY_SECOND_CREDENTIAL]);
  stubAgentRoster({ items: [AGY_ROSTER] });
  identityStore.setIdentity(identityStore.PRESETS.admin);
  nav.go("/settings?section=plugins&plugin=alert-triage");
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const graph = await screen.findByRole("group", { name: "How the graph role runs" });
  const executor = screen.getByRole("group", { name: "How the executor role runs" });
  expect(screen.queryByRole("group", { name: "How its runs are made" })).not.toBeInTheDocument();
  // Each role's label belongs to that role's own box.
  await user.click(within(executor).getByText("Harness"));
  expect(within(executor).getByRole("combobox", { name: "Harness" })).toHaveFocus();
  const executorRoute = await within(executor).findByRole("combobox", { name: "Credential / route" });
  expect(executorRoute).toHaveValue(CREDENTIAL_ID);
  await user.selectOptions(executorRoute, AGY_SECOND_CREDENTIAL_ID);
  await waitFor(() => expect(executorRoute).toHaveValue(AGY_SECOND_CREDENTIAL_ID));
  expect(within(graph).getByRole("combobox", { name: "Credential / route" })).toHaveValue(CREDENTIAL_ID);
  await user.click(screen.getByRole("button", { name: "Save" }));

  expect(save).toHaveBeenCalledWith("alert-triage", {
    launch: "admins",
    agent: null,
    model: null,
    credentialId: null,
    agentOptions: {},
    pickedModel: null,
    rolePicks: {
      graph: picked,
      executor: { ...picked, credentialId: AGY_SECOND_CREDENTIAL_ID },
    },
  });
  expect(screen.queryByText("Launches wait until a CLI, model and credential are picked.")).not.toBeInTheDocument();
});

it.each(["Use my default", "remove"])("puts a role of an own-picks plugin back on the person's default: %s", async (press) => {
  const user = userEvent.setup();
  const card: pluginsApi.PluginSettings = {
    ...UNSET,
    plugin: "workflow-refinement",
    title: "Workflow refinement",
    launch: "admins",
    external: true,
    ownPicks: true,
    clis: ["antigravity-cli"],
    roles: [{
      role: "agent", clis: ["antigravity-cli"], agent: "antigravity-cli", model: AGY_MODEL.harborModelName,
      credentialId: CREDENTIAL_ID, agentOptions: { reasoning_effort: "medium" }, pickedModel: AGY_MODEL.providerModelId,
    }],
  };
  const cleared = { ...card, roles: [{ ...card.roles![0]!, agent: null, model: null, credentialId: null, agentOptions: {}, pickedModel: null }] };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValueOnce([card]).mockResolvedValue([cleared]);
  const save = vi.spyOn(pluginsApi, "savePluginSettings").mockResolvedValue(cleared);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([AGY_CREDENTIAL, AGY_SECOND_CREDENTIAL]);
  stubAgentRoster({ items: [AGY_ROSTER] });
  identityStore.setIdentity(identityStore.PRESETS.admin);
  nav.go("/settings?section=plugins&plugin=workflow-refinement");
  renderPage();

  const role = await screen.findByRole("group", { name: "How your agent role runs" });
  expect(screen.getByText("Set up")).toBeInTheDocument();
  await user.click(within(role).getByText(press));
  await user.click(screen.getByRole("button", { name: "Save" }));

  expect(save.mock.calls[0]?.[1].rolePicks?.agent).toMatchObject({ agent: null, model: null, credentialId: null });
  expect(await screen.findByText("Uses your defaults")).toBeInTheDocument();
  expect(within(role).queryByRole("button", { name: "Use my default" })).not.toBeInTheDocument();
});

const ANTHROPIC_KEY_ID = "9b0beaa9-9c32-454b-8e58-dcf2853cca63";

const ANTHROPIC_KEY: Credential = {
  id: ANTHROPIC_KEY_ID,
  provider: "anthropic",
  kind: "api_key",
  label: "anthropic_api_key_main",
  fingerprint: "anthropic-fixture-fingerprint",
  hint: "sk-ant…",
  credentialSource: "byo_api_key",
  health: "valid",
  usable: true,
  isDefault: true,
  createdAt: "2026-10-01T00:00:00Z",
};

/** langgraph as `GET /agents?plugin_picks=true` answered it on 2026-11-12: no catalog
 *  or credential path of its own, one gateway route per API key the caller holds. */
const LANGGRAPH_ROSTER: AgentRosterEntry = {
  name: "langgraph",
  state: "available",
  credentialKinds: [],
  credentialChoices: [],
  launchOptions: [],
  routing: {
    classification: "unproven",
    routingMechanism: "undetermined",
    acceptedProviders: [],
    modelNameSeparator: "/",
    credentialChannel: "undetermined",
    sourceSha256: "langgraph-fixture",
    evidenceFreshness: "fresh",
  },
  modelCatalog: { state: "unknown", choices: [] },
  modelRoutes: [
    {
      provider: "anthropic",
      credentialId: ANTHROPIC_KEY_ID,
      credentialLabel: "anthropic_api_key_main",
      gateway: "litellm",
      catalog: {
        state: "gateway_proven",
        choices: ["anthropic/claude-haiku-5-5", "anthropic/claude-sonnet-5-5"],
        freshness: "fresh",
      },
    },
  ],
};

/** That key's own listing, as `GET /settings/credentials/{id}/models` answers it. */
const ANTHROPIC_LISTING: api.CredentialModelListing = {
  total: 2,
  freshness: "fresh",
  items: [
    { ...AGY_MODEL, providerModelId: "claude-haiku-5-5", harborModelName: "anthropic/claude-haiku-5-5", displayName: "Claude Haiku 5.5", efforts: [], isFree: false },
    { ...AGY_MODEL, providerModelId: "claude-sonnet-5-5", harborModelName: "anthropic/claude-sonnet-5-5", displayName: "Claude Sonnet 5.5", efforts: [], isFree: false },
  ],
};

const BARE = "vendor/m";
const QUALIFIED = "openrouter/vendor/m";

/** Reopen on the first page, then release the full key listing and inspect the save request. */
it.each([
  ["role", 200, "vendor/a001", BARE, "click"],
  ["role", 201, "vendor/a001", QUALIFIED, "click"],
  ["role", 201, BARE, BARE, "click"],
  ["role", 200, QUALIFIED, QUALIFIED, "click"],
  ["single", 200, QUALIFIED, QUALIFIED, "save"],
  ["harbor-checks", 201, BARE, BARE, "save"],
  ["role", 200, BARE, BARE, "save"],
  ["role", 201, QUALIFIED, QUALIFIED, "save"],
  ["role", 0, BARE, null, "removed"],
] as const)("preserves %s gateway spelling at position %i from %s to %s on %s", async (form, rank, saved, expected, action) => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  const key = { ...ANTHROPIC_KEY, id: CREDENTIAL_ID, provider: "openrouter", label: "OR-fixture" };
  const pick = { agent: "langgraph", model: saved, pickedModel: saved, credentialId: key.id,
    agentOptions: {}, clis: ["langgraph"], gateway: "litellm" as const };
  const plugin = form === "harbor-checks" ? form : "alert-triage";
  const settings = { ...UNSET, plugin, clis: pick.clis,
    ...(form === "role" ? { roles: [{ ...pick, role: "triage" }] } : pick) };
  vi.spyOn(pluginsApi, "fetchOwnPluginPicks").mockResolvedValue(form === "harbor-checks" ? [] : [settings]);
  vi.mocked(pluginsApi.fetchHarborChecksPick).mockResolvedValue({ ...NO_CHECKER, ...pick });
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([key]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const ids = Array.from({ length: 200 }, (_, index) => `vendor/a${String(index).padStart(3, "0")}`);
  if (rank === 200) ids.shift();
  if (rank) ids.push(BARE);
  ids.push("vendor/z001", "vendor/z002");
  const items = ids.map((id) => ({
    ...AGY_MODEL, providerModelId: id, harborModelName: `openrouter/${id}`, provider: "openrouter",
    displayName: id === BARE ? "Boundary Model" : `Filler ${id}`, efforts: [], isFree: false,
  }));
  if (action === "click") serveLanggraphCard(key, ids.slice(0, 200), ids.length, "dev-contributor");
  const roster = stubAgentRoster({ items: [{ ...LANGGRAPH_ROSTER, modelRoutes: [{
    credentialId: key.id, provider: key.provider, credentialLabel: key.label, gateway: "litellm",
    catalog: { state: "gateway_proven", freshness: "fresh", choices: ids.slice(0, 200), providerTotal: ids.length, truncated: true },
  }] }] });
  const response = Promise.withResolvers<api.CredentialModelListing>();
  const reads = vi.spyOn(api, "fetchCredentialModels").mockReturnValue(response.promise);
  const search = vi.spyOn(api, "fetchOpenRouterModelSearch").mockResolvedValue({ items: [], total: 0, limit: 20, offset: 0, providerTotal: 0 });
  const puts: unknown[] = [];
  const path = form === "harbor-checks" ? "/settings/harbor-checks" : "/settings/plugins/mine/alert-triage";
  vi.spyOn(globalThis, "fetch").mockImplementation(async (url, init) => {
    if (!String(url).endsWith(path) || init?.method !== "PUT") throw new Error("Unexpected request");
    const body = JSON.parse(String(init.body));
    puts.push(body);
    return Response.json({ ...settings, ...body, targets: [], updated_at: null,
      roles: body.roles ? [{ role: "triage", clis: pick.clis, gateway: "litellm", ...body.roles.triage }] : [] });
  });
  nav.go(`/settings?section=plugins&plugin=${plugin}`);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { container } = render(<QueryClientProvider client={client}><Plugins /></QueryClientProvider>);
  const picker = await appears(() => container.querySelector<HTMLButtonElement>(
    'button[aria-label^="Model: "]'));
  await appears(() => {
    const route = container.querySelector<HTMLSelectElement>('select[aria-label="Credential / route"]');
    return route?.value === `byok:${key.id}` ? route : null;
  });
  const save = container.querySelector<HTMLButtonElement>('form button[type="submit"]')!;
  // A cut card list proves nothing about the saved pick: while the list is read Save stays on, unmarked (STA-872).
  // Review (this assertion was reversed), intended: STA-872 asks for Save on here, in every row.
  expect(save).toBeEnabled();
  expect(picker.getAttribute("aria-label")).not.toContain("not offered");
  await act(async () => { response.resolve({ items, total: items.length, freshness: "fresh", liveAccountCatalog: false }); });
  await appears(() => container.querySelector('button[role="option"][aria-label^="Filler vendor/z002 ("]'));
  expect(reads.mock.calls.map(([id]) => id)).toEqual([key.id]);
  expect(roster.models).toHaveBeenCalledTimes(action === "click" ? 0 : 1);
  expect(search).not.toHaveBeenCalled();
  const boundary = container.querySelector<HTMLButtonElement>('button[role="option"][aria-label^="Boundary Model ("]');
  if (!expected) {
    expect(boundary).toBeNull();
    expect(save).toBeDisabled();
    expect(screen.getByRole("alert")).toHaveTextContent("OR-fixture does not offer vendor/m");
    expect(puts).toEqual([]);
    return;
  }
  expect(boundary).toBeEnabled();
  expect(boundary).toHaveAccessibleName(expect.stringContaining(`Boundary Model (${expected})`));
  if (action === "click") {
    fireEvent.click(picker);
    fireEvent.click(boundary!);
  }
  expect(container.querySelectorAll('button[role="option"][aria-label][aria-selected="true"]')).toHaveLength(1);
  expect(container.querySelector('button[role="option"][aria-label][aria-selected="true"]')).toHaveAccessibleName(
    expect.stringContaining(`Boundary Model (${expected})`),
  );
  expect(picker).toHaveAccessibleName("Model: Boundary Model");
  expect(screen.queryByRole("alert")).toBeNull();
  expect(save).toBeEnabled();
  fireEvent.click(save);
  const result = await appears(() => container.querySelector('form button[type="submit"] ~ :is([role="status"], [role="alert"])'));
  const wire = { agent: "langgraph", credential_id: key.id, model: expected, picked_model: expected, agent_options: {} };
  expect(puts).toEqual([form === "role" ? {
    agent: null, credential_id: null, model: null, picked_model: null, agent_options: {}, roles: { triage: wire },
  } : wire]);
  expect(result).toHaveTextContent("Saved.");
  expect(reads).toHaveBeenCalledTimes(1);
  expect(roster.models).toHaveBeenCalledTimes(action === "click" ? 0 : 1);
  expect(search).not.toHaveBeenCalled();
});

/** The Alert triage card (2026-11-12): langgraph's only models are what the caller's API
 *  keys reach, so the picker reads the plugin roster, offers the key and saves the pick. */
it("picks a graph harness on an API key the gateway can call", async () => {
  const user = userEvent.setup();
  const triage = {
    agent: "langgraph",
    model: "anthropic/claude-haiku-5-5",
    credentialId: ANTHROPIC_KEY_ID,
    agentOptions: {},
    pickedModel: "anthropic/claude-haiku-5-5",
  };
  const unpicked = { agent: null, model: null, credentialId: null, agentOptions: {}, pickedModel: null };
  const roled: pluginsApi.PluginSettings = {
    ...UNSET,
    plugin: "alert-triage",
    title: "Alert triage",
    launch: "admins",
    clis: ["langgraph"],
    roles: [
      { role: "triage", clis: ["langgraph"], ...triage, gateway: "litellm" },
      { role: "reviewer", clis: ["langgraph"], ...unpicked },
    ],
  };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([roled]);
  const save = vi.spyOn(pluginsApi, "savePluginSettings").mockResolvedValue(roled);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([ANTHROPIC_KEY]);
  vi.spyOn(api, "fetchCredentialModels").mockResolvedValue(ANTHROPIC_LISTING);
  const roster = stubAgentRoster({ items: [LANGGRAPH_ROSTER] });
  nav.go("/settings?section=plugins&plugin=alert-triage");
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const saved = await screen.findByRole("group", { name: "How the triage role runs" });
  expect(await within(saved).findByRole("combobox", { name: "Credential / route" })).toHaveDisplayValue(/anthropic_api_key_main/);
  const triagePicker = await openPicker(user, within(saved));
  expect(await triagePicker.choices.findByRole("option", { name: /Claude Haiku 5\.5/, selected: true })).toBeInTheDocument();
  await user.keyboard("{Escape}");
  const reviewer = screen.getByRole("group", { name: "How the reviewer role runs" });
  await pickHarness(user, "langgraph", within(reviewer));
  expect(await within(reviewer).findByRole("combobox", { name: "Credential / route" })).toHaveDisplayValue(/anthropic_api_key_main/);
  const picker = await openPicker(user, within(reviewer));
  await user.click(await picker.choices.findByRole("option", { name: /Claude Sonnet 5\.5/ }));
  await user.click(screen.getByRole("button", { name: "Save" }));

  expect(save).toHaveBeenCalledWith("alert-triage", {
    launch: "admins",
    agent: null,
    model: null,
    credentialId: null,
    agentOptions: {},
    pickedModel: null,
    rolePicks: {
      triage,
      reviewer: { ...triage, model: "anthropic/claude-sonnet-5-5", pickedModel: "anthropic/claude-sonnet-5-5" },
    },
  });
  // Both reads ask for the roster a plugin's pick is judged by, not a trial's, and the
  // card's read names its own key, whose models a read lists only when named (#1784).
  expect(roster.verdicts).toHaveBeenCalledWith(expect.anything(), true);
  expect(roster.models).toHaveBeenCalledWith(
    "langgraph", expect.anything(), undefined, true, [ANTHROPIC_KEY_ID]);
});

/** A saved pick its key no longer lists stays blocked, and the card says which key lacks it (PR 2688 r1). */
it("names the model a saved pick's key does not list", async () => {
  const triage = {
    agent: "langgraph",
    model: "anthropic/claude-opus-5-5",
    credentialId: ANTHROPIC_KEY_ID,
    agentOptions: {},
    pickedModel: "anthropic/claude-opus-5-5",
  };
  const roled: pluginsApi.PluginSettings = {
    ...UNSET,
    plugin: "alert-triage",
    title: "Alert triage",
    launch: "admins",
    clis: ["langgraph"],
    roles: [{ role: "triage", clis: ["langgraph"], ...triage, gateway: "litellm" }],
  };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([roled]);
  const save = vi.spyOn(pluginsApi, "savePluginSettings").mockResolvedValue(roled);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([ANTHROPIC_KEY]);
  vi.spyOn(api, "fetchCredentialModels").mockResolvedValue(ANTHROPIC_LISTING);
  stubAgentRoster({ items: [LANGGRAPH_ROSTER] });
  nav.go("/settings?section=plugins&plugin=alert-triage");
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const saved = await screen.findByRole("group", { name: "How the triage role runs" });
  expect(
    await within(saved).findByText(
      "anthropic_api_key_main does not offer anthropic/claude-opus-5-5; pick a model it lists or another key.",
    ),
  ).toBeInTheDocument();
  // The refused pick also blocks Save, so it cannot be stored again (PR 2688 r5).
  const button = screen.getByRole("button", { name: "Save" });
  expect(button).toBeDisabled();
  await userEvent.click(button);
  expect(save).not.toHaveBeenCalled();
});

const SPARE_KEY_ID = "5c1d3a40-7b2e-4e0f-9a64-3f0b8e2d1c77";

/** A saved pick lists its own key's models on open; the harness's other key and the catalog
 *  search wait for the viewer (STA-866). */
it("reads only the saved pick's key on open and sends no catalog search", async () => {
  const triage = {
    agent: "langgraph",
    model: "anthropic/claude-haiku-5-5",
    credentialId: ANTHROPIC_KEY_ID,
    agentOptions: {},
    pickedModel: "anthropic/claude-haiku-5-5",
  };
  const roled: pluginsApi.PluginSettings = {
    ...UNSET,
    plugin: "alert-triage",
    title: "Alert triage",
    launch: "admins",
    clis: ["langgraph"],
    roles: [{ role: "triage", clis: ["langgraph"], ...triage, gateway: "litellm" }],
  };
  const spare: Credential = { ...ANTHROPIC_KEY, id: SPARE_KEY_ID, label: "anthropic_api_key_spare", isDefault: false };
  const twoKeys: AgentRosterEntry = {
    ...LANGGRAPH_ROSTER,
    modelRoutes: [
      ...LANGGRAPH_ROSTER.modelRoutes!,
      {
        provider: "anthropic",
        credentialId: SPARE_KEY_ID,
        credentialLabel: "anthropic_api_key_spare",
        gateway: "litellm",
        catalog: { state: "gateway_proven", choices: ["anthropic/claude-haiku-5-5"], freshness: "fresh" },
      },
    ],
  };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([roled]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([ANTHROPIC_KEY, spare]);
  const listings = vi.spyOn(api, "fetchCredentialModels").mockResolvedValue(ANTHROPIC_LISTING);
  const search = vi
    .spyOn(api, "fetchOpenRouterModelSearch")
    .mockResolvedValue({ items: [], total: 0, limit: 20, offset: 0, providerTotal: 0 });
  stubAgentRoster({ items: [twoKeys] });
  nav.go("/settings?section=plugins&plugin=alert-triage");
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const saved = await screen.findByRole("group", { name: "How the triage role runs" });
  const { choices } = await openPicker(userEvent.setup(), within(saved));
  expect(await choices.findByRole("option", { name: /Claude Haiku 5\.5/, selected: true })).toBeInTheDocument();
  // Past the combobox's own 250 ms debounce, which is when an on-open search would go out.
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 400)); });

  expect(listings.mock.calls.map(([id]) => id)).toEqual([ANTHROPIC_KEY_ID]);
  expect(search).not.toHaveBeenCalled();
});

/** A triage pick on a key the caller no longer holds, with the same model listed under another. */
function renderGoneKeyPick() {
  const gone = {
    agent: "langgraph",
    model: "anthropic/claude-haiku-5-5",
    pickedModel: "anthropic/claude-haiku-5-5",
    credentialId: SPARE_KEY_ID,
    agentOptions: {},
  };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([{
    ...UNSET, plugin: "alert-triage", title: "Alert triage", launch: "admins", clis: ["langgraph"],
    roles: [{ role: "triage", clis: ["langgraph"], ...gone, gateway: "litellm" }],
  }]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([ANTHROPIC_KEY]);
  vi.spyOn(api, "fetchCredentialModels").mockResolvedValue(ANTHROPIC_LISTING);
  stubAgentRoster({ items: [LANGGRAPH_ROSTER] });
  nav.go("/settings?section=plugins&plugin=alert-triage");
  return renderPage();
}

/** Breaks caught: a route's row reading as the saved pick once the pick's key is gone. */
it("marks no model row for a pick whose key is gone", async () => {
  const user = userEvent.setup();
  renderGoneKeyPick();

  const saved = await screen.findByRole("group", { name: "How the triage role runs" });
  const { choices } = await openPicker(user, within(saved));
  const models = () => choices.getAllByRole("option").filter((row) => row.hasAttribute("aria-label"));
  await waitFor(() => expect(models().map((row) => row.getAttribute("aria-label"))).toContainEqual(
    expect.stringContaining("OpenRouter · owner's key")));
  expect(models().filter((row) => row.getAttribute("aria-selected") === "true")).toEqual([]);
});

/** A saved key that is gone leaves the pick's model listed under the caller's other key, unmarked.
 *  Breaks caught: that row doing nothing because its model is the saved one (Codex, PR 4424). */
it("moves a gateway pick whose key is gone onto the same model under another key", async () => {
  const user = userEvent.setup();
  const save = vi.spyOn(pluginsApi, "savePluginSettings").mockImplementation(async () => UNSET);
  renderGoneKeyPick();

  const saved = await screen.findByRole("group", { name: "How the triage role runs" });
  const { choices } = await openPicker(user, within(saved));
  const row = await choices.findByRole("option", { name: /^anthropic\/claude-haiku-5-5 .*anthropic_api_key_main/ });
  expect(row).toHaveAttribute("aria-selected", "false");
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  await user.click(row);
  expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  await user.click(screen.getByRole("button", { name: "Save" }));

  await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
  expect(save.mock.calls[0]![1]).toMatchObject({ rolePicks: { triage: { credentialId: ANTHROPIC_KEY_ID, model: "anthropic/claude-haiku-5-5" } } });
});

const PROXY_MODEL: AgentCatalogModel = {
  ...AGY_MODEL, providerModelId: "gpt-6-luna", harborModelName: "openai/gpt-6-luna", displayName: "GPT 6 Luna",
  isFree: false, provider: "openai",
};

const PROXY_CREDENTIAL: Credential = {
  ...ANTHROPIC_KEY, id: SPARE_KEY_ID, provider: "openai", kind: "api_proxy", label: "team_cli_proxy",
  fingerprint: "proxy-fixture-fingerprint", isDefault: false, listsModels: true,
};

/** A CLI that takes no sign-in, as `GET /agents?plugin_picks=true` answered OpenCode and Pi on
 *  2026-12-22: a CLI API proxy as a credential, an API key as a gateway route. */
const onProxyOrKey = (name: "opencode" | "pi" | "claude-code" | "codex"): AgentRosterEntry => ({
  ...LANGGRAPH_ROSTER,
  name,
  credentialChoiceRequired: true,
  credentialChoices: [{
    credentialId: PROXY_CREDENTIAL.id, provider: "openai", kind: "api_proxy", source: "byo_api_key",
    label: PROXY_CREDENTIAL.label, preferred: false,
    modelCatalog: { state: "credential_derived", freshness: "fresh", choices: [PROXY_MODEL.harborModelName], models: [PROXY_MODEL] },
  }],
  launchOptions: [{ name: "reasoning_effort", kind: "enum", choices: ["low", "medium", "high"], source: "cli_flag", required: true, gatewayProviders: ["openai", "anthropic"] }],
  routing: {
    classification: "shared-routing", routingMechanism: "resolved_model_connection", acceptedProviders: ["anthropic", "openai"],
    modelNameSeparator: "/", credentialChannel: "model_connection", sourceSha256: "cli-fixture", evidenceFreshness: "fresh",
  },
  modelRoutes: [{ ...LANGGRAPH_ROSTER.modelRoutes![0]!, catalog: { state: "gateway_proven", freshness: "fresh", choices: ["anthropic/claude-haiku-5-5"] } }],
});

const PROXY_LISTING: api.CredentialModelListing = { total: 1, freshness: "fresh", items: [PROXY_MODEL] };
/** An Anthropic key's list as the API answered it on 2026-12-22: a provider and no levels. */
const KEY_LISTING: api.CredentialModelListing = {
  ...ANTHROPIC_LISTING, items: ANTHROPIC_LISTING.items.map((item) => ({ ...item, provider: "anthropic" })),
};

const ON_PROXY = { routeValue: PROXY_CREDENTIAL.id, routeLabel: /team_cli_proxy — /, model: /GPT 6 Luna/, shown: "GPT 6 Luna", gateway: null,
  pick: { credentialId: PROXY_CREDENTIAL.id, model: "openai/gpt-6-luna", pickedModel: "gpt-6-luna" } };
const ON_KEY = { routeValue: `byok:${ANTHROPIC_KEY_ID}`, routeLabel: /^Anthropic · anthropic_api_key_main/, model: /Claude Haiku 5\.5/, shown: "Claude Haiku 5.5", gateway: "litellm" as const,
  pick: { credentialId: ANTHROPIC_KEY_ID, model: "anthropic/claude-haiku-5-5", pickedModel: "anthropic/claude-haiku-5-5" } };

/** Open Code Review's card with OpenCode and Pi (STA-1427). Breaks caught: a pick of either that saves
 *  another credential, model or effort, or a saved one the card can't show again. */
it.each([
  { cli: "opencode", ...ON_PROXY },
  { cli: "opencode", ...ON_KEY },
  { cli: "pi", ...ON_PROXY },
  { cli: "pi", ...ON_KEY },
] as const)("saves and shows again $cli picked on $shown", async ({ cli, routeValue, routeLabel, model, shown, gateway, pick }) => {
  const user = userEvent.setup();
  const role = { role: "reviewer", clis: ["opencode", "pi"], agent: null, model: null, pickedModel: null, credentialId: null, agentOptions: {} };
  let card: pluginsApi.PluginSettings = {
    ...UNSET, plugin: "open-code-review", title: "Open Code Review", external: true, launch: "admins", clis: role.clis, roles: [role],
  };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockImplementation(async () => [card]);
  const save = vi.spyOn(pluginsApi, "savePluginSettings").mockImplementation(async (_name, write) => {
    card = { ...card, roles: [{ ...role, ...write.rolePicks!.reviewer!, gateway }] };
    return card;
  });
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([PROXY_CREDENTIAL, { ...ANTHROPIC_KEY, listsModels: true }]);
  vi.spyOn(api, "fetchCredentialModels").mockImplementation(async (id) => id === PROXY_CREDENTIAL.id
    ? PROXY_LISTING
    : KEY_LISTING);
  stubAgentRoster({ items: [onProxyOrKey("opencode"), onProxyOrKey("pi")] });
  identityStore.setIdentity(identityStore.PRESETS.admin);
  nav.go("/settings?section=plugins&plugin=open-code-review");
  const first = renderPage();

  const reviewer = await screen.findByRole("group", { name: "How the reviewer role runs" });
  await pickHarness(user, cli, within(reviewer));
  const route = await within(reviewer).findByRole("combobox", { name: "Credential / route" });
  await user.selectOptions(route, routeValue);
  await waitFor(() => expect(route).toHaveDisplayValue(routeLabel));
  const { button, choices } = await openPicker(user, within(reviewer));
  await user.click(await choices.findByRole("option", { name: model }));
  await waitFor(() => expect(button).toHaveAccessibleName(`Model: ${shown}`));
  await user.selectOptions(screen.getByRole("combobox", { name: `${cli} reasoning effort` }), "low");
  await user.click(screen.getByRole("button", { name: "Save" }));

  expect(save).toHaveBeenCalledWith("open-code-review", expect.objectContaining({
    rolePicks: { reviewer: { agent: cli, ...pick, agentOptions: { reasoning_effort: "low" } } },
  }));
  expect(await screen.findByText("Saved.")).toBeInTheDocument();

  first.unmount();
  renderPage();
  expect(await screen.findByRole("combobox", { name: "Credential / route" })).toHaveDisplayValue(routeLabel);
  expect(await screen.findByRole("button", { name: `Model: ${shown}` })).toBeInTheDocument();
  expect(screen.getByRole("combobox", { name: "Harness" })).toHaveValue(cli);
  expect(screen.getByRole("combobox", { name: `${cli} reasoning effort` })).toHaveValue("low");
});

/** Open Code Review's card with OpenCode saved on the proxy; `land` lets the read of Pi, held until then, answer. */
function renderSavedOpenCode() {
  const role = { role: "reviewer", clis: ["opencode", "pi", "claude-code"], agent: "opencode", agentOptions: { reasoning_effort: "high" }, ...ON_PROXY.pick };
  const card: pluginsApi.PluginSettings = {
    ...UNSET, plugin: "open-code-review", title: "Open Code Review", external: true, launch: "admins", clis: role.clis, roles: [role],
  };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([card]);
  const save = vi.spyOn(pluginsApi, "savePluginSettings").mockResolvedValue(card);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([PROXY_CREDENTIAL]);
  vi.spyOn(api, "fetchCredentialModels").mockResolvedValue(PROXY_LISTING);
  const roster = stubAgentRoster({ items: [onProxyOrKey("opencode"), onProxyOrKey("pi"), onProxyOrKey("claude-code")] });
  const answer = roster.models.getMockImplementation()!;
  const { promise: held, resolve: land } = Promise.withResolvers<void>();
  roster.models.mockImplementation(async (name, ...rest) => {
    if (name === "pi") await held;
    return answer(name, ...rest);
  });
  nav.go("/settings?section=plugins&plugin=open-code-review");
  renderPage();
  return { save, land };
}

/** Picks the proxy's model: its list is sorted by letter, so none is picked for the person. */
async function pickProxyModel(user: ReturnType<typeof userEvent.setup>) {
  await user.click(await screen.findByRole("button", { name: /^Model: / }));
  await user.click(screen.getByRole("option", { name: ON_PROXY.model }));
}

/** STA-1497. Breaks caught: a card with no harness box, a box that drops back to the old harness while
 *  the new one loads, and a Save pressed meanwhile storing the old one. */
it("switches a saved card's harness in its own box, and holds Save until the new one has loaded", async () => {
  const user = userEvent.setup();
  const { save, land } = renderSavedOpenCode();
  const harness = await screen.findByRole("combobox", { name: "Harness" });
  await waitFor(() => expect(harness).toHaveValue("opencode"));

  await user.selectOptions(harness, "pi");

  expect(harness).toHaveValue("pi");
  expect(screen.getByRole("status")).toHaveTextContent("loading pi models…");
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  await act(async () => land());
  await pickProxyModel(user);
  await user.selectOptions(await screen.findByRole("combobox", { name: "pi reasoning effort" }), "low");
  expect(harness).toHaveValue("pi");
  await user.click(screen.getByRole("button", { name: "Save" }));

  expect(save).toHaveBeenCalledWith("open-code-review", expect.objectContaining({
    rolePicks: { reviewer: { agent: "pi", ...ON_PROXY.pick, agentOptions: { reasoning_effort: "low" } } },
  }));
});

/** Breaks caught: a slow harness the person has left still holding Save and the drop-down, or landing
 *  over the one picked after it. */
it("lets go of a harness still loading once another is picked", async () => {
  const user = userEvent.setup();
  const { save, land } = renderSavedOpenCode();
  const harness = await screen.findByRole("combobox", { name: "Harness" });
  await waitFor(() => expect(harness).toHaveValue("opencode"));
  await user.selectOptions(harness, "pi");

  await user.selectOptions(harness, "claude-code");
  await pickProxyModel(user);
  await user.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "low");
  expect(screen.queryByText("loading pi models…")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: /^Model: / })).toBeEnabled();
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(save).toHaveBeenCalledWith("open-code-review", expect.objectContaining({
    rolePicks: { reviewer: { agent: "claude-code", ...ON_PROXY.pick, agentOptions: { reasoning_effort: "low" } } },
  }));
  await act(async () => land());
  expect(harness).toHaveValue("claude-code");
});

/** Breaks caught: going back to the saved harness mid-load rebuilding its model or effort, or the
 *  dropped pick landing anyway. */
it("keeps the saved pick whole when its harness is picked back before the other has loaded", async () => {
  const user = userEvent.setup();
  const { save, land } = renderSavedOpenCode();
  const harness = await screen.findByRole("combobox", { name: "Harness" });
  await waitFor(() => expect(harness).toHaveValue("opencode"));
  await user.selectOptions(harness, "pi");

  await user.selectOptions(harness, "opencode");
  expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  await act(async () => land());

  expect(harness).toHaveValue("opencode");
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(save).toHaveBeenCalledWith("open-code-review", expect.objectContaining({
    rolePicks: { reviewer: { agent: "opencode", ...ON_PROXY.pick, agentOptions: { reasoning_effort: "high" } } },
  }));
});

const REFINEMENT_LINEAR_KEY = "70000000-0000-4000-8000-000000000001";

/** Open the saved Codex pick and hold the first read for the alternate harness. */
function renderRefinementWithHeldHarness() {
  const clis = ["claude-code", "codex", "antigravity-cli"];
  const role = { role: "agent", clis, agent: "codex", agentOptions: { reasoning_effort: "high" }, ...ON_PROXY.pick };
  const card: pluginsApi.PluginSettings = {
    ...UNSET, plugin: "workflow-refinement", title: "Workflow refinement", external: true,
    ownPicks: true, clis, roles: [role],
    serviceCredentials: [{ name: "linear", title: "Linear key", provider: "linear", kinds: ["api_key"] }],
    serviceCredentialPicks: {},
  };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([card]);
  const save = vi.spyOn(pluginsApi, "savePluginSettings").mockResolvedValue(card);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([PROXY_CREDENTIAL, {
    id: REFINEMENT_LINEAR_KEY, provider: "linear", kind: "api_key", label: "linear_main",
    fingerprint: "linear-fixture", hint: "…made", credentialSource: "byo_api_key", health: "valid",
    usable: true, isDefault: false, createdAt: "2026-12-26T00:00:00Z",
  }]);
  vi.spyOn(api, "fetchCredentialModels").mockResolvedValue(PROXY_LISTING);
  const roster = stubAgentRoster({ items: [onProxyOrKey("codex"), onProxyOrKey("claude-code"), AGY_ROSTER] });
  const reply = roster.models.getMockImplementation()!;
  const { promise: held, resolve: land } = Promise.withResolvers<"loaded" | "failed">();
  roster.models.mockImplementation(async (name, ...rest) => {
    if (name === "claude-code" && await held === "failed") throw new Error("roster unavailable");
    return reply(name, ...rest);
  });
  nav.go("/settings?section=plugins&plugin=workflow-refinement");
  renderPage();
  return { save, land };
}

it.each(["Linear key", "access switch"] as const)(
  "holds an edited %s until the pending refinement harness can be saved with it",
  async (edit) => {
    const user = userEvent.setup();
    const { save, land } = renderRefinementWithHeldHarness();
    const harness = await screen.findByRole("combobox", { name: "Harness" });
    await waitFor(() => expect(harness).toHaveValue("codex"));
    if (edit === "Linear key") {
      const linear = screen.getByRole("combobox", { name: "Linear key" });
      await within(linear).findByRole("option", { name: "linear_main" });
      await user.selectOptions(linear, REFINEMENT_LINEAR_KEY);
    } else {
      await user.selectOptions(screen.getByRole("combobox", { name: "Who can use it" }), "admins");
    }
    const button = screen.getByRole("button", { name: "Save" });
    expect(button).toBeEnabled();

    await user.selectOptions(harness, "claude-code");
    expect(harness).toHaveValue("claude-code");
    expect(screen.getByText("loading claude-code models…", { selector: '[role="status"]' })).toBeInTheDocument();
    expect(button).toBeDisabled();
    await user.click(button);
    expect(save).not.toHaveBeenCalled();

    await act(async () => land("loaded"));
    await pickProxyModel(user);
    await user.selectOptions(await screen.findByRole("combobox", { name: "claude-code reasoning effort" }), "low");
    await user.click(button);
    expect(save).toHaveBeenCalledExactlyOnceWith("workflow-refinement", {
      ...(edit === "Linear key" ? { serviceCredentialPicks: { linear: REFINEMENT_LINEAR_KEY } }
        : { launch: "admins", serviceCredentialPicks: {} }),
      rolePicks: { agent: { agent: "claude-code", ...ON_PROXY.pick, agentOptions: { reasoning_effort: "low" } } },
    });
  },
);

it.each(["cancelled", "failed"] as const)("keeps the saved model when a pending refinement harness is %s", async (result) => {
  const user = userEvent.setup();
  const { save, land } = renderRefinementWithHeldHarness();
  const harness = await screen.findByRole("combobox", { name: "Harness" });
  await waitFor(() => expect(harness).toHaveValue("codex"));
  const linear = screen.getByRole("combobox", { name: "Linear key" });
  await within(linear).findByRole("option", { name: "linear_main" });
  await user.selectOptions(linear, REFINEMENT_LINEAR_KEY);
  await user.selectOptions(harness, "claude-code");

  if (result === "cancelled") await user.selectOptions(harness, "codex");
  await act(async () => land(result === "failed" ? "failed" : "loaded"));
  if (result === "failed") expect(await screen.findByText("claude-code: roster unavailable")).toBeInTheDocument();
  expect(harness).toHaveValue("codex");
  expect(screen.getByRole("combobox", { name: "codex reasoning effort" })).toHaveValue("high");
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(save).toHaveBeenCalledExactlyOnceWith("workflow-refinement", {
    serviceCredentialPicks: { linear: REFINEMENT_LINEAR_KEY },
  });
});

/** Harbor refuses a level a key's list doesn't name, so its card must not offer one the plugin cards do. */
it("offers no effort on a Harbor checks key pick whose model lists none", async () => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(pluginsApi, "fetchOwnPluginPicks").mockResolvedValue([]);
  vi.spyOn(pluginsApi, "fetchHarborChecksPick").mockResolvedValue({
    ...NO_CHECKER, clis: ["claude-code"], agent: "claude-code", gateway: "litellm", ...ON_KEY.pick,
  });
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([{ ...ANTHROPIC_KEY, listsModels: true }]);
  vi.spyOn(api, "fetchCredentialModels").mockResolvedValue(KEY_LISTING);
  stubAgentRoster({ items: [onProxyOrKey("claude-code")] });
  nav.go("/settings?section=plugins&plugin=harbor-checks");
  renderPage();

  expect(await screen.findByRole("combobox", { name: "Credential / route" })).toHaveDisplayValue(ON_KEY.routeLabel);
  expect(await screen.findByRole("button", { name: `Model: ${ON_KEY.shown}` })).toBeInTheDocument();
  expect(screen.queryByRole("combobox", { name: "claude-code reasoning effort" })).not.toBeInTheDocument();
});

/** A stored langgraph card carries either the whole key list or the first page and a total. */
function serveLanggraphCard(key: Credential, choices: string[], listing: Record<string, unknown>[] | number, userId = "dev-admin") {
  const card = {
    row: {
      name: "langgraph", state: "available", credential_provider: null, credential_kinds: [],
      satisfying_credential_id: null, satisfying_credential_source: null, reason: null,
      routing: {
        classification: "unproven", routing_mechanism: "undetermined", accepted_providers: [],
        model_name_separator: "/", credential_channel: "undetermined", source_sha256: "langgraph-fixture",
        gateway_blocker: null, gateway_smoke_proven: false, gateway_smoke_model: null,
        evidence_freshness: "fresh", evidence_error: null,
      },
      model_catalog: { state: "unknown", choices: [] },
      model_routes: [{
        provider: key.provider, credential_id: key.id, credential_label: key.label, gateway: "litellm",
        catalog: {
          state: "gateway_proven", choices, freshness: "fresh",
          ...(typeof listing === "number" ? { provider_total: listing, truncated: true }
            : { provider_total: listing.length, truncated: false, models: listing }),
        },
      }],
    },
    shared_models: {},
    credential_ids: [key.id],
  };
  zeroCards.answer = [{ userId, dirtyVersion: null, arrivedAt: Date.now(), cards: [{ userId, harness: "langgraph", card }] }];
}

it("keeps opposite saved spellings on two roles sharing one whole key list", async () => {
  const key = { ...ANTHROPIC_KEY, provider: "openrouter", label: "OR-fixture" };
  serveLanggraphCard(key, [BARE], [{
    provider_model_id: BARE, harbor_model_name: QUALIFIED, provider: "openrouter",
    display_name: "Shared model", is_free: false, available: true,
  }]);
  const roles = [["triage", BARE], ["reviewer", QUALIFIED]];
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([{
    ...UNSET, plugin: "alert-triage", launch: "admins", clis: ["langgraph"], roles: roles.map(([role, model]) => ({
      role, agent: "langgraph", clis: ["langgraph"], gateway: "litellm", model, pickedModel: model,
      credentialId: key.id, agentOptions: {},
    })),
  }]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([key]);
  const listings = vi.spyOn(api, "fetchCredentialModels").mockResolvedValue({ items: [], total: 0, freshness: "fresh" });
  const roster = stubAgentRoster({ items: [LANGGRAPH_ROSTER] });
  nav.go("/settings?section=plugins&plugin=alert-triage");
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <Plugins />
  </QueryClientProvider>);
  for (const [role, id] of roles) {
    const group = await appears(() => screen.queryByRole("group", { name: `How the ${role} role runs` }));
    const option = await appears(() => group.querySelector('button[role="option"][aria-label^="Shared model ("]'));
    expect(option).toHaveAttribute("aria-selected", "true");
    expect(option).toHaveAccessibleName(expect.stringContaining(`(${id})`));
    expect(within(group).queryByRole("alert")).toBeNull();
  }
  // A repeated id points one role's label or control at another role's list.
  const ids = [...document.querySelectorAll("[id]")].map((element) => element.id);
  expect(ids).toEqual([...new Set(ids)]);
  expect(listings).not.toHaveBeenCalled();
  expect(roster.models).not.toHaveBeenCalled();
});

/** A card carries the whole list of the key its picks name, so two roles on that key open on
 *  their models with no listing read, and a listed but unavailable pick is refused at once (STA-872). */
it("opens two roles on a card's whole key list with no listing read", async () => {
  const triage = {
    agent: "langgraph",
    model: "anthropic/claude-haiku-5-5",
    credentialId: ANTHROPIC_KEY_ID,
    agentOptions: {},
    pickedModel: "anthropic/claude-haiku-5-5",
  };
  const reviewer = { ...triage, model: "anthropic/claude-sonnet-5-5", pickedModel: "anthropic/claude-sonnet-5-5" };
  const roled: pluginsApi.PluginSettings = {
    ...UNSET,
    plugin: "alert-triage",
    title: "Alert triage",
    launch: "admins",
    clis: ["langgraph"],
    roles: [
      { role: "triage", clis: ["langgraph"], ...triage, gateway: "litellm" },
      { role: "reviewer", clis: ["langgraph"], ...reviewer, gateway: "litellm" },
    ],
  };
  // The stored card as Zero serves it: the key's route holds each model under its choice id.
  const [haiku, sonnet] = ANTHROPIC_LISTING.items;
  const stored = (model: AgentCatalogModel, available = true) => ({
    provider_model_id: model.harborModelName,
    harbor_model_name: model.harborModelName,
    display_name: model.displayName,
    is_free: false,
    available,
    ...(available ? {} : { availability_reason: "provider_unavailable" }),
  });
  serveLanggraphCard(ANTHROPIC_KEY, [haiku.harborModelName, sonnet.harborModelName], [stored(haiku), stored(sonnet, false)]);
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([roled]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([ANTHROPIC_KEY]);
  const listings = vi.spyOn(api, "fetchCredentialModels").mockResolvedValue(ANTHROPIC_LISTING);
  const roster = stubAgentRoster({ items: [LANGGRAPH_ROSTER] });
  nav.go("/settings?section=plugins&plugin=alert-triage");
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const saved = await appears(() => screen.queryByRole("group", { name: "How the triage role runs" }));
  fireEvent.click(await appears(() => within(saved).queryByRole("button", { name: /^Model: / })));
  expect(await appears(() => within(saved).queryByRole("option", { name: /Claude Haiku 5\.5/, selected: true }))).toBeInTheDocument();
  const unavailable = screen.getByRole("group", { name: "How the reviewer role runs" });
  expect(
    await appears(() => within(unavailable).queryByText(
      "anthropic_api_key_main does not offer anthropic/claude-sonnet-5-5; pick a model it lists or another key.",
    )),
  ).toBeInTheDocument();
  await act(async () => {});

  expect(within(saved).queryByRole("alert")).not.toBeInTheDocument();
  expect(listings).not.toHaveBeenCalled();
  expect(roster.models).not.toHaveBeenCalled();
});

/** In-app and external cards confirm a saved model at different times. */
it.each([false, true])("loads a saved plugin model with external=%s", async (external) => {
  const openRouterKeyId = "0e6f4b52-1f9d-4a38-8c1e-7d2a9b5c3e14";
  const openRouterKey: Credential = { ...ANTHROPIC_KEY, id: openRouterKeyId, provider: "openrouter", label: "openrouter_main" };
  const codex: AgentRosterEntry = {
    ...LANGGRAPH_ROSTER,
    name: "codex",
    credentialProvider: "openrouter",
    credentialKinds: ["api_key"],
    satisfyingCredentialId: openRouterKeyId,
    satisfyingCredentialSource: "byo_api_key",
    routing: { ...LANGGRAPH_ROSTER.routing, classification: "shared-routing", acceptedProviders: ["openrouter"], credentialChannel: "model_connection" },
    modelCatalog: {
      state: "credential_derived",
      choices: ["acme/one"],
      freshness: "fresh",
      models: [{ ...AGY_MODEL, providerModelId: "acme/one", harborModelName: "openrouter/acme/one", displayName: "acme/one" }],
    },
    modelRoutes: [],
  };
  const gone = { agent: "codex", model: "acme/gone", credentialId: openRouterKeyId, agentOptions: {}, pickedModel: "acme/gone" };
  const settings = external
    ? { ...UNSET, plugin: "code-review", title: "Code review", external: true, clis: ["codex"], roles: [{ role: "reviewer", clis: ["codex"], ...gone }] }
    : { ...UNSET, clis: ["codex"], ...gone };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([settings]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([openRouterKey]);
  const search = vi
    .spyOn(api, "fetchOpenRouterModelSearch")
    .mockResolvedValue({ items: [], total: 0, limit: 1, offset: 0, providerTotal: 0, freshness: "fresh" });
  stubAgentRoster({ items: [codex] });
  nav.go(`/settings?section=plugins&plugin=${settings.plugin}`);
  vi.useFakeTimers({ shouldAdvanceTime: true });
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const button = await screen.findByRole("button", { name: /^Model: / });
  await act(async () => { await vi.advanceTimersByTimeAsync(250); });
  if (external) {
    expect(search).toHaveBeenCalledTimes(1);
    expect(search).toHaveBeenCalledWith({ q: "acme/gone", limit: 1 });
    return;
  }
  expect(search).not.toHaveBeenCalled();

  fireEvent.click(button);
  fireEvent.change(screen.getByRole("searchbox", { name: "Search models" }), { target: { value: "acme" } });
  await act(async () => { await vi.advanceTimersByTimeAsync(250); });
  expect(search).toHaveBeenCalledTimes(1);
  expect(search).toHaveBeenCalledWith(
    { q: "acme", freeOnly: false, limit: 20, offset: 0 },
    expect.anything(),
  );
});

/** Alert triage saved on the anthropic key, switched onto a spare key whose own-key route is unread
 *  (no freshness or choices, as a stored card carries it); `listing` answers its listing read (STA-866). */
async function switchOntoUnreadSpareKey(spareProvider: "anthropic" | "openai", listing: () => Promise<api.CredentialModelListing>) {
  const user = userEvent.setup();
  const triage = {
    agent: "langgraph",
    model: "anthropic/claude-haiku-5-5",
    credentialId: ANTHROPIC_KEY_ID,
    agentOptions: {},
    pickedModel: "anthropic/claude-haiku-5-5",
  };
  const roled: pluginsApi.PluginSettings = {
    ...UNSET,
    plugin: "alert-triage",
    title: "Alert triage",
    launch: "admins",
    clis: ["langgraph"],
    roles: [{ role: "triage", clis: ["langgraph"], ...triage, gateway: "litellm" }],
  };
  const label = `${spareProvider}_api_key_spare`;
  const spare: Credential = { ...ANTHROPIC_KEY, id: SPARE_KEY_ID, provider: spareProvider, label, isDefault: false };
  const twoKeys: AgentRosterEntry = {
    ...LANGGRAPH_ROSTER,
    modelRoutes: [
      ...LANGGRAPH_ROSTER.modelRoutes!,
      { provider: spareProvider, credentialId: SPARE_KEY_ID, credentialLabel: label, gateway: "litellm", catalog: { state: "gateway_proven", choices: [] } },
    ],
  };
  vi.spyOn(api, "fetchCredentialModels").mockImplementation(async (id) => (id === SPARE_KEY_ID ? listing() : ANTHROPIC_LISTING));
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([roled]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([ANTHROPIC_KEY, spare]);
  stubAgentRoster({ items: [twoKeys] });
  nav.go("/settings?section=plugins&plugin=alert-triage");
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );
  const saved = await screen.findByRole("group", { name: "How the triage role runs" });
  const route = await within(saved).findByRole("combobox", { name: "Credential / route" });
  const { choices } = await openPicker(user, within(saved));
  await choices.findByRole("option", { name: /Claude Haiku 5\.5/, selected: true });
  await user.selectOptions(route, `byok:${SPARE_KEY_ID}`);
  return { saved, label };
}

/** A key's listing held until the test lets it land. */
function heldListing() {
  let land!: (listing: api.CredentialModelListing) => void;
  const held = new Promise<api.CredentialModelListing>((resolve) => { land = resolve; });
  return { held, land };
}

/** A switch onto a key whose list is still being read says the list has not loaded, then clears
 *  once the list offers the pick; Save waits meanwhile (STA-866, review finding 4). */
it("says a switched-to key's list has not loaded, then clears when it offers the pick", async () => {
  const { held, land } = heldListing();
  const { saved, label } = await switchOntoUnreadSpareKey("anthropic", () => held);

  expect(await within(saved).findByText(`${label}'s model list has not loaded; try again shortly or pick another key.`)).toBeInTheDocument();
  expect(saved).not.toHaveTextContent("does not offer");
  expect(saved).not.toHaveTextContent("not offered");
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();

  await act(async () => { land(ANTHROPIC_LISTING); });

  expect(saved).not.toHaveTextContent("has not loaded");
  expect(saved).not.toHaveTextContent("does not offer");
  expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
});

/** The same switch onto a key that really lacks the pick ends refused, naming the model. */
it("names the pick a switched-to key's list lacks once it has loaded", async () => {
  const { held, land } = heldListing();
  const { saved, label } = await switchOntoUnreadSpareKey("openai", () => held);
  expect(await within(saved).findByText(`${label}'s model list has not loaded; try again shortly or pick another key.`)).toBeInTheDocument();

  await act(async () => {
    land({ total: 1, freshness: "fresh", items: [{ ...AGY_MODEL, providerModelId: "gpt-5", harborModelName: "openai/gpt-5", displayName: "GPT 5", efforts: [], isFree: false }] });
  });

  expect(await within(saved).findByText(`${label} does not offer anthropic/claude-haiku-5-5; pick a model it lists or another key.`)).toBeInTheDocument();
  expect(saved).not.toHaveTextContent("has not loaded");
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
});

/** A listing the provider could not read is named by its own reason, never as an absent model. */
it("names the provider's reason when a switched-to key's list cannot be read", async () => {
  const { saved, label } = await switchOntoUnreadSpareKey("anthropic", async () => ({ total: 0, items: [], freshness: "unavailable", reason: "provider_timeout" }));

  expect(await within(saved).findByText(new RegExp(`^${label}: .*timed out`))).toBeInTheDocument();
  expect(saved).not.toHaveTextContent("does not offer");
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
});

/** A listing request that fails leaves the list unloaded, which stays true and keeps Save off. */
it("keeps saying the list has not loaded when a switched-to key's listing request fails", async () => {
  const { saved, label } = await switchOntoUnreadSpareKey("anthropic", async () => { throw new Error("offline"); });

  expect(await within(saved).findByText(`${label}'s model list has not loaded; try again shortly or pick another key.`)).toBeInTheDocument();
  expect(saved).not.toHaveTextContent("does not offer");
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
});

/** An admin opens a run under recent runs and saves one of its kept files. */
/** A plugin runs on the viewer's own sign-in or API key, so a harness whose gateway smoke
 *  is proven (codex's routing on 2026-11-12) still offers no platform-key route to pick. */
it("names a saved harness the plugin no longer offers", async () => {
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([{
    ...UNSET, clis: ["codex"], agent: "antigravity-cli", model: AGY_MODEL.harborModelName,
    credentialId: CREDENTIAL_ID, agentOptions: { reasoning_effort: "medium" }, pickedModel: AGY_MODEL.providerModelId,
  }]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([AGY_CREDENTIAL]);
  stubAgentRoster({ items: [AGY_ROSTER, { ...LANGGRAPH_ROSTER, name: "codex" }] });
  renderPage();

  const harness = await screen.findByRole("combobox", { name: "Harness" });
  await waitFor(() => expect(harness).toBeEnabled());
  expect(harness).toHaveDisplayValue("antigravity-cli — not offered");
});

it("offers a plugin pick no platform-key route", async () => {
  const user = userEvent.setup();
  const codex: AgentRosterEntry = {
    ...LANGGRAPH_ROSTER,
    name: "codex",
    routing: {
      classification: "subscription-cli",
      routingMechanism: "external_cli",
      acceptedProviders: ["openai"],
      modelNameSeparator: "/",
      credentialChannel: "model_connection",
      sourceSha256: "codex-fixture",
      gatewaySmokeProven: true,
      gatewaySmokeModel: "openrouter/inclusionai/ling-3.0-flash-fin:free",
      evidenceFreshness: "fresh",
    },
  };
  const unpicked: pluginsApi.PluginSettings = { ...UNSET, clis: ["codex"] };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([unpicked]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([ANTHROPIC_KEY]);
  vi.spyOn(api, "fetchCredentialModels").mockResolvedValue(ANTHROPIC_LISTING);
  const roster = stubAgentRoster({ items: [codex] });
  const respond = roster.verdicts.getMockImplementation()!;
  let releaseRoster!: () => void;
  const pendingRoster = new Promise<void>(/** Hold the roster until the loading state appears. */ (resolve) => { releaseRoster = resolve; });
  roster.verdicts.mockImplementation(/** Answer the roster after it is released. */ async (...args) => { await pendingRoster; return respond(...args); });
  nav.go(`/settings?section=plugins&plugin=${UNSET.plugin}`);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const harness = await screen.findByRole("combobox", { name: "Harness" });
  expect(harness).toBeDisabled();
  expect(harness).toHaveDisplayValue("loading harnesses…");
  await act(/** Let the roster fill the list. */ async () => releaseRoster());
  await pickHarness(user, "codex");
  const route = within(await screen.findByRole("combobox", { name: "Credential / route" }));
  expect(await route.findByRole("option", { name: /anthropic_api_key_main/ })).toBeInTheDocument();
  expect(route.queryByRole("option", { name: /owner's key/ })).not.toBeInTheDocument();
});

it("lists a plugin's recent runs and downloads a kept trace", async () => {
  const user = userEvent.setup();
  const analysisId = "7718d80d-9351-4edb-b264-0d892d36518c";
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([UNSET]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  vi.spyOn(pluginsApi, "fetchPluginRuns").mockResolvedValue([
    {
      analysisId,
      targetKind: "run_group",
      status: "ready",
      producer: "run-analysis@0.3.0",
      model: "openai/gpt-6.1-sol",
      error: null,
      createdAt: "2026-10-12T16:09:30Z",
    },
  ]);
  const files = vi
    .spyOn(pluginsApi, "fetchPluginRunFiles")
    .mockResolvedValue(["result.json", "traces/home/.codex/sessions/rollout-a.jsonl.trajectory.json"]);
  const blob = new Blob(["{}"]);
  const fetchFile = vi.spyOn(pluginsApi, "fetchPluginRunFile").mockResolvedValue({ filename: "x.json", blob });
  const saved = vi.spyOn(download, "saveBlob").mockImplementation(() => {});
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  await user.click(await screen.findByRole("button", { name: /run group.*gpt-6\.1-sol.*ready/ }));
  await user.click(await screen.findByRole("button", { name: "traces/home/.codex/sessions/rollout-a.jsonl.trajectory.json" }));

  expect(files).toHaveBeenCalledWith(analysisId, expect.anything());
  expect(fetchFile).toHaveBeenCalledWith(analysisId, "traces/home/.codex/sessions/rollout-a.jsonl.trajectory.json");
  expect(saved).toHaveBeenCalledWith("x.json", blob);
  expect(screen.getByRole("link", { name: "open the report" })).toHaveAttribute("href", `/benchmarks/analyses/${analysisId}`);

  const zip = new Blob(["PK"]);
  const fetchAll = vi.spyOn(pluginsApi, "fetchPluginRunArchive").mockResolvedValue({ filename: "run.zip", blob: zip });
  await user.click(screen.getByRole("button", { name: "download all (.zip)" }));

  expect(fetchAll).toHaveBeenCalledWith(analysisId);
  expect(saved).toHaveBeenCalledWith("run.zip", zip);
});

/** A chat plugin's card offers Everyone and lists every user's conversations, by name, with their traces. */
it("offers Everyone for a chat plugin, names each conversation's owner and downloads its ATIF", async () => {
  const user = userEvent.setup();
  const sessionId = "0f6e5c1a-2b7d-4c3e-9a41-6d2f8b7c9e10";
  const builder: pluginsApi.PluginSettings = { ...UNSET, plugin: "benchmark-builder", title: "Benchmark builder", conversational: true, launch: "admins" };
  const native = { index: 0, path: ".claude/projects/-work/0b9d7c1e.jsonl", format: "native", atifStatus: "converted", sizeBytes: 812 };
  const atif = { index: 1, path: ".claude/projects/-work/0b9d7c1e.jsonl.atif.json", format: "atif", atifStatus: null, sizeBytes: 640 };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([builder]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  const listed = vi.spyOn(pluginsApi, "fetchPluginConversations").mockResolvedValue([
    { sessionId, ownerId: "dev-contributor", status: "idle", agent: "claude-code", model: "claude-sonnet-5-5", error: null, createdAt: "2026-11-11T16:09:30Z", files: [native, atif] },
    { sessionId: "5a1d0c2e-7f3b-4e6a-8c9d-1b2a3c4d5e6f", ownerId: "dev-admin", status: "failed", agent: "codex", model: "gpt-6-luna", error: null, createdAt: "2026-11-10T10:00:00Z",
      files: [{ index: 0, path: ".codex/sessions/rollout-b.jsonl", format: "native", atifStatus: "failed", sizeBytes: 90 }] },
  ]);
  const blob = new Blob(["{}"]);
  const fetchFile = vi.spyOn(pluginsApi, "fetchPluginConversationFile").mockResolvedValue({ filename: "trace.json", blob });
  const saved = vi.spyOn(download, "saveBlob").mockImplementation(() => {});
  nav.go("/settings?section=plugins&plugin=benchmark-builder");
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const select = await screen.findByLabelText("Who can launch it");
  expect(within(select).getAllByRole("option").map((option) => option.textContent)).toEqual(["Everyone", "Admins only", "Off"]);
  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  expect(listed).toHaveBeenCalledWith("benchmark-builder", { limit: 51, cursor: undefined }, expect.anything());
  expect(pluginsApi.fetchPluginRuns).not.toHaveBeenCalled();

  await user.click(await within(panel).findByRole("button", { name: /Dev Contributor.*claude-sonnet-5-5.*idle/ }));
  expect(panel).not.toHaveTextContent(/dev-contributor|dev-admin/);
  expect(namesApi.fetchPersonNames).toHaveBeenCalledWith(["dev-admin", "dev-contributor"], expect.anything());
  expect(await within(panel).findByText("ATIF")).toBeInTheDocument();
  expect(within(panel).queryByRole("link", { name: "open the report" })).not.toBeInTheDocument();
  await user.click(within(panel).getByRole("button", { name: atif.path }));
  expect(fetchFile).toHaveBeenCalledWith(sessionId, atif);
  expect(saved).toHaveBeenCalledWith("trace.json", blob);

  await user.click(within(panel).getByRole("button", { name: /Unnamed.*gpt-6-luna.*failed/ }));
  expect(await within(panel).findByText("ATIF conversion failed")).toBeInTheDocument();
});

it("gives an admin one sign-in button per sign-in the plugin declares", async () => {
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([
    { ...UNSET, signIns: [{ name: "gmail", title: "Sign in to Gmail" }, { name: "github", title: "Sign in to GitHub" }] },
  ]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  vi.spyOn(pluginsApi, "fetchPluginRuns").mockResolvedValue([]);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const github = await screen.findByRole("link", { name: "Sign in to GitHub" });
  expect(github).toHaveAttribute("href", expect.stringMatching(/\/plugin-events\/[^/]+\/sign-in\/github$/));
  expect(github.className).toMatch(/inline-flex/);
  expect(screen.getByRole("link", { name: "Sign in to Gmail" })).toHaveAttribute(
    "href",
    expect.stringMatching(/\/sign-in\/gmail$/),
  );
});

/** Recent runs keep four wrapped summaries visible and expanded files inside the viewport. */
it("keeps recent runs in a four-row scroll viewport when a run is expanded", async () => {
  const user = userEvent.setup();
  const runIds = Array.from({ length: 6 }, (_, index) => "7718d80d-9351-4edb-b264-0d892d36518" + index);
  const heights = [30, 48, 36, 62, 44, 56];
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    if (this.hasAttribute("data-run-summary")) {
      const index = runIds.indexOf(this.closest("li")?.getAttribute("data-analysis-id") ?? "");
      return { height: heights[index] ?? 0 } as DOMRect;
    }
    return { height: 0 } as DOMRect;
  });
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([UNSET]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  vi.spyOn(pluginsApi, "fetchPluginRuns").mockResolvedValue(runIds.map((analysisId, index) => ({
    analysisId,
    targetKind: "run_group",
    status: "ready",
    producer: "run-analysis@0.3.0",
    model: "openai/gpt-6.1-sol",
    error: null,
    createdAt: new Date(Date.UTC(2026, 9, 18 - index)).toISOString(),
  })));
  vi.spyOn(pluginsApi, "fetchPluginRunFiles").mockResolvedValue(["result.json", "traces/long/session.trajectory.json"]);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const viewport = await screen.findByRole("region", { name: "Recent plugin runs for run-analysis" });
  expect(viewport).toHaveClass("min-w-0", "overflow-auto");
  expect(viewport).toHaveStyle({ maxHeight: "176px" });
  expect([...viewport.querySelectorAll("[data-analysis-id]")].map((row) => row.getAttribute("data-analysis-id"))).toEqual(runIds);

  await user.click(within(viewport).getAllByRole("button")[0]!);
  expect(await within(viewport).findByRole("button", { name: "result.json" })).toBeInTheDocument();
  expect(viewport).toHaveStyle({ maxHeight: "176px" });
  expect(within(viewport).getAllByRole("button", { name: /run group.*gpt-6\.1-sol.*ready/ })).toHaveLength(6);
});

it("pages recent plugin runs with Load more using cursor and alerts on page-two failure", async () => {
  const user = userEvent.setup();
  const page1 = Array.from({ length: 51 }, (_, index) => ({
    analysisId: `00000000-0000-4000-8000-${String(index + 1).padStart(12, "0")}`,
    targetKind: "jobs" as const,
    status: "ready" as const,
    producer: "alert-triage@0.1.0",
    model: "openai/gpt-6",
    error: null,
    createdAt: new Date(Date.UTC(2026, 10, 28, 12, 0, 59 - index)).toISOString(),
  }));
  const older = {
    analysisId: "99999999-9999-4999-8999-999999999999",
    targetKind: "jobs" as const,
    status: "ready" as const,
    producer: "alert-triage@0.1.0",
    model: "openai/gpt-6",
    error: null,
    createdAt: "2026-10-01T00:00:00Z",
  };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([UNSET]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  const runs = vi
    .spyOn(pluginsApi, "fetchPluginRuns")
    .mockResolvedValueOnce(page1)
    .mockRejectedValueOnce(new Error("page two unavailable"))
    .mockResolvedValueOnce([older]);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const panel = await screen.findByRole("region", { name: "Recent runs" });
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(50);

  await user.click(within(panel).getByRole("button", { name: "Load more" }));
  expect(await within(panel).findByRole("alert")).toHaveTextContent("Could not read the runs.");

  await user.click(within(panel).getByRole("button", { name: "Load more" }));
  await waitFor(() => expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(51));
  expect(runs).toHaveBeenNthCalledWith(
    2,
    "run-analysis",
    { limit: 51, cursor: `${page1[49].createdAt}|${page1[49].analysisId}` },
    expect.anything(),
  );
  expect(within(panel).queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
});

it("pages recent plugin conversations with Load more using cursor", async () => {
  const user = userEvent.setup();
  const builder: pluginsApi.PluginSettings = { ...UNSET, plugin: "benchmark-builder", title: "Benchmark builder", conversational: true, launch: "admins" };
  const page1 = Array.from({ length: 51 }, (_, index) => ({
    sessionId: `11111111-1111-4111-8111-${String(index + 1).padStart(12, "0")}`,
    ownerId: "dev-admin",
    status: "idle",
    agent: "codex",
    model: "gpt-6",
    error: null,
    createdAt: new Date(Date.UTC(2026, 10, 28, 12, 0, 59 - index)).toISOString(),
    files: [],
  }));
  const older = {
    sessionId: "88888888-8888-4888-8888-888888888888",
    ownerId: "dev-admin",
    status: "idle",
    agent: "codex",
    model: "gpt-6",
    error: null,
    createdAt: "2026-10-01T00:00:00Z",
    files: [],
  };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([builder]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  const convs = vi
    .spyOn(pluginsApi, "fetchPluginConversations")
    .mockResolvedValueOnce(page1)
    .mockResolvedValueOnce([older]);
  nav.go("/settings?section=plugins&plugin=benchmark-builder");
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(50);

  await user.click(within(panel).getByRole("button", { name: "Load more" }));
  await waitFor(() => expect(panel.querySelectorAll("li[data-plugin-run-row]")).toHaveLength(51));
  expect(convs).toHaveBeenNthCalledWith(
    2,
    "benchmark-builder",
    { limit: 51, cursor: `${page1[49].createdAt}|${page1[49].sessionId}` },
    expect.anything(),
  );
  expect(within(panel).queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
});

it("disables Load more while a background refetch of recent runs is in flight", async () => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  const page1: pluginsApi.PluginRun[] = Array.from({ length: 51 }, (_, index) => ({
    analysisId: `22222222-2222-4222-8222-${String(index + 1).padStart(12, "0")}`,
    targetKind: "event",
    status: "ready",
    producer: "run-analysis@0.19.0",
    model: "gpt-6",
    error: null,
    createdAt: new Date(Date.UTC(2026, 10, 28, 23 - index)).toISOString(),
  }));
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([UNSET]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  let resolveRefetch!: (rows: typeof page1) => void;
  vi.spyOn(pluginsApi, "fetchPluginRuns")
    .mockResolvedValueOnce(page1)
    .mockImplementationOnce(() => new Promise((resolve) => { resolveRefetch = resolve; }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  nav.go("/settings?section=plugins&plugin=run-analysis");
  render(
    <QueryClientProvider client={client}>
      <Plugins />
    </QueryClientProvider>,
  );
  const panel = await screen.findByRole("region", { name: "Recent runs" });
  expect(within(panel).getByRole("button", { name: "Load more" })).not.toBeDisabled();

  void client.invalidateQueries({ queryKey: ["settings", "plugins", "run-analysis", "runs"] });
  await waitFor(() => expect(within(panel).getByRole("button", { name: "Load more" })).toBeDisabled());
  resolveRefetch(page1);
  await waitFor(() => expect(within(panel).getByRole("button", { name: "Load more" })).not.toBeDisabled());
});

it("gives a non-admin the same card, on their own pick, with no switch and no recent runs", async () => {
  const user = userEvent.setup();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  const admins = vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([UNSET]);
  vi.spyOn(pluginsApi, "fetchOwnPluginPicks").mockResolvedValue([UNSET]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  const savedByAdmin = vi.spyOn(pluginsApi, "savePluginSettings").mockResolvedValue(UNSET);
  const saved = vi.spyOn(pluginsApi, "saveOwnPluginPick").mockResolvedValue(UNSET);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  expect(await screen.findByRole("group", { name: "How your runs are made" })).toBeInTheDocument();
  expect(screen.queryByLabelText("Who can launch it")).not.toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Recent runs" })).not.toBeInTheDocument();
  expect(pluginsApi.fetchPluginRuns).not.toHaveBeenCalled();
  expect(admins).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "Save" }));

  expect(saved).toHaveBeenCalledWith("run-analysis", {
    agent: null,
    model: null,
    credentialId: null,
    agentOptions: {},
    pickedModel: null,
  });
  expect(savedByAdmin).not.toHaveBeenCalled();
});

/** The page opens on one tile per plugin with its chips; a tile opens that plugin's page in
 *  the URL, and "← All plugins" returns to the tiles. */
it("shows each plugin as a tile that opens its own page", async () => {
  const user = userEvent.setup();
  const triage: pluginsApi.PluginSettings = {
    ...UNSET,
    plugin: "alert-triage",
    title: "Alert triage",
    description: "Triage an alert email.",
    launch: "admins",
    agent: "codex",
    model: "openai/gpt-6-luna",
    pickedModel: "gpt-6-luna",
    credentialId: CREDENTIAL_ID,
  };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([UNSET, triage]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  nav.go("/settings?section=plugins");
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const analysis = await screen.findByRole("button", { name: /Run analysis/ });
  const tiles = within(screen.getByRole("list")).getAllByRole("listitem");
  expect(tiles).toHaveLength(3);
  expect(tiles[0]).toContainElement(analysis);
  expect(within(tiles[1]).getByRole("button", { name: /Alert triage/ })).toBeVisible();
  expect(within(tiles[2]).getByRole("link", { name: /Harbor checks/ })).toHaveAttribute("href", "/settings?section=plugins&plugin=harbor-checks");
  expect(within(analysis).getByText("Everyone")).toBeInTheDocument();
  expect(within(analysis).getByText("Needs setup")).toBeInTheDocument();
  const tile = screen.getByRole("button", { name: /Alert triage/ });
  expect(within(tile).getByText("Admins only")).toBeInTheDocument();
  expect(within(tile).getByText("Set up")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Save" })).not.toBeInTheDocument();

  await user.click(tile);
  expect(nav.search().get("plugin")).toBe("alert-triage");
  expect(await screen.findByRole("heading", { name: "Alert triage" })).toBeInTheDocument();
  expect(screen.getByRole("form", { name: "Alert triage settings" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /Run analysis/ })).not.toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "← All plugins" }));
  expect(nav.search().get("plugin")).toBeNull();
  expect(await screen.findByRole("button", { name: /Run analysis/ })).toBeInTheDocument();
});

/** A plugin's badge takes the app's stable entity color for its name, as model chips do. */
it("colors each plugin's badge by the shared entity palette", async () => {
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([UNSET]);
  nav.go("/settings?section=plugins");
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const tile = await screen.findByRole("button", { name: /Run analysis/ });
  expect(tile.querySelector("[data-palette]")).toHaveAttribute("data-palette", paletteForEntity("plugin", "run-analysis"));
});

it("shows the tiles when the URL names a plugin the viewer cannot see", async () => {
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([UNSET]);
  nav.go("/settings?section=plugins&plugin=retired-plugin");
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  expect(await screen.findByRole("button", { name: /Run analysis/ })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Save" })).not.toBeInTheDocument();
});

it("shows the new person's Harbor checks pick after the signed-in person changes", async () => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(pluginsApi, "fetchOwnPluginPicks").mockResolvedValue([]);
  const pick = (credentialId: string) => ({
    ...NO_CHECKER,
    agent: "antigravity-cli",
    model: AGY_MODEL.harborModelName,
    credentialId,
    agentOptions: { reasoning_effort: "medium" },
    pickedModel: AGY_MODEL.providerModelId,
  });
  vi.spyOn(pluginsApi, "fetchHarborChecksPick").mockImplementation(async () =>
    pick(identityStore.getSnapshot().role === "admin" ? AGY_SECOND_CREDENTIAL_ID : CREDENTIAL_ID),
  );
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([AGY_CREDENTIAL, AGY_SECOND_CREDENTIAL]);
  stubAgentRoster({ items: [AGY_ROSTER] });
  nav.go("/settings?section=plugins&plugin=harbor-checks");
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );
  const form = await screen.findByRole("form", { name: "Harbor checks settings" });
  expect(await within(form).findByRole("combobox", { name: "Credential / route" })).toHaveValue(CREDENTIAL_ID);

  act(() => identityStore.setIdentity(identityStore.PRESETS.admin));

  const route = () => within(screen.getByRole("form", { name: "Harbor checks settings" })).getByRole("combobox", { name: "Credential / route" });
  await waitFor(() => expect(route()).toHaveValue(AGY_SECOND_CREDENTIAL_ID));
  // Back to a person whose pick is cached: the data swaps in place, with no load between.
  act(() => identityStore.setIdentity(identityStore.PRESETS.contributor));
  await waitFor(() => expect(route()).toHaveValue(CREDENTIAL_ID));
});

it("saves a person's own Harbor checks pick from the Plugins page", async () => {
  const user = userEvent.setup();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(pluginsApi, "fetchOwnPluginPicks").mockResolvedValue([]);
  vi.spyOn(pluginsApi, "fetchHarborChecksPick").mockResolvedValue({
    ...NO_CHECKER,
    agent: "antigravity-cli",
    model: AGY_MODEL.harborModelName,
    credentialId: CREDENTIAL_ID,
    agentOptions: { reasoning_effort: "medium" },
    pickedModel: AGY_MODEL.providerModelId,
  });
  const save = vi.spyOn(pluginsApi, "saveHarborChecksPick").mockImplementation(async (pick) => ({ ...NO_CHECKER, ...pick }));
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([AGY_CREDENTIAL, AGY_SECOND_CREDENTIAL]);
  stubAgentRoster({ items: [AGY_ROSTER] });
  nav.go("/settings?section=plugins");
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const tile = await screen.findByRole("link", { name: /Harbor checks/ });
  expect(await within(tile).findByText("Set up")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Save" })).not.toBeInTheDocument();
  // The tile is a link (new tab, copy link); following it is the router's job.
  expect(tile).toHaveAttribute("href", "/settings?section=plugins&plugin=harbor-checks");
  act(() => nav.go(tile.getAttribute("href") ?? ""));
  expect(nav.search().get("plugin")).toBe("harbor-checks");
  const form = await screen.findByRole("form", { name: "Harbor checks settings" });
  const route = await within(form).findByRole("combobox", { name: "Credential / route" });
  expect(route).toHaveValue(CREDENTIAL_ID);
  await user.selectOptions(route, AGY_SECOND_CREDENTIAL_ID);
  await waitFor(() => expect(route).toHaveValue(AGY_SECOND_CREDENTIAL_ID));
  await user.click(within(form).getByRole("button", { name: "Save" }));

  expect(save).toHaveBeenCalledWith({
    agent: "antigravity-cli",
    model: AGY_MODEL.harborModelName,
    credentialId: AGY_SECOND_CREDENTIAL_ID,
    agentOptions: { reasoning_effort: "medium" },
    pickedModel: AGY_MODEL.providerModelId,
  });
  expect(await within(form).findByText("Saved.")).toBeInTheDocument();
  const back = screen.getByRole("link", { name: "← All plugins" });
  expect(back).toHaveAttribute("href", "/settings?section=plugins");
});

it("reads a Harbor checks pick with no model as needing setup", async () => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(pluginsApi, "fetchOwnPluginPicks").mockResolvedValue([]);
  vi.spyOn(pluginsApi, "fetchHarborChecksPick").mockResolvedValue({
    ...NO_CHECKER,
    agent: "antigravity-cli",
    credentialId: CREDENTIAL_ID,
  });
  nav.go("/settings?section=plugins");
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const tile = await screen.findByRole("link", { name: /Harbor checks/ });
  expect(await within(tile).findByText("Needs setup")).toBeInTheDocument();
});

it("reads the Harbor checks pick again when the signed-in person changes", async () => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(pluginsApi, "fetchOwnPluginPicks").mockResolvedValue([]);
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([]);
  const picked = { ...NO_CHECKER, agent: "antigravity-cli", model: AGY_MODEL.harborModelName, credentialId: CREDENTIAL_ID };
  vi.spyOn(pluginsApi, "fetchHarborChecksPick").mockImplementation(async () =>
    identityStore.getSnapshot().role === "admin" ? picked : NO_CHECKER,
  );
  nav.go("/settings?section=plugins");
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const tile = await screen.findByRole("link", { name: /Harbor checks/ });
  expect(await within(tile).findByText("Needs setup")).toBeInTheDocument();
  act(() => identityStore.setIdentity(identityStore.PRESETS.admin));

  expect(await within(screen.getByRole("link", { name: /Harbor checks/ })).findByText("Set up")).toBeInTheDocument();
});

it("shows a non-admin's tile without who may launch it", async () => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(pluginsApi, "fetchOwnPluginPicks").mockResolvedValue([UNSET]);
  nav.go("/settings?section=plugins");
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const tile = await screen.findByRole("button", { name: /Run analysis/ });
  expect(within(tile).getByText("Needs setup")).toBeInTheDocument();
  expect(within(tile).queryByText("Everyone")).not.toBeInTheDocument();
});

it("tells a non-admin when no plugin is open to everyone", async () => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(pluginsApi, "fetchOwnPluginPicks").mockResolvedValue([]);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  expect(await screen.findByText("No plugins are open to everyone right now.")).toBeInTheDocument();
  expect(within(screen.getByRole("listitem")).getByRole("link", { name: /Harbor checks/ })).toBeVisible();
});

/** A row opened before the first answer shows the files a later read of the list brings. */
it("shows a conversation's traces once the list has them, in a row opened before any were kept", async () => {
  const user = userEvent.setup();
  const builder: pluginsApi.PluginSettings = { ...UNSET, plugin: "benchmark-builder", title: "Benchmark builder", conversational: true, launch: "everyone" };
  const row = { sessionId: "0f6e5c1a-2b7d-4c3e-9a41-6d2f8b7c9e10", ownerId: "dev-contributor", status: "running", agent: "codex", model: "gpt-6-luna", error: null, createdAt: "2026-11-11T16:09:30Z" };
  const atif = { index: 1, path: ".codex/sessions/rollout-a.jsonl.atif.json", format: "atif", atifStatus: null, sizeBytes: 640 };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([builder]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  const listed = vi.spyOn(pluginsApi, "fetchPluginConversations").mockResolvedValue([{ ...row, files: [] }]);
  nav.go("/settings?section=plugins&plugin=benchmark-builder");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><Plugins /></QueryClientProvider>);
  const panel = await screen.findByRole("region", { name: "Recent conversations" });
  await user.click(await within(panel).findByRole("button", { name: /Dev Contributor.*gpt-6-luna.*running/ }));
  expect(await within(panel).findByText(/Nothing kept yet/)).toBeInTheDocument();

  listed.mockResolvedValue([{ ...row, status: "idle", files: [atif] }]);
  await client.invalidateQueries({ queryKey: ["settings", "plugins", "benchmark-builder", "conversations"] });

  expect(await within(panel).findByRole("button", { name: atif.path })).toBeInTheDocument();
  expect(within(panel).queryByText(/Nothing kept yet/)).not.toBeInTheDocument();
});

it("lets an admin switch who may press Harbor checks, saving the switch with the pick", async () => {
  const user = userEvent.setup();
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([]);
  const picked = {
    ...NO_CHECKER,
    agent: "antigravity-cli",
    model: AGY_MODEL.harborModelName,
    credentialId: CREDENTIAL_ID,
    agentOptions: { reasoning_effort: "medium" },
    pickedModel: AGY_MODEL.providerModelId,
  };
  vi.spyOn(pluginsApi, "fetchHarborChecksPick").mockResolvedValue(picked);
  const save = vi.spyOn(pluginsApi, "saveHarborChecksSettings").mockImplementation(async (launch, pick) => ({ ...picked, ...pick, launch }));
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([AGY_CREDENTIAL, AGY_SECOND_CREDENTIAL]);
  stubAgentRoster({ items: [AGY_ROSTER] });
  nav.go("/settings?section=plugins&plugin=harbor-checks");
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const form = await screen.findByRole("form", { name: "Harbor checks settings" });
  expect(await within(form).findByRole("combobox", { name: "Credential / route" })).toHaveValue(CREDENTIAL_ID);
  await user.selectOptions(within(form).getByLabelText("Who can press Harbor checks"), "admins");
  await user.click(within(form).getByRole("button", { name: "Save" }));

  expect(save).toHaveBeenCalledWith("admins", {
    agent: "antigravity-cli",
    model: AGY_MODEL.harborModelName,
    credentialId: CREDENTIAL_ID,
    agentOptions: { reasoning_effort: "medium" },
    pickedModel: AGY_MODEL.providerModelId,
  });
});

it("tells a non-admin why they have no pick to make when Harbor checks is limited to admins", async () => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(pluginsApi, "fetchOwnPluginPicks").mockResolvedValue([]);
  vi.spyOn(pluginsApi, "fetchHarborChecksPick").mockResolvedValue({ ...NO_CHECKER, launch: "admins" });
  nav.go("/settings?section=plugins&plugin=harbor-checks");
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  expect(await screen.findByText(/limited Harbor checks to admins/)).toBeInTheDocument();
  expect(screen.queryByRole("form", { name: "Harbor checks settings" })).not.toBeInTheDocument();
});

it("offers an external plugin only the launch levels its card names, and lists no runs", async () => {
  const external: pluginsApi.PluginSettings = {
    ...UNSET,
    plugin: "outside-review",
    title: "Outside review",
    launch: "admins",
    external: true,
    launchLevels: ["admins", "off"],
    roles: [{ role: "reviewer", clis: ["codex"], agent: null, model: null, credentialId: null, agentOptions: {}, pickedModel: null }],
  };
  nav.go("/settings?section=plugins&plugin=outside-review");
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([external]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  const runs = vi.spyOn(pluginsApi, "fetchPluginRuns");
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Plugins />
    </QueryClientProvider>,
  );

  const access = await screen.findByLabelText("Who its runner may ask as");
  expect(within(access).getAllByRole("option").map((option) => option.textContent)).toEqual(["Admins only", "Off"]);
  expect(screen.getByText(/runs outside the app/)).toBeInTheDocument();
  expect(screen.getByText("Its runner is refused until a CLI, model and credential are picked.")).toBeInTheDocument();
  expect(screen.queryByText(/Launches wait/)).not.toBeInTheDocument();
  expect(screen.getByRole("group", { name: "How the reviewer role runs" })).toBeInTheDocument();
  expect(screen.queryByText("Recent runs")).not.toBeInTheDocument();
  expect(runs).not.toHaveBeenCalled();
});

it("keeps cached Harbor checks settings and shows an alert when a refresh fails", async () => {
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([UNSET]);
  vi.spyOn(pluginsApi, "fetchHarborChecksPick")
    .mockResolvedValueOnce(NO_CHECKER)
    .mockRejectedValue(new Error("pick unavailable"));
  nav.go(`/settings?${HARBOR}`);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><Plugins /></QueryClientProvider>);

  await screen.findByRole("form", { name: "Harbor checks settings" });
  await act(async () => {
    await client.refetchQueries({ queryKey: ["settings", "harbor-checks"] });
  });

  expect(screen.getByRole("form", { name: "Harbor checks settings" })).toBeInTheDocument();
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Could not read your Harbor checks settings.",
  );
});

it("keeps the opened plugin view and shows an alert when refreshing the plugin list fails", async () => {
  vi.spyOn(pluginsApi, "fetchPluginSettings")
    .mockResolvedValueOnce([UNSET])
    .mockRejectedValue(new Error("plugins unavailable"));
  nav.go("/settings?section=plugins&plugin=run-analysis");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><Plugins /></QueryClientProvider>);

  await screen.findByRole("form", { name: "Run analysis settings" });
  await act(async () => {
    await client.refetchQueries({ queryKey: ["settings", "plugins"] });
  });

  expect(screen.getByRole("form", { name: "Run analysis settings" })).toBeInTheDocument();
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not read the plugins.");
});

/** The Plugins page at *search* in a fresh query client, as each mark row opens it. */
function pluginsAt(search: string) {
  nav.go(`/settings?${search}`);
  visitFresh(`/settings?${search}`);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><Plugins /></QueryClientProvider>);
  return client;
}

/** The URL search of the plugin list and of the Harbor checks view. */
const LIST = "section=plugins";
const HARBOR = "section=plugins&plugin=harbor-checks";

/** Waits until the plugin list read has landed in *client*, so a row can name a page that has it. */
async function listCached(client: QueryClient): Promise<void> {
  await waitFor(() => expect(client.getQueriesData({ queryKey: ["settings", "plugins"] }).some(([, data]) => data !== undefined)).toBe(true));
}

/** How each row of the mark table is arranged: the plugin list and the saved pick answer as the row names. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "plugin list pending": async () => {
    vi.spyOn(pluginsApi, "fetchPluginSettings").mockReturnValue(new Promise(() => undefined));
    pluginsAt(LIST);
    await screen.findByRole("heading", { name: "Plugins" });
  },
  "plugin list failed": async () => {
    vi.spyOn(pluginsApi, "fetchPluginSettings").mockRejectedValue(new Error("plugins unavailable"));
    pluginsAt(LIST);
    await screen.findByText("Could not read the plugins.");
    expect(within(screen.getByRole("listitem")).getByRole("link", { name: /Harbor checks/ })).toBeVisible();
  },
  "plugin list read": async () => {
    vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([UNSET]);
    await listCached(pluginsAt(LIST));
  },
  "plugin list cached with a retained failure": async () => {
    vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValueOnce([UNSET]).mockRejectedValue(new Error("plugins unavailable"));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    nav.go(`/settings?${LIST}`);
    visitFresh(`/settings?${LIST}`);
    await openWithRetainedFailure({
      ui: <QueryClientProvider client={client}><Plugins /></QueryClientProvider>,
      client,
      key: ["settings", "plugins"],
      url: `/settings?${LIST}`,
      loaded: () => listCached(client),
      failed: () => screen.findByText("Could not read the plugins."),
    });
  },
  "Harbor view: plugin list read, saved pick pending": async () => {
    vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([UNSET]);
    vi.spyOn(pluginsApi, "fetchHarborChecksPick").mockReturnValue(new Promise(() => undefined));
    await listCached(pluginsAt(HARBOR));
  },
  "Harbor view: saved pick read failed": async () => {
    vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([UNSET]);
    vi.spyOn(pluginsApi, "fetchHarborChecksPick").mockRejectedValue(new Error("pick unavailable"));
    pluginsAt(HARBOR);
    await screen.findByText("Could not read your Harbor checks settings.");
  },
  "Harbor view: saved pick read": async () => {
    vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([UNSET]);
    pluginsAt(HARBOR);
    await screen.findByRole("form", { name: "Harbor checks settings" });
  },
  "Harbor view: plugin list failed, saved pick read": async () => {
    vi.spyOn(pluginsApi, "fetchPluginSettings").mockRejectedValue(new Error("plugins unavailable"));
    pluginsAt(HARBOR);
    await screen.findByRole("form", { name: "Harbor checks settings" });
  },
};

it("has an arrangement for every settings-plugins row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("settings-plugins").map((row) => row.state).sort());
});

it.each(markCases("settings-plugins"))("sends $marks page_load with $state", async ({ state, marks }) => {
  await MARK_STATES[state]!();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});

it("shows Refinement sessions and Collect sessions on Workflow refinement to owners alone", async () => {
  const user = userEvent.setup();
  const card: pluginsApi.PluginSettings = {
    ...UNSET,
    plugin: "workflow-refinement",
    title: "Workflow refinement",
    launch: "admins",
    external: true,
    ownPicks: true,
    clis: ["antigravity-cli"],
    roles: [{
      role: "agent", clis: ["antigravity-cli"], agent: null, model: null,
      credentialId: null, agentOptions: {}, pickedModel: null,
    }],
  };
  vi.spyOn(pluginsApi, "fetchPluginSettings").mockResolvedValue([card, UNSET]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([AGY_CREDENTIAL]);
  stubAgentRoster({ items: [AGY_ROSTER] });
  vi.spyOn(workflowRunsApi, "fetchWorkflowRuns").mockResolvedValue([makeRun({ name: "refine 1", lane: "dave · Refactors" })]);
  const readSessions = vi.spyOn(refinementSessionsApi, "fetchRefinementSessions").mockResolvedValue({ collecting: false, workflow_id: null });
  const turnSessions = vi.spyOn(refinementSessionsApi, "turnRefinementSessions").mockResolvedValue({ collecting: true, workflow_id: WORKFLOW_ID });

  identityStore.setIdentity(identityStore.PRESETS.dev);
  nav.go("/settings?section=plugins&plugin=workflow-refinement");
  const view = renderPage();
  await screen.findByRole("form", { name: "Workflow refinement settings" });
  expect(screen.queryByRole("region", { name: "Refinement sessions" })).toBeNull();
  expect(readSessions).not.toHaveBeenCalled();

  act(() => identityStore.setIdentity(identityStore.PRESETS.admin));
  const section = await screen.findByRole("region", { name: "Refinement sessions" });
  const collect = await within(section).findByRole("checkbox", { name: "Collect sessions" });
  expect(collect).not.toBeChecked();
  await user.click(collect);
  expect(turnSessions.mock.calls[0]?.[0]).toBe(true);
  expect(await within(section).findByRole("link", { name: "refine 1" })).toHaveAttribute(
    "href", `/tasks/refinement-sessions/${WORKFLOW_ID}/runs/${RUN_ID}`,
  );
  expect(collect).toBeChecked();
  expect(within(section).queryAllByRole("button")).toEqual([]);

  act(() => nav.go("/settings?section=plugins&plugin=run-analysis"));
  await screen.findByRole("form", { name: "Run analysis settings" });
  expect(screen.queryByRole("region", { name: "Refinement sessions" })).toBeNull();
  view.unmount();
});
