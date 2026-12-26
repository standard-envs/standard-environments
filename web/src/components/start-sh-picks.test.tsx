import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { AgentRosterEntry, Credential } from "@/contracts";
import type { StartEnvOptions } from "@/data/start-env-client";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";

import { model, openRouterAgent, selectorRoster } from "./agent-selector.test-support";
import { StartShSetup } from "./start-sh-setup";
import { TeamSetup } from "./team-planner";

const TASK = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const KEY = "9a9e3327-38ae-451e-a486-cebc7ce60ff5";
const FILE = "c44d6bba-372d-4645-be3d-1867299e9067";
const TOKEN = "d13b3791-bba3-4ba8-a328-ad21f0696510";
const ROUTER = "5f0c1f0e-6d0b-4c39-9d5e-2f6a0f1f7f11";
const DEEPSEEK = "7be2f6b0-3f57-4c43-9a50-0f5a2c1d8e42";

/** One saved login as the vault lists it. */
function login(id: string, label: string, provider: string, kind: string): Credential {
  return { id, label, provider, kind, usable: true } as Credential;
}
const VAULT = [
  login(KEY, "work key", "openai", "api_key"),
  login(FILE, "codex sign-in", "openai", "oauth_subscription"),
  login(TOKEN, "claude token", "anthropic", "oauth_subscription"),
  login(ROUTER, "router key", "openrouter", "api_key"),
  login(DEEPSEEK, "deepseek key", "deepseek", "api_key"),
];
/** The API sends a login only for the agents and judges it can go to: the sign-in file has neither. */
const OFFER: StartEnvOptions = {
  names: [
    { name: "PROXY", optional: false }, { name: "REWARDKIT_JUDGE", optional: false },
    { name: "CLAUDE_CODE_MODEL_EFFORT", optional: true },
  ],
  logins: [{ credential_id: KEY, label: "work key", part: "key" }],
  agent_logins: [{ credential_id: KEY, clis: ["codex"] }, { credential_id: TOKEN, clis: ["claude", "claude-code"] }],
  judge_logins: [
    { credential_id: TOKEN, env: { JUDGE_ENV_CLAUDE_CODE_OAUTH_TOKEN: { credential: TOKEN, part: "key" } } },
    { credential_id: ROUTER, env: { JUDGE_ENV_OPENROUTER_API_KEY: { credential: ROUTER, part: "key" } } },
  ],
};

/** A direct login's list carries no price (191). */
const listed = { ...openRouterAgent("codex").modelCatalog, models: ["gpt-5", "gpt-6"].map((id) => ({ ...model(id), price: null })) };
/** Codex with a sign-in as its default, a key beside it, and the routes and options start.sh never sees. */
const CODEX: AgentRosterEntry = {
  ...openRouterAgent("codex"), credentialProvider: "openai", credentialKinds: ["oauth_subscription", "api_key"],
  satisfyingCredentialId: FILE, satisfyingCredentialSource: "byo_oauth", modelCatalog: listed,
  credentialChoices: [
    { credentialId: FILE, kind: "oauth_subscription", source: "byo_oauth", label: "codex sign-in", preferred: true, modelCatalog: listed },
    { credentialId: KEY, kind: "api_key", source: "byo_api_key", label: "work key", preferred: false, modelCatalog: listed },
  ],
  gatewayModels: { state: "gateway_proven", freshness: "fresh", choices: ["vendor/gateway"], models: [model("vendor/gateway")] },
  launchOptions: [
    { name: "reasoning_effort", kind: "enum", choices: ["low", "high"], source: "cli_flag" },
    { name: "web_search", kind: "bool", choices: ["true", "false"], source: "cli_flag" },
  ],
};
/** Codex as the roster sends it: a model that lists levels runs only at one of them. */
function tiered(efforts: string[]): AgentRosterEntry {
  const list = { ...listed, models: listed.models.map((item) => ({ ...item, efforts })) };
  return {
    ...CODEX, modelCatalog: list, gatewayModels: undefined,
    credentialChoices: CODEX.credentialChoices!.map((choice) => ({ ...choice, modelCatalog: list })),
    launchOptions: [{ name: "reasoning_effort", kind: "enum", choices: ["low", "high", "ultra"], source: "cli_flag", catalogField: "efforts", required: true }],
  };
}
let roster = selectorRoster([CODEX]);
/** One judge row of the catalog. */
function judge(id: string, more: object = {}) {
  return { id, label: `Judge ${id}`, state: "live", credentialProvider: id, credentialKinds: ["api_key"], credentialRequired: true,
    models: [{ slug: "m1", efforts: [] }], ...more };
}
const JUDGES = [
  judge("claude-code", { credentialProvider: "anthropic", credentialKinds: ["oauth_subscription"], effortSelector: "CLAUDE_CODE_MODEL_EFFORT",
    effortValues: ["medium"], defaultEffort: "medium" }),
  judge("codex", { credentialProvider: "openai" }),
  judge("self-hosted", { credentialRequired: false, credentialKinds: [], judgeRoutePrefix: "openai" }),
  judge("deepseek", { judgeRoutePrefix: "openai/byok/deepseek" }),
  judge("openrouter", { judgeRoutePrefix: "openrouter", ownKeyRoutePrefix: "openai/byok/openrouter" }),
];
vi.mock("@/data/hooks", async (original) => ({
  ...(await original<object>()),
  useJudgeCatalog: () => ({ data: JUDGES }),
  useVault: () => ({ resources: { credentials: VAULT, endpoints: [] } }),
  usePickerRoster: () => ({ ...roster, verdicts: roster.agents, loadAgentModels: roster.onLoadAgentModels, heldAgentModels: () => undefined,
    rowErrors: new Map(), unreadable: [], isPending: false, isError: false }),
}));
vi.mock("@/data/agent-catalog-hooks", () => ({ useAgentCatalog: () => ({}) }));

