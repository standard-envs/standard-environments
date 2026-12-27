import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { AgentRosterEntry, Credential, VerifierModes } from "@/contracts";
import type { StartEnvOptions } from "@/data/start-env-client";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";
import { startShRow } from "@/lib/start-sh-picks";

import { model, openRouterAgent, selectorRoster } from "./agent-selector.test-support";
import { StartShSetup } from "./start-sh-setup";
import { TeamSetup } from "./team-planner";

const TASK = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const KEY = "9a9e3327-38ae-451e-a486-cebc7ce60ff5";
const FILE = "c44d6bba-372d-4645-be3d-1867299e9067";
const TOKEN = "d13b3791-bba3-4ba8-a328-ad21f0696510";
const ROUTER = "5f0c1f0e-6d0b-4c39-9d5e-2f6a0f1f7f11";
const AGY_PROXY = "00000000-0000-4000-8000-0000000000e1";

/** One saved login as the vault lists it. */
function login(id: string, label: string, provider: string, kind: string): Credential {
  return { id, label, provider, kind, usable: true } as Credential;
}
const VAULT = [
  login(KEY, "work key", "openai", "api_key"),
  login(FILE, "codex sign-in", "openai", "oauth_subscription"),
  login(TOKEN, "claude token", "anthropic", "oauth_subscription"),
  login(ROUTER, "router key", "openrouter", "api_key"),
  login(AGY_PROXY, "agy proxy", "antigravity", "api_proxy"),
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
  site_grades: true,
  verifier_in_place_names: ["REWARDKIT_JUDGE", "REWARDKIT_MODEL", "CLAUDE_CODE_MODEL_EFFORT"],
  verifier_required_names: [],
  judge_env_prefix: "JUDGE_ENV_",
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
  judge("codex", { credentialProvider: "openai", credentialKinds: ["oauth_subscription", "api_key"] }),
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
/** Answer with a team whose lead, or its worker, differs from the usual one. */
function lead(more: Partial<typeof member>, worker: Partial<typeof member> = {}) {
  const plan = { ...PLAN, members: [{ ...member, ...more }, { ...PLAN.members[1], ...worker }] };
  vi.mocked(fetch).mockImplementation(async (url) =>
    Response.json(String(url).endsWith("/start-env") ? OFFER : { tasks: { [TASK]: plan }, trials: "1" }));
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

/** The page around the option, which holds whether it is on. *modes* are what its task.toml says of the verifier. */
function Page({ modes, tags = ["team-harness"] }: { modes?: VerifierModes; tags?: string[] }) {
  const [on, setOn] = useState(false);
  return <StartShSetup taskId={TASK} contributorId="me" devUserId="me" on={on} onToggle={setOn}
    start={start} disabled={false} refusal={null} verifierModes={modes}>
    {(startSh) => <TeamSetup devUserId="me" startSh={startSh}
      tasks={[{ id: TASK, title: "Team", version: 1, tags }]}>Ordinary</TeamSetup>}
  </StartShSetup>;
}
/** A team package's setup as its own page shows it. */
async function show(modes?: VerifierModes) {
  render(<Page modes={modes} />, { wrapper: liveWrapper().Wrapper });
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
  expect(screen.queryByRole("button", { name: "Show details" })).toBeNull();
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
  expect((await run()).teamSeats).toEqual({
    lead: { harness: "codex", providerModelId: "gpt-5", options: { reasoning_effort: "low" }, selectedFields: ["reasoning"] },
  });

  await userEvent.selectOptions(route, KEY);
  await waitFor(() => expect(screen.getByLabelText("Configure lead")).toHaveTextContent("work key"));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "codex model" }), "gpt-6");
  expect((await run()).teamSeats.lead).toMatchObject({
    providerModelId: "gpt-6", credentialId: KEY, selectedFields: ["model", "reasoning"],
  });

  await userEvent.selectOptions(screen.getByRole("combobox", { name: "codex route" }), "Task default");
  expect((await run()).teamSeats.lead).not.toHaveProperty("credentialId");
  expect((await run()).teamSeats.lead).toMatchObject({
    providerModelId: "gpt-6", selectedFields: ["model", "reasoning"],
  });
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