const member = { name: "lead", cli: "codex", model: "gpt-5", start: "now", role: "lead", reasoning: "high" as string | null,
  harnesses: ["codex"], own_command: true, model_in_command: true, reasoning_in_command: true };
const PLAN = { members: [member, { ...member, name: "worker", cli: "claude", harnesses: ["claude-code"], model: "opus", role: "worker" }],
  lineups: "1", trials: "1", experiment: "", compute: null, pricing: null };
/** Answer with a team whose lead, or its worker, differs from the usual one, and with the agents its logins go to. */
function lead(more: Partial<typeof member>, worker: Partial<typeof member> = {}, agent_logins = OFFER.agent_logins) {
  const plan = { ...PLAN, members: [{ ...member, ...more }, { ...PLAN.members[1], ...worker }] };
  vi.mocked(fetch).mockImplementation(async (url) =>
    Response.json(String(url).endsWith("/start-env") ? { ...OFFER, agent_logins } : { tasks: { [TASK]: plan }, trials: "1" }));
}
const start = vi.fn();
beforeEach(() => {
  installFakeEventSource();
  roster = selectorRoster([CODEX]);
  start.mockReset().mockResolvedValue(undefined);
  vi.stubGlobal("fetch", vi.fn(async (url: string) =>
    Response.json(url.endsWith("/start-env") ? OFFER : { tasks: { [TASK]: PLAN }, trials: "1" })));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

/** The page around the option, which holds whether it is on. */
function Page() {
  const [on, setOn] = useState(false);
  return <StartShSetup taskId={TASK} contributorId="me" devUserId="me" on={on} onToggle={setOn}
    start={start} disabled={false} refusal={null}>
    {(startSh) => <TeamSetup devUserId="me" startSh={startSh}
      tasks={[{ id: TASK, title: "Team", version: 1, tags: ["team-harness"] }]}>Ordinary</TeamSetup>}
  </StartShSetup>;
}
/** A team package's setup as its own page shows it. */
async function show() {
  render(<Page />, { wrapper: liveWrapper().Wrapper });
  await screen.findByRole("region", { name: "Team lineup" });
}
/** Switch the option on or off. */
const toggle = async () => userEvent.click(await screen.findByRole("checkbox", { name: "Run the package's start.sh" }));
/** Open one agent's editor, or close it. */
const edit = (name: string) => userEvent.click(screen.getByLabelText(`Configure ${name}`));
/** The words one select offers. */
const options = (name: string) =>
  within(screen.getByRole("combobox", { name })).getAllByRole("option").map((option) => option.textContent);
/** Start the run and return what the page asked for. */
async function run() {
  await userEvent.click(screen.getByRole("button", { name: "▸ Run start.sh" }));
  return start.mock.lastCall?.[0];
}

it("keeps the team panel on, with the package's names in place of rounds and the preview", async () => {
  await show();
  expect(screen.getByLabelText("Rounds")).toBeVisible();
  await toggle();

  expect(screen.getByLabelText("Configure lead")).toHaveTextContent("codex · gpt-5 · high");
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent("Task default");
  for (const gone of ["Rounds", "Max concurrent trials"]) expect(screen.queryByLabelText(gone)).toBeNull();
  expect(screen.queryByRole("button", { name: "Preview trials" })).toBeNull();
  expect(screen.queryByText("Preview only")).toBeNull();
  // The panel's own judge picker fills these names, so the form does not ask for them again.
  expect(screen.getByLabelText("PROXY value")).toBeVisible();
  expect(screen.queryByLabelText("REWARDKIT_JUDGE value")).toBeNull();
  expect(screen.queryByLabelText("CLAUDE_CODE_MODEL_EFFORT value")).toBeNull();
  expect(await run()).toEqual({ selection: "team-harness", sandbox: "gcpbatch", startEnv: {} });
});

it("keeps a picked agent on the package's login until one is picked for it", async () => {
  await show();
  await toggle();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  const route = await screen.findByRole("combobox", { name: "codex route" });
  expect(route).toHaveDisplayValue("Task default");
  // The sign-in file cannot go to start.sh, and neither can what only our gateway serves.
  expect(options("codex route")).toEqual(["Task default", expect.stringContaining("work key")]);
  expect(screen.queryByLabelText("codex web search")).toBeNull();
  // The viewer's own sign-in is not what the package's login is billed to.
  expect(screen.getByRole("combobox", { name: "codex model" })).not.toHaveTextContent("subscription");
  await userEvent.selectOptions(screen.getByLabelText("codex reasoning effort"), "low");
  expect((await run()).teamSeats).toEqual({ lead: { harness: "codex", providerModelId: "gpt-5", options: { reasoning_effort: "low" } } });

  await userEvent.selectOptions(route, KEY);
  await waitFor(() => expect(screen.getByLabelText("Configure lead")).toHaveTextContent("work key"));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "codex model" }), "gpt-6");
  expect((await run()).teamSeats.lead).toMatchObject({ providerModelId: "gpt-6", credentialId: KEY });

  await userEvent.selectOptions(screen.getByRole("combobox", { name: "codex route" }), "Task default");
  expect((await run()).teamSeats.lead).not.toHaveProperty("credentialId");
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent("Task default");
});