it("offers a gateway key for a declared seat and launches a credential-only choice", async () => {
  vi.mocked(fetch).mockImplementation(async (url) => Response.json(String(url).endsWith("/start-env") ? {
    ...OFFER, gateway_seats: ["lead"], agent_logins: [
      ...OFFER.agent_logins, { credential_id: ROUTER, clis: [], gateway_clis: ["codex", "claude"] },
    ],
  } : { tasks: { [TASK]: PLAN }, trials: "1" }));
  await show();
  await toggle();
  await edit("worker");
  await userEvent.click(screen.getByRole("button", { name: "Keep task harness" }));
  expect(options("Credential")).not.toContain(expect.stringContaining("router key"));
  await edit("lead");
  await userEvent.click(screen.getByRole("button", { name: "Keep task harness" }));
  expect(options("Credential")).toContainEqual(expect.stringContaining("router key"));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Credential" }), ROUTER);
  expect((await run()).teamSeats).toEqual({ lead: { credentialId: ROUTER } });
  await userEvent.click(screen.getByRole("button", { name: "Use task default" }));
  expect((await run()).teamSeats).toBeUndefined();
});

it("keeps the saved gateway route on an explicit launcher model pick", async () => {
  const selection = "openrouter/openai/gpt-5";
  roster = selectorRoster([{ ...CODEX, modelRoutes: [{
    credentialId: ROUTER, credentialLabel: "router key", provider: "openrouter", gateway: "litellm",
    catalog: { ...listed, choices: [selection], models: [model(selection)] },
  }] }]);
  vi.mocked(fetch).mockImplementation(async (url) => Response.json(String(url).endsWith("/start-env") ? {
    ...OFFER, gateway_seats: ["lead"], agent_logins: [
      ...OFFER.agent_logins, { credential_id: ROUTER, clis: [], gateway_clis: ["codex"] },
    ],
  } : { tasks: { [TASK]: PLAN }, trials: "1" }));
  await show();
  await toggle();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "codex route" }), `byok:${ROUTER}`);
  await waitFor(() => expect(screen.getByLabelText("Configure lead")).toHaveTextContent("router key"));
  expect((await run()).teamSeats).toEqual({
    lead: expect.objectContaining({ harness: "codex", credentialId: ROUTER, gateway: "litellm", providerModelId: selection }),
  });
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

it("preserves credentials, judge and team picks when toggling exact arguments on and off", async () => {
  await show();
  await toggle();
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "judge" }), "claude-code");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: /^judge model/ }), "m1");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "judge credential" }), TOKEN);
  await edit("worker");
  await userEvent.click(screen.getByRole("button", { name: "Keep task harness" }));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Credential" }), TOKEN);

  const expectedJudgeEnv = {
    REWARDKIT_JUDGE: { value: "claude-code" },
    REWARDKIT_MODEL: { value: "m1" },
    CLAUDE_CODE_MODEL_EFFORT: { value: "medium" },
    ...OFFER.judge_logins[0]!.env,
  };
  await userEvent.click(screen.getByRole("checkbox", { name: "Pass exact arguments" }));
  expect(await run()).toEqual({
    selection: "team-harness", sandbox: "gcpbatch", startEnv: expectedJudgeEnv,
    startArgs: [], teamSeats: { worker: { credentialId: TOKEN } },
  });

  await userEvent.click(screen.getByRole("button", { name: "Add argument" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Argument 1" }), { target: { value: "a\nb" } });
  expect(await run()).toEqual({
    selection: "team-harness", sandbox: "gcpbatch", startEnv: expectedJudgeEnv,
    startArgs: ["a\nb"], teamSeats: { worker: { credentialId: TOKEN } },
  });

  await userEvent.click(screen.getByRole("checkbox", { name: "Pass exact arguments" }));
  const backToDefault = await run();
  expect(backToDefault).toEqual({
    selection: "team-harness", sandbox: "gcpbatch", startEnv: expectedJudgeEnv,
    teamSeats: { worker: { credentialId: TOKEN } },
  });
  expect(backToDefault).not.toHaveProperty("startArgs");
});

/** A task our own grader can grade. */
const SEPARATE: VerifierModes = { task: "separate", steps: [] };
const NONE = "none — judge-graded runs finish unscored";
/** Pick a judge and its one model. */
async function pickJudge(id: string) {
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "judge" }), id);
  await userEvent.selectOptions(screen.getByRole("combobox", { name: /^judge model/ }), "m1");
}