it("starts an agent that several logins fit and none was picked for, on the package's login", async () => {
  const [signIn, key] = CODEX.credentialChoices!;
  roster = selectorRoster([{ ...CODEX, credentialChoiceRequired: true, satisfyingCredentialId: undefined,
    satisfyingCredentialSource: undefined, credentialChoices: [{ ...signIn!, credentialId: TOKEN }, key!] }]);
  const both = OFFER.agent_logins.map((login) => ({ ...login, clis: ["codex"] }));
  vi.mocked(fetch).mockImplementation(async (url) => Response.json(
    String(url).endsWith("/start-env") ? { ...OFFER, agent_logins: both } : { tasks: { [TASK]: PLAN }, trials: "1" }));
  await show();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  // An ordinary run has no login of its own, so it asks for one.
  expect(await screen.findByRole("combobox", { name: "codex route" })).toHaveDisplayValue("choose a credential…");
  expect(await screen.findByText("Choose a credential for codex.")).toBeVisible();

  await toggle();
  expect(screen.getByRole("combobox", { name: "codex route" })).toHaveDisplayValue("Task default");
  expect(options("codex route")).toEqual(["Task default", expect.stringContaining("work key"), expect.stringContaining("claude token")]);
  await waitFor(() => expect(screen.queryByText("Choose a credential for codex.")).toBeNull());
  expect(screen.getByRole("button", { name: "▸ Run start.sh" })).toBeEnabled();
  expect((await run()).teamSeats).toEqual({ lead: { harness: "codex" } });
});

it("offers no model of a harness whose only list is our gateway's", async () => {
  const list = { ...CODEX.gatewayModels! };
  roster = selectorRoster([{ ...openRouterAgent("pi"), credentialProvider: undefined, credentialKinds: [], satisfyingCredentialId: undefined,
    satisfyingCredentialSource: undefined, modelCatalog: list, gatewayModels: list }]);
  await show();
  await toggle();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "pi");
  expect(await screen.findByRole("combobox", { name: "pi route" })).toHaveDisplayValue("Task default");
  expect(screen.queryByRole("combobox", { name: "pi model" })).toBeNull();
  expect((await run()).teamSeats).toEqual({ lead: { harness: "pi" } });
});