it("fills in a judge's login as an ordinary run does where the site grades, and sends it as one", async () => {
  await show(SEPARATE);
  await toggle();
  // Only a judge that takes no login of its own is left out.
  expect(options("judge")).toEqual([NONE, "Judge claude-code", "Judge codex", "Judge deepseek", "Judge openrouter"]);
  expect(await run()).toEqual({ selection: "team-harness", sandbox: "gcpbatch", startEnv: {} });

  await pickJudge("claude-code");
  // The site's grader reads these, not the script, so none of them goes among its names.
  expect(await run()).toEqual({
    selection: "team-harness", sandbox: "gcpbatch", startEnv: {}, judgeCredentialId: TOKEN,
    env: { REWARDKIT_JUDGE: "claude-code", REWARDKIT_MODEL: "m1", CLAUDE_CODE_MODEL_EFFORT: "medium" },
  });
});

it("holds Start until a judge the site grades with has a login, a file sign-in included", async () => {
  await show(SEPARATE);
  await toggle();
  await pickJudge("codex");
  expect(screen.getAllByText("Choose a judge credential.")[0]).toBeVisible();
  expect(startButton()).toBeDisabled();
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "judge credential" }), FILE);
  expect(startButton()).toBeEnabled();
  expect(await run()).toMatchObject({ judgeCredentialId: FILE, startEnv: {} });
});

it.each([
  { what: "a verifier that shares the agents' environment", modes: { task: "shared", steps: [] } },
  { what: "steps", modes: { task: "separate", steps: ["separate"] } },
] as const)("keeps the script's own judge picker for a task with $what", async ({ modes }) => {
  await show(modes);
  await toggle();
  await pickJudge("claude-code");
  expect(options("judge credential")).toEqual(["Task default", expect.stringContaining("claude token")]);
  const sent = await run();
  expect(sent.startEnv).toMatchObject({ REWARDKIT_JUDGE: { value: "claude-code" } });
  expect(sent).not.toHaveProperty("env");
});

it.each([
  { what: "a package with no team", tags: [], ready: "Run the package's start.sh" },
  { what: "a team the panel cannot read", tags: ["team-harness"], ready: "Retry team setup" },
])("shows the same judge picker for $what where the site grades", async ({ tags, ready }) => {
  vi.mocked(fetch).mockImplementation(async (url) => String(url).endsWith("/start-env")
    ? Response.json(OFFER) : Response.json({ detail: "unreadable" }, { status: 409 }));
  render(<Page modes={SEPARATE} tags={tags} />, { wrapper: liveWrapper().Wrapper });
  await toggle();
  await screen.findByText(ready);
  expect(screen.getByRole("heading", { name: "Grading" })).toBeVisible();
  expect(screen.queryByLabelText("REWARDKIT_JUDGE value")).toBeNull();
  await userEvent.type(screen.getByLabelText("PROXY value"), "x");
  await pickJudge("openrouter");
  const sent = {
    selection: "team-harness", sandbox: "gcpbatch", startEnv: { PROXY: { value: "x" } },
    env: { REWARDKIT_JUDGE: "openrouter/m1" }, judgeCredentialId: ROUTER,
  };
  expect(await run()).toEqual(sent);

  // The option off and on again loses the judge no more than the names.
  await toggle();
  expect(screen.queryByRole("heading", { name: "Grading" })).toBeNull();
  await toggle();
  expect(await run()).toEqual(sent);
});