const effort = () => screen.queryByLabelText("codex reasoning effort");
const startButton = () => screen.getByRole("button", { name: "▸ Run start.sh" });

it("keeps the package's effort for an agent left on its CLI until one is picked", async () => {
  roster = selectorRoster([tiered(["low", "high"])]);
  await show();
  await toggle();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "codex route" }), KEY);
  expect(effort()).toHaveDisplayValue("Task default (high)");
  await waitFor(() => expect(startButton()).toBeEnabled());
  expect((await run()).teamSeats.lead).not.toHaveProperty("options");

  await userEvent.selectOptions(effort()!, "low");
  expect((await run()).teamSeats.lead).toMatchObject({ options: { reasoning_effort: "low" } });
  await userEvent.selectOptions(effort()!, "Task default (high)");
  expect((await run()).teamSeats.lead).not.toHaveProperty("options");
});

const NEEDS = "lead: gpt-5 needs a reasoning effort; pick one of its tiers.";
it.each([
  { what: "an effort inside the model's name", seat: { model: "gpt-4-high", reasoning_in_command: false }, says: "select reasoning effort", waits: NEEDS },
  { what: "another CLI", seat: { cli: "claude", harnesses: ["claude-code"] }, says: "select reasoning effort", waits: NEEDS },
  { what: "a command that takes an effort nobody named", seat: { reasoning: null }, says: "select reasoning effort", waits: NEEDS },
  { what: "no command and no effort", seat: { reasoning: null, own_command: false, reasoning_in_command: false }, says: "select reasoning effort", waits: NEEDS },
  { what: "an effort the model does not list", seat: { reasoning: "ultra" }, says: "Task default (ultra)", waits: "lead: reasoning_effort ultra is not offered for gpt-5." },
  { what: "a command that takes no effort", seat: { reasoning: null, reasoning_in_command: false }, says: "Task default", waits: null },
])("with $what, asks for one on a picked login only where the site needs it", async ({ seat, says, waits }) => {
  roster = selectorRoster([tiered(["low", "high"])]);
  lead(seat);
  await show();
  await toggle();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  // The site admits any agent on the package's own login, so nothing is asked for yet.
  expect(await screen.findByRole("combobox", { name: "codex route" })).toHaveDisplayValue("Task default");
  expect(effort()).not.toHaveDisplayValue("select reasoning effort");
  expect(startButton()).toBeEnabled();

  await userEvent.selectOptions(screen.getByRole("combobox", { name: "codex route" }), KEY);
  await waitFor(() => expect(effort()).toHaveDisplayValue(says));
  if (!waits) {
    await waitFor(() => expect(startButton()).toBeEnabled());
    expect((await run()).teamSeats.lead).not.toHaveProperty("options");
    return;
  }
  expect(await screen.findByText(waits)).toBeVisible();
  expect(startButton()).toBeDisabled();
  await userEvent.selectOptions(effort()!, "low");
  await waitFor(() => expect(startButton()).toBeEnabled());
  expect((await run()).teamSeats.lead).toMatchObject({ options: { reasoning_effort: "low" } });
});

it("asks no effort of a model that lists none, whatever the package names", async () => {
  roster = selectorRoster([tiered([])]);
  await show();
  await toggle();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "codex route" }), KEY);
  await waitFor(() => expect(screen.getByLabelText("Configure lead")).toHaveTextContent("work key"));
  expect(effort()).toBeNull();
  await waitFor(() => expect(startButton()).toBeEnabled());
});

it("waits with the ordinary words while an agent with a login has no model", async () => {
  const row = tiered(["low", "high"]);
  const other = { ...listed, models: [{ ...listed.models[0]!, providerModelId: "gpt-7", efforts: [] }] };
  roster = selectorRoster([{ ...row, credentialChoices: [row.credentialChoices![0]!, { ...row.credentialChoices![1]!, kind: "api_proxy", modelCatalog: other }] }]);
  await show();
  await toggle();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "codex route" }), KEY);
  expect(screen.getByRole("combobox", { name: "codex model" })).toHaveDisplayValue("choose a model…");
  expect(await screen.findByText("lead: Pick a model to start the run.")).toBeVisible();
  expect(startButton()).toBeDisabled();

  await userEvent.selectOptions(screen.getByRole("combobox", { name: "codex model" }), "gpt-7");
  await waitFor(() => expect(startButton()).toBeEnabled());
  expect(screen.queryByText(/Pick a model/)).toBeNull();
});