it("switches a site-graded team run to script judge setup on exact arguments and restores ordinary mode", async () => {
  await show(SEPARATE);
  await toggle();
  // Distinct agent credential (KEY on lead) and judge credential (FILE on codex).
  await edit("lead");
  await userEvent.click(screen.getByRole("button", { name: "Keep task harness" }));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Credential" }), KEY);
  await pickJudge("codex");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "judge credential" }), FILE);
  expect(await run()).toEqual({
    selection: "team-harness", sandbox: "gcpbatch", startEnv: {},
    env: { REWARDKIT_JUDGE: "codex", REWARDKIT_MODEL: "m1" }, judgeCredentialId: FILE,
    teamSeats: { lead: { credentialId: KEY } },
  });

  // Literal zero arguments force script grading and never pass FILE sign-in to the script.
  await userEvent.click(screen.getByRole("checkbox", { name: "Pass exact arguments" }));
  expect(options("judge")).toEqual(["Task default", "Judge claude-code", "Judge codex", "Judge openrouter"]);
  expect(screen.queryByRole("combobox", { name: "judge credential" })).toBeNull();
  expect(startButton()).toBeEnabled();
  const literalZero = await run();
  expect(literalZero).toEqual({
    selection: "team-harness", sandbox: "gcpbatch",
    startEnv: { REWARDKIT_JUDGE: { value: "codex" }, REWARDKIT_MODEL: { value: "m1" } },
    startArgs: [], teamSeats: { lead: { credentialId: KEY } },
  });
  expect(literalZero).not.toHaveProperty("env");
  expect(literalZero).not.toHaveProperty("judgeCredentialId");

  // Nonempty exact arguments also stay on script grading.
  await userEvent.click(screen.getByRole("button", { name: "Add argument" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Argument 1" }), { target: { value: "--preflight" } });
  expect(await run()).toEqual({
    selection: "team-harness", sandbox: "gcpbatch",
    startEnv: { REWARDKIT_JUDGE: { value: "codex" }, REWARDKIT_MODEL: { value: "m1" } },
    startArgs: ["--preflight"], teamSeats: { lead: { credentialId: KEY } },
  });

  // Toggling exact arguments off restores ordinary site-graded mode with FILE sign-in.
  await userEvent.click(screen.getByRole("checkbox", { name: "Pass exact arguments" }));
  const restored = await run();
  expect(restored).toEqual({
    selection: "team-harness", sandbox: "gcpbatch", startEnv: {},
    env: { REWARDKIT_JUDGE: "codex", REWARDKIT_MODEL: "m1" }, judgeCredentialId: FILE,
    teamSeats: { lead: { credentialId: KEY } },
  });
  expect(restored).not.toHaveProperty("startArgs");
});

it.each([
  { what: "a package with no team", tags: [], ready: "Run the package's start.sh" },
  { what: "a team the panel cannot read", tags: ["team-harness"], ready: "Retry team setup" },
])("hides Grading on exact arguments for $what and restores without leaking hidden values", async ({ tags, ready }) => {
  const siteOffer: StartEnvOptions = {
    ...OFFER, site_grades: true, verifier_in_place_names: ["REWARDKIT_JUDGE", "GRADER_FLAG"],
    verifier_required_names: [], judge_env_prefix: "JUDGE_ENV_",
  };
  vi.mocked(fetch).mockImplementation(async (url) => String(url).endsWith("/start-env")
    ? Response.json(siteOffer) : Response.json({ detail: "unreadable" }, { status: 409 }));
  render(<Page modes={SEPARATE} tags={tags} />, { wrapper: liveWrapper().Wrapper });
  await toggle();
  await screen.findByText(ready);
  await pickJudge("openrouter");

  // Turn exact arguments on: Grading hides, REWARDKIT_JUDGE row appears in form.
  await userEvent.click(screen.getByRole("checkbox", { name: "Pass exact arguments" }));
  expect(screen.queryByRole("heading", { name: "Grading" })).toBeNull();
  await userEvent.type(screen.getByLabelText("REWARDKIT_JUDGE value"), "codex");
  const exactSent = await run();
  expect(exactSent).toEqual({
    selection: "team-harness", sandbox: "gcpbatch",
    startEnv: { REWARDKIT_JUDGE: { value: "codex" } }, startArgs: [],
  });
  expect(exactSent).not.toHaveProperty("env");
  expect(exactSent).not.toHaveProperty("judgeCredentialId");

  // Turn exact arguments off: Grading returns, and hidden REWARDKIT_JUDGE value does not leak.
  await userEvent.click(screen.getByRole("checkbox", { name: "Pass exact arguments" }));
  expect(screen.getByRole("heading", { name: "Grading" })).toBeVisible();
  expect(screen.queryByLabelText("REWARDKIT_JUDGE value")).toBeNull();
  const restored = await run();
  expect(restored).toEqual({
    selection: "team-harness", sandbox: "gcpbatch", startEnv: {},
    env: { REWARDKIT_JUDGE: "openrouter/m1" }, judgeCredentialId: ROUTER,
  });
  expect(restored).not.toHaveProperty("startArgs");
});

it("falls back to script judge setup when server reports site_grades false (JDjim) or verifier env is filled", async () => {
  const jdJimOffer: StartEnvOptions = {
    ...OFFER, site_grades: false, verifier_in_place_names: ["GRADER_FLAG", "REWARDKIT_JUDGE"],
    verifier_required_names: [], judge_env_prefix: "JUDGE_ENV_",
  };
  vi.mocked(fetch).mockImplementation(async (url) => Response.json(
    String(url).endsWith("/start-env") ? jdJimOffer : { tasks: { [TASK]: PLAN }, trials: "1" },
  ));
  render(<Page modes={SEPARATE} />, { wrapper: liveWrapper().Wrapper });
  await toggle();
  await screen.findByText("Team lineup");
  expect(options("judge")).toEqual(["Task default", "Judge claude-code", "Judge codex", "Judge openrouter"]);
  await pickJudge("codex");
  expect(screen.queryByRole("combobox", { name: "judge credential" })).toBeNull();
  const sent = await run();
  expect(sent.startEnv).toEqual({ REWARDKIT_JUDGE: { value: "codex" }, REWARDKIT_MODEL: { value: "m1" } });
  expect(sent).not.toHaveProperty("env");
  expect(sent).not.toHaveProperty("judgeCredentialId");
});

it("falls back to script judge setup when a verifier env or added JUDGE_ENV_* name is filled, then restores", async () => {
  const verifierOffer: StartEnvOptions = {
    ...OFFER,
    names: [...OFFER.names, { name: "GRADER_FLAG", optional: false }],
    site_grades: true,
    verifier_in_place_names: ["GRADER_FLAG", "REWARDKIT_JUDGE"],
    verifier_required_names: [],
    judge_env_prefix: "JUDGE_ENV_",
  };
  vi.mocked(fetch).mockImplementation(async (url) => Response.json(
    String(url).endsWith("/start-env") ? verifierOffer : { tasks: { [TASK]: PLAN }, trials: "1" },
  ));
  render(<Page modes={SEPARATE} />, { wrapper: liveWrapper().Wrapper });
  await toggle();
  await screen.findByText("Team lineup");
  await pickJudge("codex");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "judge credential" }), FILE);

  // Filling a verifier env var drops FILE and switches to script grading.
  const flag = screen.getByLabelText("GRADER_FLAG value");
  await userEvent.type(flag, "1");
  expect(screen.queryByRole("combobox", { name: "judge credential" })).toBeNull();
  const inPlaceSent = await run();
  expect(inPlaceSent.startEnv).toEqual({
    GRADER_FLAG: { value: "1" }, REWARDKIT_JUDGE: { value: "codex" }, REWARDKIT_MODEL: { value: "m1" },
  });
  expect(inPlaceSent).not.toHaveProperty("judgeCredentialId");

  // Clearing restores ordinary mode with FILE sign-in.
  await userEvent.clear(flag);
  expect(await run()).toMatchObject({ judgeCredentialId: FILE, startEnv: {} });

  // Adding and filling JUDGE_ENV_CUSTOM also switches to script grading, and clearing restores.
  await userEvent.type(screen.getByLabelText("Add a name"), "JUDGE_ENV_CUSTOM");
  await userEvent.click(screen.getByRole("button", { name: "Add" }));
  const custom = screen.getByLabelText("JUDGE_ENV_CUSTOM value");
  await userEvent.type(custom, "v");
  expect(screen.queryByRole("combobox", { name: "judge credential" })).toBeNull();
  await userEvent.clear(custom);
  expect(await run()).toMatchObject({ judgeCredentialId: FILE, startEnv: {} });
});