const NEEDED = "gpt-5 needs a reasoning effort; pick one of its tiers.";
const ALL = ["Task default (max)", "low", "high", "max"];
it.each([
  { what: "a proxy's model with no levels", kind: "api_proxy", efforts: [], offers: null, waits: null },
  { what: "a proxy's model with others", kind: "api_proxy", efforts: ["low", "ultra"], offers: ["Task default (max)", "low"], waits: "reasoning_effort max is not offered for gpt-5." },
  { what: "a proxy's model with others, on a CLI bound to its model's", kind: "api_proxy", efforts: ["low", "ultra"], offers: ["Task default (max)", "low"], waits: "reasoning_effort max is not offered for gpt-5.", catalogField: "efforts" },
  { what: "a proxy's model with none of the CLI's", kind: "api_proxy", efforts: ["ultra"], offers: null, waits: "reasoning_effort max is not offered for gpt-5." },
  { what: "a proxy's model with none of the CLI's and no effort in the package", kind: "api_proxy", efforts: ["ultra"], offers: null, waits: NEEDED, seat: { reasoning: null } },
  { what: "a key's model with others", kind: "api_key", efforts: ["low"], offers: ["Task default (max)", "low"], waits: "reasoning_effort max is not offered for gpt-5." },
  { what: "a key's model with no levels", kind: "api_key", efforts: [], offers: ALL, waits: null },
  { what: "no levels, on another CLI", kind: "api_proxy", efforts: [], offers: null, waits: NEEDED, seat: { cli: "claude", harnesses: ["claude-code"] } },
  { what: "no levels and no effort in the package", kind: "api_proxy", efforts: [], offers: null, waits: null, seat: { reasoning: null } },
] as const)("on a CLI with levels of its own, offers what the site takes for $what", async ({ kind, efforts, offers, waits, ...more }) => {
  const [option] = tiered([]).launchOptions!;
  const row = tiered([...efforts]);
  roster = selectorRoster([{ ...row, launchOptions: [{ ...option!, choices: ["low", "high", "max"], catalogField: "catalogField" in more ? more.catalogField : undefined }],
    credentialChoices: [row.credentialChoices![0]!, { ...row.credentialChoices![1]!, kind }] }]);
  lead({ reasoning: "max", ...("seat" in more ? more.seat as object : {}) });
  await show();
  await toggle();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "codex route" }), KEY);
  if (screen.getByRole("combobox", { name: "codex model" }).textContent?.includes("choose a model"))
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "codex model" }), "gpt-5");
  await waitFor(() => expect(effort() && options("codex reasoning effort")).toEqual(offers));
  if (waits) {
    expect(await screen.findByText(`lead: ${waits}`)).toBeVisible();
    expect(startButton()).toBeDisabled();
  } else {
    await waitFor(() => expect(startButton()).toBeEnabled());
    expect((await run()).teamSeats.lead).not.toHaveProperty("options");
  }
});

it("says a level picked earlier does not fit a proxy's model that lists none, and lets go of it", async () => {
  const [option] = tiered([]).launchOptions!;
  const row = tiered([]);
  roster = selectorRoster([{ ...row, launchOptions: [{ ...option!, catalogField: undefined }],
    credentialChoices: [row.credentialChoices![0]!, { ...row.credentialChoices![1]!, kind: "api_proxy" }] }]);
  await show();
  await toggle();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  await userEvent.selectOptions(effort()!, "low");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "codex route" }), KEY);
  expect(await screen.findByText("lead: reasoning_effort low is not offered for gpt-5.")).toBeVisible();
  expect(startButton()).toBeDisabled();
  await userEvent.selectOptions(effort()!, "Task default (high)");
  await waitFor(() => expect(startButton()).toBeEnabled());
  expect((await run()).teamSeats.lead).not.toHaveProperty("options");
});

it("judges the effort a person picked, not the package's in its place", async () => {
  roster = selectorRoster([tiered(["low", "high"])]);
  lead({ reasoning: "low" });
  await show();
  await toggle();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "codex route" }), KEY);
  roster = selectorRoster([tiered(["low"])]);
  await userEvent.selectOptions(effort()!, "high");
  expect(await screen.findByText("lead: reasoning_effort high is not offered for gpt-5.")).toBeVisible();
  expect(startButton()).toBeDisabled();
});