it.each([
  { what: "team setup", tags: ["team-harness"], ready: "Team lineup" },
  { what: "solo setup", tags: [], ready: "Run the package's start.sh" },
])("keeps picker usable with truthful Task default for required REWARDKIT_JUDGE on $what: no pick -> pick -> clear", async ({ tags, ready }) => {
  const reqOffer: StartEnvOptions = {
    ...OFFER,
    site_grades: true,
    verifier_in_place_names: ["REWARDKIT_JUDGE"],
    verifier_required_names: ["REWARDKIT_JUDGE"],
    judge_env_prefix: "JUDGE_ENV_",
  };
  vi.mocked(fetch).mockImplementation(async (url) => Response.json(
    String(url).endsWith("/start-env") ? reqOffer : { tasks: { [TASK]: PLAN }, trials: "1" },
  ));
  render(<Page modes={SEPARATE} tags={tags} />, { wrapper: liveWrapper().Wrapper });
  await toggle();
  await screen.findByText(ready);

  // 1. No pick: picker is visible and offers ordinary site-graded judges (including gateway-only deepseek),
  //    and the empty option truthfully reads "Task default" (server falls back to script grading).
  expect(screen.getByRole("heading", { name: "Grading" })).toBeVisible();
  expect(options("judge")).toEqual(["Task default", "Judge claude-code", "Judge codex", "Judge deepseek", "Judge openrouter"]);
  expect(screen.getByRole("combobox", { name: "judge" })).toHaveDisplayValue("Task default");
  expect(startButton()).toBeEnabled();
  const noPick = await run();
  expect(noPick).toEqual({ selection: "team-harness", sandbox: "gcpbatch", startEnv: {} });
  expect(noPick).not.toHaveProperty("env");
  expect(noPick).not.toHaveProperty("judgeCredentialId");

  // 2. Picking a routed judge before selecting a model keeps the site-graded picker open.
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "judge" }), "openrouter");
  expect(screen.getByRole("heading", { name: "Grading" })).toBeVisible();
  expect(screen.getByRole("combobox", { name: /^judge model/ })).toBeVisible();

  // 3. Pick codex + FILE sign-in: site grades, requires a judge credential (not "Task default").
  await pickJudge("codex");
  expect(options("judge credential")[0]).toBe("choose a judge credential…");
  expect(startButton()).toBeDisabled();
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "judge credential" }), FILE);
  expect(startButton()).toBeEnabled();
  expect(await run()).toEqual({
    selection: "team-harness", sandbox: "gcpbatch", startEnv: {},
    env: { REWARDKIT_JUDGE: "codex", REWARDKIT_MODEL: "m1" }, judgeCredentialId: FILE,
  });

  // 4. Clear back to Task default: picker stays usable, no hidden judge/login leaked in payload.
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "judge" }), "");
  expect(screen.getByRole("combobox", { name: "judge" })).toHaveDisplayValue("Task default");
  expect(startButton()).toBeEnabled();
  const cleared = await run();
  expect(cleared).toEqual({ selection: "team-harness", sandbox: "gcpbatch", startEnv: {} });
  expect(cleared).not.toHaveProperty("env");
  expect(cleared).not.toHaveProperty("judgeCredentialId");
});