it("judges the same pick by each agent's own package", async () => {
  roster = selectorRoster([tiered(["low", "high"])]);
  lead({}, { cli: "codex", harnesses: ["codex"], reasoning: "ultra" });
  await show();
  await toggle();
  for (const name of ["lead", "worker"]) {
    await edit(name);
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
    await userEvent.selectOptions(await screen.findByRole("combobox", { name: "codex route" }), KEY);
  }
  expect(await screen.findByText("worker: reasoning_effort ultra is not offered for gpt-5.")).toBeVisible();
  expect(screen.getByLabelText("Configure lead")).not.toHaveAccessibleDescription(/ultra/);
});

it("leaves Start to the site where the page could not read the login's models", async () => {
  const row = tiered(["low", "high"]);
  roster = selectorRoster([row]);
  await show();
  await toggle();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "codex route" }), KEY);
  const unread = { ...row.modelCatalog, freshness: "unavailable" as const, reason: "provider_timeout" as const };
  roster = selectorRoster([{ ...row, modelCatalog: unread, credentialChoices: row.credentialChoices!.map((choice) => ({ ...choice, modelCatalog: unread })) }]);
  await userEvent.selectOptions(effort()!, "low");
  await waitFor(() => expect(screen.getByLabelText("Configure lead")).toHaveAccessibleDescription(/timed out/));
  expect(startButton()).toBeEnabled();
});

it("waits for a model where a login's harness lists none, as the site takes no login without one", async () => {
  const none = { state: "unknown" as const, choices: [] };
  const choices = CODEX.credentialChoices!.map((choice) => ({ ...choice, modelCatalog: none }));
  roster = selectorRoster([{ ...CODEX, modelCatalog: none, gatewayModels: undefined, credentialChoices: choices, launchOptions: [] }]);
  await show();
  await toggle();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  expect(startButton()).toBeEnabled();
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "codex route" }), KEY);
  expect(await screen.findByText("lead: Pick a model to start the run.")).toBeVisible();
  expect(startButton()).toBeDisabled();
});

/** One model of another maker as the roster lists it on that maker's own key: named by our gateway's id. */
const flash = { ...model("deepseek/deepseek-flash"), harborModelName: "deepseek/deepseek-flash", provider: "deepseek", price: null, efforts: ["low", "high"] };
/** A harness beside a saved DeepSeek key, with or without a login of its own maker's. */
function beside(row: AgentRosterEntry, native = true): AgentRosterEntry {
  const levels = { name: "reasoning_effort", kind: "enum" as const, choices: ["low", "high", "max"], source: "cli_flag" as const, gatewayProviders: ["deepseek"] };
  const none = { state: "unknown" as const, choices: [] };
  return {
    ...row, launchOptions: [levels],
    ...(!native && { credentialChoices: undefined, satisfyingCredentialId: undefined, satisfyingCredentialSource: undefined, modelCatalog: none, gatewayModels: undefined }),
    modelRoutes: [{ provider: "deepseek", credentialId: DEEPSEEK, credentialLabel: "deepseek key", gateway: "litellm",
      catalog: { state: "credential_derived", freshness: "fresh", choices: [flash.providerModelId], models: [flash] } }],
  };
}
/** The API offers the DeepSeek key to Codex. */
const TO_CODEX = { credential_id: DEEPSEEK, clis: ["codex"] };
const KEY_ROUTE = "DeepSeek · deepseek key";

it.each([
  { what: "beside its own maker's login", native: true },
  { what: "with no other login", native: false },
])("offers another maker's key to an agent $what, and keeps the package's login until it is picked", async ({ native }) => {
  roster = selectorRoster([beside(CODEX, native)]);
  lead({}, {}, native ? [...OFFER.agent_logins, TO_CODEX] : [TO_CODEX]);
  await show();
  await toggle();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  const route = () => screen.getByRole("combobox", { name: "codex route" });
  expect(await screen.findByRole("combobox", { name: "codex route" })).toHaveDisplayValue("Task default");
  expect(options("codex route")).toEqual(["Task default", ...(native ? [expect.stringContaining("work key")] : []), KEY_ROUTE]);
  // The key's models come with the key: until then only the harness's own are listed.
  if (native) expect(options("codex model")).toEqual([expect.stringContaining("gpt-5"), expect.stringContaining("gpt-6")]);
  else expect(screen.queryByRole("combobox", { name: "codex model" })).toBeNull();
  const unpicked = { lead: { harness: "codex", ...(native && { providerModelId: "gpt-5" }) } };
  expect((await run()).teamSeats).toEqual(unpicked);

  await userEvent.selectOptions(route(), KEY_ROUTE);
  await waitFor(() => expect(route()).toHaveDisplayValue(KEY_ROUTE));
  expect(effort()).toHaveDisplayValue("Task default (high)");
  await waitFor(() => expect(startButton()).toBeEnabled());
  const picked = { harness: "codex", providerModelId: "deepseek/deepseek-flash", gateway: "litellm", credentialId: DEEPSEEK };
  expect((await run()).teamSeats.lead).toMatchObject(picked);
  expect(start.mock.lastCall?.[0].teamSeats.lead).not.toHaveProperty("options");
  await userEvent.selectOptions(effort()!, "low");
  expect((await run()).teamSeats.lead).toMatchObject({ ...picked, options: { reasoning_effort: "low" } });

  await userEvent.selectOptions(route(), "Task default");
  await waitFor(() => expect(route()).toHaveDisplayValue("Task default"));
  expect((await run()).teamSeats).toEqual(unpicked);
});

it("asks an effort of another maker's model for an agent moved to another CLI", async () => {
  roster = selectorRoster([beside(CODEX)]);
  lead({ cli: "claude", harnesses: ["claude-code"] }, {}, [TO_CODEX]);
  await show();
  await toggle();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "codex route" }), KEY_ROUTE);
  await waitFor(() => expect(effort()).toHaveDisplayValue("select reasoning effort"));
  expect(await screen.findByText("lead: deepseek/deepseek-flash needs a reasoning effort; pick one of its tiers.")).toBeVisible();
  expect(startButton()).toBeDisabled();
});

it("offers no key start.sh cannot give the agent, and leaves out one picked before the option went on", async () => {
  roster = selectorRoster([beside(CODEX)]);
  await show();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "codex route" }), KEY_ROUTE);
  await waitFor(() => expect(screen.getByLabelText("Configure lead")).toHaveTextContent("deepseek/deepseek-flash"));
  await toggle();
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent("codex · gpt-5 · high");
  expect((await run()).teamSeats).toBeUndefined();
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  await screen.findByRole("combobox", { name: "codex route" });
  expect(options("codex route")).toEqual(["Task default", expect.stringContaining("work key")]);
});

it.each([
  { what: "an agent moved to that CLI", seat: { cli: "claude", harnesses: ["claude-code"] }, asks: false },
  { what: "an agent on it whose model's name carries the effort", seat: { model: "gpt-4-high", reasoning_in_command: false }, asks: false },
  { what: "an agent on it whose command has a place for the effort", seat: {}, asks: true },
])("asks no effort for a model the CLI has no name with a level of: $what", async ({ seat, asks }) => {
  const row = tiered(["low", "high"]);
  roster = selectorRoster([{ ...row, credentialChoices: [row.credentialChoices![0]!, { ...row.credentialChoices![1]!, kind: "api_proxy" }] }]);
  lead(seat, {}, [{ credential_id: KEY, clis: ["codex"], no_effort: { codex: ["gpt-5"] } }]);
  await show();
  await toggle();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "codex route" }), KEY);
  await waitFor(() => expect(screen.getByLabelText("Configure lead")).toHaveTextContent("work key"));
  await waitFor(() => expect(effort() && options("codex reasoning effort")).toEqual(asks ? ["Task default (high)", "low", "high"] : null));
  await waitFor(() => expect(startButton()).toBeEnabled());
  expect((await run()).teamSeats.lead).not.toHaveProperty("options");

  // Another model of the same login has a name with each level.
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "codex model" }), "gpt-6");
  await waitFor(() => expect(effort() && options("codex reasoning effort")!.slice(1)).toEqual(["low", "high"]));
});

it("says an effort picked before the option went on does not fit a model that takes none, and lets go of it", async () => {
  const row = tiered(["low", "high"]);
  roster = selectorRoster([{ ...row, credentialChoices: [row.credentialChoices![0]!, { ...row.credentialChoices![1]!, kind: "api_proxy" }] }]);
  lead({ model: "gpt-4", reasoning_in_command: false }, {}, [{ credential_id: KEY, clis: ["codex"], no_effort: { codex: ["gpt-5"] } }]);
  await show();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "codex route" }), KEY);
  await waitFor(() => expect(screen.getByLabelText("Configure lead")).toHaveTextContent("work key"));
  await userEvent.selectOptions(effort()!, "low");
  await toggle();
  expect(await screen.findByText("lead: reasoning_effort low is not offered for gpt-5.")).toBeVisible();
  expect(startButton()).toBeDisabled();
  // The package's own effort is not claimed either.
  await userEvent.selectOptions(effort()!, "Task default");
  await waitFor(() => expect(startButton()).toBeEnabled());
  expect((await run()).teamSeats.lead).not.toHaveProperty("options");
});