/** Build an AGY roster row matching the registry shape (`agent_option`, `catalogField: "efforts"`, `oauth_subscription`/`api_proxy`). */
function agyRow(models = [{ ...model("gemini-3.8-flash-low"), harborModelName: "antigravity/gemini-3.8-flash-low", provider: "antigravity", price: null, efforts: ["low"] }], freshness: "fresh" | "stale" = "fresh", required = true): AgentRosterEntry {
  const catalog = { state: "credential_derived" as const, freshness, userListed: false, choices: models.map((item) => item.providerModelId), models };
  return {
    ...openRouterAgent("antigravity-cli", []),
    credentialProvider: "antigravity", credentialKinds: ["oauth_subscription", "api_proxy"],
    satisfyingCredentialId: AGY_PROXY, satisfyingCredentialSource: "byo_api_key",
    routing: { classification: "subscription-cli", acceptedProviders: ["antigravity"], credentialChannel: "harbor_env", evidenceFreshness: "fresh" },
    modelRoutes: [], modelCatalog: catalog,
    credentialChoices: [{ credentialId: AGY_PROXY, label: "agy proxy", kind: "api_proxy", source: "byo_api_key", preferred: true, modelCatalog: catalog }],
    launchOptions: [{ name: "reasoning_effort", kind: "enum", source: "agent_option", catalogField: "efforts", choices: ["low", "medium", "high"], required }],
  };
}