it("claims no effort for a picked agent whose effort was left to the package", async () => {
  await show();
  await toggle();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  await waitFor(() => expect(screen.getByLabelText("Configure lead")).not.toHaveTextContent("high"));
  expect(screen.getByLabelText("Configure lead")).not.toHaveTextContent("default effort");
});

it("offers an agent kept on its own CLI only the logins that can go to that CLI", async () => {
  await show();
  await toggle();
  await edit("worker");
  await userEvent.click(screen.getByRole("button", { name: "Keep task harness" }));
  expect(options("Credential")).toEqual(["Task default", expect.stringContaining("claude token")]);
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Credential" }), TOKEN);
  expect((await run()).teamSeats).toEqual({ worker: { credentialId: TOKEN } });
});

it("carries over what was picked before the option went on, without what start.sh cannot take", async () => {
  await show();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  await waitFor(() => expect(screen.getByLabelText("Configure lead")).toHaveTextContent("codex sign-in"));
  await toggle();
  expect(screen.getByLabelText("Configure lead")).not.toHaveTextContent("codex sign-in");
  expect((await run()).teamSeats).toEqual({ lead: { harness: "codex", providerModelId: "gpt-5" } });
});

it("keeps what start.sh cannot take for the ordinary run when another agent is edited", async () => {
  await show();
  await edit("worker");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "codex route" }), "owner_keys:openrouter");
  const picked = screen.getByLabelText("Configure worker").textContent;
  await toggle();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  expect((await run()).teamSeats).toEqual({ lead: { harness: "codex", providerModelId: "gpt-5" } });
  await toggle();
  expect(screen.getByLabelText("Configure worker")).toHaveTextContent(picked!);
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent("codex");
});

it("still starts a package whose team the panel cannot read", async () => {
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/start-env")
    ? Response.json(OFFER) : Response.json({ detail: "a hosted team cannot use members.0.image" }, { status: 409 })));
  render(<Page />, { wrapper: liveWrapper().Wrapper });
  await toggle();
  await screen.findByRole("button", { name: "Retry team setup" });
  await userEvent.type(screen.getByLabelText("REWARDKIT_JUDGE value"), "codex");
  expect(await run()).toEqual({ selection: "team-harness", sandbox: "gcpbatch", startEnv: { REWARDKIT_JUDGE: { value: "codex" } } });
});

it("leaves a judge its package's login until one its grader can reach is picked", async () => {
  await show();
  await toggle();
  const picker = screen.getByRole("combobox", { name: "judge" });
  // Self-hosted and DeepSeek judges run only through our own gateway.
  expect(options("judge")).toEqual(["Task default", "Judge claude-code", "Judge codex", "Judge openrouter"]);
  await userEvent.selectOptions(picker, "claude-code");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: /^judge model/ }), "m1");
  expect(options("judge credential")).toEqual(["Task default", expect.stringContaining("claude token")]);
  const picked = {
    REWARDKIT_JUDGE: { value: "claude-code" }, REWARDKIT_MODEL: { value: "m1" }, CLAUDE_CODE_MODEL_EFFORT: { value: "medium" },
  };
  expect((await run()).startEnv).toEqual(picked);

  await userEvent.selectOptions(screen.getByRole("combobox", { name: "judge credential" }), TOKEN);
  expect((await run()).startEnv).toEqual({ ...picked, ...OFFER.judge_logins[0]!.env });
});

it("names a judge by its provider's own route, never our gateway's", async () => {
  await show();
  await toggle();
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "judge" }), "openrouter");
  expect(screen.getByRole("button", { name: "▸ Run start.sh" })).toBeDisabled();
  await userEvent.selectOptions(screen.getByRole("combobox", { name: /^judge model/ }), "m1");
  expect((await run()).startEnv).toEqual({ REWARDKIT_JUDGE: { value: "openrouter/m1" } });

  // An ordinary run on the person's own key adds our gateway's prefix here.
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "judge credential" }), ROUTER);
  expect((await run()).startEnv).toEqual({ REWARDKIT_JUDGE: { value: "openrouter/m1" }, ...OFFER.judge_logins[1]!.env });
});