it("hides the second Low dropdown on AGY Task default initially and after returning from an explicit proxy", async () => {
  const agyPlan = { ...PLAN, members: [{ ...PLAN.members[0]!, cli: "agy", harnesses: ["antigravity-cli"], model: "gemini-helium-high", reasoning: "high", reasoning_in_command: false }] };
  const agyOffer = { ...OFFER, agent_logins: [{ credential_id: AGY_PROXY, clis: ["antigravity-cli"] }] };
  roster = selectorRoster([agyRow()]);
  vi.mocked(fetch).mockImplementation(async (url) => Response.json(
    String(url).endsWith("/start-env") ? agyOffer : { tasks: { [TASK]: agyPlan }, trials: "1" },
  ));
  await show();
  await toggle();
  await edit("lead");
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "antigravity-cli");
  const route = await screen.findByRole("combobox", { name: "antigravity-cli route" });
  expect(route).toHaveDisplayValue("Task default");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "antigravity-cli model" }), "gemini-3.8-flash-low");
  await waitFor(() => expect(screen.queryByRole("combobox", { name: "antigravity-cli reasoning effort" })).toBeNull());
  const initial = await run();
  expect(initial.teamSeats).toEqual({
    lead: { harness: "antigravity-cli", providerModelId: "gemini-3.8-flash-low", options: { reasoning_effort: "low" }, selectedFields: ["model"] },
  });

  await userEvent.selectOptions(route, AGY_PROXY);
  await waitFor(() => expect(route).toHaveValue(AGY_PROXY));
  expect(screen.queryByRole("combobox", { name: "antigravity-cli reasoning effort" })).toBeNull();
  expect((await run()).teamSeats).toEqual({
    lead: { harness: "antigravity-cli", providerModelId: "gemini-3.8-flash-low", credentialId: AGY_PROXY, options: { reasoning_effort: "low" }, selectedFields: ["model"] },
  });

  await userEvent.selectOptions(route, "unpicked");
  await waitFor(() => expect(route).toHaveValue("unpicked"));
  expect(screen.queryByRole("combobox", { name: "antigravity-cli reasoning effort" })).toBeNull();
  expect((await run()).teamSeats).toEqual({
    lead: { harness: "antigravity-cli", providerModelId: "gemini-3.8-flash-low", options: { reasoning_effort: "low" }, selectedFields: ["model"] },
  });
});

it("keeps optional, multi-effort, stale, and unavailable options relaxed in startShRow", () => {
  const seat = { ...PLAN.members[0]!, cli: "agy", harnesses: ["antigravity-cli"], model: "gemini-helium", reasoning: "high", reasoning_in_command: false };
  const fixedPick = { harness: "antigravity-cli", providerModelId: "gemini-3.8-flash-low" };
  const multi = [{ ...model("gemini-3.8-flash"), harborModelName: "antigravity/gemini-3.8-flash", provider: "antigravity", price: null, efforts: ["low", "medium", "high"] }];
  const unavailable = [{ ...model("gemini-3.8-flash-low", { available: false }), harborModelName: "antigravity/gemini-3.8-flash-low", provider: "antigravity", price: null, efforts: ["low"] }];

  expect(startShRow(agyRow(undefined, "fresh", false), fixedPick, seat).launchOptions?.[0]).toMatchObject({ required: false, unset: "Task default (high)" });
  expect(startShRow(agyRow(multi, "fresh", true), { ...fixedPick, providerModelId: "gemini-3.8-flash" }, seat).launchOptions?.[0]).toMatchObject({ required: false, unset: "Task default (high)" });
  expect(startShRow(agyRow(undefined, "stale", true), fixedPick, seat).launchOptions?.[0]).toMatchObject({ required: false, unset: "Task default (high)" });
  expect(startShRow(agyRow(unavailable, "fresh", true), fixedPick, seat).launchOptions?.[0]).toMatchObject({ required: false, unset: "Task default (high)" });

  // Explicit login whose package model does not encode `-high` still keeps required fixed effort.
  const kept = startShRow(agyRow(), { ...fixedPick, credentialId: AGY_PROXY }, seat).launchOptions?.[0];
  expect(kept?.required).toBe(true);
  expect(kept?.unset).toBeUndefined();
});
