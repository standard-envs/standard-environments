import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { AgentRosterEntry, Credential, VerifierModes } from "@/contracts";
import type { StartEnvOptions } from "@/data/start-env-client";
import { emitChange, installFakeEventSource, liveWrapper, markReady } from "@/lib/live-events.test-support";

import { model, openRouterAgent, selectorRoster } from "./agent-selector.test-support";
import { teamJob } from "./team-lineup";
import { LineupHost } from "./team-lineup.test-support";

const TASK = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const KEY = "9a9e3327-38ae-451e-a486-cebc7ce60ff5";
const FILE = "c44d6bba-372d-4645-be3d-1867299e9067";
const TOKEN = "d13b3791-bba3-4ba8-a328-ad21f0696510";
const ROUTER = "5f0c1f0e-6d0b-4c39-9d5e-2f6a0f1f7f11";

/** One saved login as the vault lists it. */
function login(id: string, label: string, provider: string, kind: string): Credential {
  return { id, label, provider, kind, usable: true } as Credential;
}
const VAULT = [
  login(KEY, "work key", "openai", "api_key"),
  login(FILE, "codex sign-in", "openai", "oauth_subscription"),
  login(TOKEN, "claude token", "anthropic", "oauth_subscription"),
  login(ROUTER, "router key", "openrouter", "api_key"),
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
  harnesses: ["codex"], own_command: true, model_in_command: true, reasoning_in_command: true, named_reasoning: "high" as string | null };
const PLAN = { members: [member, { ...member, name: "worker", cli: "claude", harnesses: ["claude-code"], model: "opus", role: "worker" }],
  lineups: "1", trials: "1", experiment: "", compute: null, pricing: null };
/** Answer with a team whose lead, or its worker, differs from the usual one. */
function lead(more: Partial<typeof member>, worker: Partial<typeof member> = {}) {
  /** The API sends the effort an entry names beside the one its command can pass. */
  const named = (seat: Partial<typeof member>) => ({ ...(seat.reasoning !== undefined && { named_reasoning: seat.reasoning }), ...seat });
  const plan = { ...PLAN, members: [{ ...member, ...named(more) }, { ...PLAN.members[1], ...named(worker) }] };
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

/** The page around the setup. *modes* are what its task.toml says of the verifier. */
function Page({ modes, tags = ["team-harness"], contributor = "me" }: { modes?: VerifierModes; tags?: string[]; contributor?: string }) {
  return <LineupHost user="me" start={start} tasks={[{ id: TASK, title: "Team", tags, contributorId: contributor, verifierModes: modes }]}>
    Agent and judge
  </LineupHost>;
}
/** A team package's setup as its own page shows it. */
async function show(modes?: VerifierModes) {
  render(<Page modes={modes} />, { wrapper: liveWrapper().Wrapper });
  await screen.findByLabelText("Configure lead");
}
/** Answer that the version is not launched by a start.sh, so its team is an ordinary one. */
function ordinary() {
  vi.mocked(fetch).mockImplementation(async (url) => String(url).endsWith("/start-env")
    ? Response.json({ detail: "no start.sh to run" }, { status: 404 }) : Response.json({ tasks: { [TASK]: PLAN }, trials: "1" }));
}
/** Open one agent's editor, or close it. */
const edit = (name: string) => userEvent.click(screen.getByLabelText(`Configure ${name}`));
/** Open a member's card, already on its own harness where the roster has it, and move it to the requested one. */
async function replaceAgent(name: string, harness: string) {
  await edit(name);
  const browse = screen.queryByRole("button", { name: "Change harness or model" });
  if (browse) await userEvent.click(browse);
  const box = screen.getByRole("combobox", { name: "Harness" });
  if ((box as HTMLSelectElement).value !== harness) await userEvent.selectOptions(box, harness);
}
/** The words one select offers. */
const options = (name: string) =>
  within(screen.getByRole("combobox", { name })).getAllByRole("option").map((option) => option.textContent);
const startButton = () => screen.getByRole("button", { name: "Run" });
/** Start the run and return what the page asked for. */
async function run() {
  await userEvent.click(startButton());
  return teamJob(start.mock.lastCall?.[0][0]) as Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
}

it("asks beside the roster only for the names nothing else fills", async () => {
  vi.mocked(fetch).mockImplementation(async (url) => Response.json(String(url).endsWith("/start-env") ? OFFER : {
    tasks: { [TASK]: { ...PLAN, seat_keys: { lead: {
      id: KEY, provider: "openai", label: "work key", effort: "low", refusal: null,
    } } } }, trials: "1",
  }));
  await show();
  await edit("lead");

  expect(screen.getByLabelText("codex route")).toHaveDisplayValue("Task default");
  expect(screen.getByLabelText("codex model")).toHaveValue("gpt-5");
  expect(effort()).toHaveDisplayValue("Task default (high)");
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent("codex · gpt-5 · high");
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent("Task default");
  // The judge picker fills these names, so the form does not ask for them again.
  expect(screen.getByLabelText("PROXY value")).toBeVisible();
  expect(screen.queryByLabelText("REWARDKIT_JUDGE value")).toBeNull();
  expect(screen.queryByLabelText("CLAUDE_CODE_MODEL_EFFORT value")).toBeNull();
  // Nothing about start.sh is sent: the API reads the launcher from the version's task.toml.
  expect(await run()).toEqual({ selection: [], teamSeats: {} });
});

it("keeps a picked agent on the package's login until one is picked for it", async () => {
  await show();
  await replaceAgent("lead", "codex");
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

it("opens a seat on its own harness, model and effort, and sends only what is changed", async () => {
  await show();
  await edit("lead");
  expect(await screen.findByRole("combobox", { name: "codex model" })).toHaveValue("gpt-5");
  // Nothing is filled in or removed for a seat that was only looked at.
  expect(screen.queryByRole("button", { name: "Remove codex target" })).toBeNull();
  expect(screen.getByRole("button", { name: "Use task default" })).toBeDisabled();
  expect((await run()).teamSeats).toEqual({});

  await userEvent.selectOptions(screen.getByRole("combobox", { name: "codex model" }), "gpt-6");
  expect((await run()).teamSeats).toEqual({ lead: { harness: "codex", providerModelId: "gpt-6" } });
  await userEvent.click(screen.getByRole("button", { name: "Use task default" }));
  expect(await screen.findByRole("combobox", { name: "codex model" })).toHaveValue("gpt-5");
  expect((await run()).teamSeats).toEqual({});
});

it("offers a seat the proxies a launch takes by name, which no other form lists", async () => {
  const PROXY = "0949a67c-9b7d-4583-958a-9eabbbdfb622";
  VAULT.push(login(PROXY, "deepseek", "deepseek", "api_proxy"));
  const list = { ...listed, models: [{ ...listed.models[0]!, providerModelId: "deepseek-flash", harborModelName: "deepseek/deepseek-flash", efforts: ["low", "high"] }] };
  // The harness's own provider has no login here, so every other form calls it unavailable.
  roster = selectorRoster([{ ...tiered(["low", "high"]), state: "unavailable", reason: "no usable openai credential", credentialChoices: undefined,
    satisfyingCredentialId: undefined, satisfyingCredentialSource: undefined, namedProxies: [
    { credentialId: PROXY, provider: "deepseek", kind: "api_proxy", source: "byo_api_key", label: "deepseek", preferred: false, modelCatalog: list }] }]);
  vi.mocked(fetch).mockImplementation(async (url) => Response.json(String(url).endsWith("/start-env")
    ? { ...OFFER, agent_logins: [...OFFER.agent_logins, { credential_id: PROXY, clis: ["codex"] }] } : { tasks: { [TASK]: PLAN }, trials: "1" }));
  await show();
  await edit("lead");
  expect(within(screen.getByRole("combobox", { name: "Harness" })).queryByRole("option", { name: /unavailable/ })).toBeNull();
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "codex route" }), PROXY);
  await waitFor(() => expect(screen.getByLabelText("Configure lead")).toHaveTextContent("deepseek"));
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "codex model" }), "deepseek-flash");
  await userEvent.selectOptions(await screen.findByLabelText("codex reasoning effort"), "low");
  await waitFor(() => expect(startButton()).toBeEnabled());
  expect((await run()).teamSeats.lead).toMatchObject({ harness: "codex", providerModelId: "deepseek-flash", credentialId: PROXY,
    options: { reasoning_effort: "low" } });
  VAULT.pop();
});

it("names the effort a package applies where the seat's command has no place for one", async () => {
  lead({ reasoning: null, reasoning_in_command: false, named_reasoning: "high" }, { reasoning: null, reasoning_in_command: false, named_reasoning: null });
  await show();
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent("codex · gpt-5 · high");
  // One the task leaves open says so, in place of nothing.
  expect(screen.getByLabelText("Configure worker")).toHaveTextContent("claude · opus · default effort");
  await edit("lead");
  expect(await screen.findByLabelText("codex reasoning effort")).toHaveDisplayValue("Task default (high)");
});

it("starts an agent that several logins fit and none was picked for, on the package's login", async () => {
  const [signIn, key] = CODEX.credentialChoices!;
  roster = selectorRoster([{ ...CODEX, credentialChoiceRequired: true, satisfyingCredentialId: undefined,
    satisfyingCredentialSource: undefined, credentialChoices: [{ ...signIn!, credentialId: TOKEN }, key!] }]);
  const both = OFFER.agent_logins.map((login) => ({ ...login, clis: ["codex"] }));
  vi.mocked(fetch).mockImplementation(async (url) => Response.json(
    String(url).endsWith("/start-env") ? { ...OFFER, agent_logins: both } : { tasks: { [TASK]: PLAN }, trials: "1" }));
  await show();
  await replaceAgent("lead", "codex");
  expect(await screen.findByRole("combobox", { name: "codex route" })).toHaveDisplayValue("Task default");
  expect(options("codex route")).toEqual(["Task default", expect.stringContaining("work key"), expect.stringContaining("claude token")]);
  await waitFor(() => expect(screen.queryByText("Choose a credential for codex.")).toBeNull());
  expect(startButton()).toBeEnabled();
  expect((await run()).teamSeats).toEqual({});
});

it("offers no model of a harness whose only list is our gateway's", async () => {
  const list = { ...CODEX.gatewayModels! };
  roster = selectorRoster([{ ...openRouterAgent("pi"), credentialProvider: undefined, credentialKinds: [], satisfyingCredentialId: undefined,
    satisfyingCredentialSource: undefined, modelCatalog: list, gatewayModels: list }]);
  lead({}, { cli: "pi", harnesses: ["pi"] });
  await show();
  await replaceAgent("lead", "pi");
  expect(await screen.findByRole("combobox", { name: "pi route" })).toHaveDisplayValue("Task default");
  expect(screen.queryByRole("combobox", { name: "pi model" })).toBeNull();
  expect((await run()).teamSeats).toEqual({ lead: { harness: "pi" } });
  // A seat already on it names the model it runs, though there is no list to change it from.
  await edit("worker");
  expect(within(screen.getByRole("list", { name: "Selected run targets" })).getByText("opus")).toBeVisible();
});

it.each([true, false])("offers an agent only the harnesses its package's roster starts, and an ordinary team every one: %s", async (own) => {
  roster = selectorRoster([CODEX, openRouterAgent("aider")]);
  if (!own) ordinary();
  await show();
  await edit("lead");
  expect(options("Harness").join()).toMatch(/codex/i);
  expect(/aider/i.test(options("Harness").join())).toBe(!own);
});

it("offers a lineup for several packages only the harnesses and logins each of them takes", async () => {
  roster = selectorRoster([CODEX, openRouterAgent("aider")]);
  const other = "0b6f7c1e-3f0a-4c55-8a3d-3a7f5f0f2c11";
  const aider = { ...PLAN, members: [{ ...member, harnesses: ["codex"] }, { ...member, name: "worker", cli: "aider", harnesses: ["aider"] }] };
  vi.mocked(fetch).mockImplementation(async (url) => Response.json(String(url).includes(`${other}/start-env`)
    ? { ...OFFER, agent_logins: OFFER.agent_logins.slice(1) } : String(url).endsWith("/start-env") ? OFFER
      : { tasks: { [TASK]: PLAN, [other]: aider }, trials: "2" }));
  render(<LineupHost user="me" start={start} tasks={[TASK, other].map((id) => ({ id, title: id, tags: ["team-harness"], contributorId: "me" }))} />,
    { wrapper: liveWrapper().Wrapper });
  await userEvent.click(await screen.findByLabelText("Configure lead"));
  // The second package takes no key for codex, so one lineup for both cannot either.
  await waitFor(() => expect(options("codex route")).toEqual(["Task default"]));
  expect(options("Harness").join()).toMatch(/codex/i);
  expect(options("Harness").join()).not.toMatch(/aider|claude/i);

  await userEvent.selectOptions(screen.getByLabelText("Lineup for"), TASK);
  await userEvent.click(screen.getByLabelText("Configure lead"));
  expect(options("codex route")).toEqual(["Task default", expect.stringContaining("work key")]);
});

const effort = () => screen.queryByLabelText("codex reasoning effort");

it("keeps the package's effort for an agent left on its CLI until one is picked", async () => {
  roster = selectorRoster([tiered(["low", "high"])]);
  await show();
  await replaceAgent("lead", "codex");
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
  lead(seat, { cli: "codex", harnesses: ["codex"] });
  await show();
  await replaceAgent("lead", "codex");
  // The site admits any agent on the package's own login, so nothing is asked for yet.
  expect(await screen.findByRole("combobox", { name: "codex route" })).toHaveDisplayValue("Task default");
  expect(screen.queryByDisplayValue("select reasoning effort")).toBeNull();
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
  await replaceAgent("lead", "codex");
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
  await replaceAgent("lead", "codex");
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
  lead({ reasoning: "max", ...("seat" in more ? more.seat as object : {}) }, { cli: "codex", harnesses: ["codex"] });
  await show();
  await replaceAgent("lead", "codex");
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
  await replaceAgent("lead", "codex");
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
  await replaceAgent("lead", "codex");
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
  for (const name of ["lead", "worker"]) {
    await replaceAgent(name, "codex");
    await userEvent.selectOptions(await screen.findByRole("combobox", { name: "codex route" }), KEY);
  }
  expect(await screen.findByText("worker: reasoning_effort ultra is not offered for gpt-5.")).toBeVisible();
  expect(screen.getByLabelText("Configure lead")).not.toHaveAccessibleDescription(/ultra/);
});

it("leaves Start to the site where the page could not read the login's models", async () => {
  const row = tiered(["low", "high"]);
  roster = selectorRoster([row]);
  await show();
  await replaceAgent("lead", "codex");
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
  await replaceAgent("lead", "codex");
  expect(startButton()).toBeEnabled();
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "codex route" }), KEY);
  expect(await screen.findByText("lead: Pick a model to start the run.")).toBeVisible();
  expect(startButton()).toBeDisabled();
});

it("claims no effort for a picked agent whose effort was left to the package", async () => {
  await show();
  await replaceAgent("lead", "codex");
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "codex model" }), "gpt-6");
  await waitFor(() => expect(screen.getByLabelText("Configure lead")).toHaveTextContent("codex · gpt-6"));
  expect(screen.getByLabelText("Configure lead")).not.toHaveTextContent("high");
  expect(screen.getByLabelText("Configure lead")).not.toHaveTextContent("default effort");
});

it("offers an agent kept on its own CLI only the logins that can go to that CLI", async () => {
  await show();
  await edit("worker");
  expect(options("Credential")).toEqual(["Task default", expect.stringContaining("claude token")]);
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Credential" }), TOKEN);
  expect((await run()).teamSeats).toEqual({ worker: { credentialId: TOKEN } });
});

it("still starts a package whose team the panel cannot read", async () => {
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/start-env")
    ? Response.json(OFFER) : Response.json({ detail: "a hosted team cannot use members.0.image" }, { status: 409 })));
  render(<Page />, { wrapper: liveWrapper().Wrapper });
  expect(await screen.findByRole("button", { name: "Retry" })).toBeVisible();
  await userEvent.type(await screen.findByLabelText("PROXY value"), "box");
  expect(await run()).toEqual({ selection: "team-harness", startEnv: { PROXY: { value: "box" } } });
});

it("leaves a judge its package's login until one its grader can reach is picked", async () => {
  await show();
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
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "judge" }), "openrouter");
  expect(startButton()).toBeDisabled();
  await userEvent.selectOptions(screen.getByRole("combobox", { name: /^judge model/ }), "m1");
  expect((await run()).startEnv).toEqual({ REWARDKIT_JUDGE: { value: "openrouter/m1" } });

  // An ordinary run on the person's own key adds our gateway's prefix here.
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "judge credential" }), ROUTER);
  expect((await run()).startEnv).toEqual({ REWARDKIT_JUDGE: { value: "openrouter/m1" }, ...OFFER.judge_logins[1]!.env });
});

it("holds the launch and names the task when one added later cannot take a shared pick", async () => {
  const other = "0b6f7c1e-3f0a-4c55-8a3d-3a7f5f0f2c11";
  vi.mocked(fetch).mockImplementation(async (url) => Response.json(String(url).includes(`${other}/start-env`)
    ? { ...OFFER, agent_logins: [] } : String(url).endsWith("/start-env") ? OFFER : { tasks: { [TASK]: PLAN, [other]: PLAN }, trials: "2" }));
  /** The section with these tasks selected. */
  const page = (...ids: string[]) => <LineupHost user="me" start={start}
    tasks={ids.map((id) => ({ id, title: id === TASK ? "Roll call" : "Sprint", tags: ["team-harness"], contributorId: "me" }))} />;
  const { rerender } = render(page(TASK), { wrapper: liveWrapper().Wrapper });
  await userEvent.click(await screen.findByLabelText("Configure lead"));
  await userEvent.selectOptions(await screen.findByLabelText("codex route"), KEY);
  await waitFor(() => expect(screen.getByLabelText("Configure lead")).toHaveTextContent("work key"));

  rerender(page(TASK, other));
  expect(await screen.findByText("lead: this pick does not fit Sprint. Give that task its own lineup.")).toBeVisible();
  expect(startButton()).toBeDisabled();
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent("work key");

  // Its own lineup is what the task can run, and frees the other to keep the pick.
  await userEvent.selectOptions(screen.getByLabelText("Lineup for"), "Sprint");
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent("Task default");
  await replaceAgent("worker", "codex");
  await waitFor(() => expect(startButton()).toBeEnabled());
  await userEvent.click(startButton());
  const launches = start.mock.lastCall?.[0];
  expect(launches.map(({ taskIds, seats }: { taskIds: string[]; seats: Record<string, { credentialId?: string }> }) =>
    [taskIds, Object.keys(seats), seats.lead?.credentialId])).toEqual([[[TASK], ["lead"], KEY], [[other], ["lead", "worker"], undefined]]);
});

it.each([["a team", ["team-harness"]], ["no team", ["start-sh"]]])("holds a version with %s until its own launcher's settings are read", async (_what, tags) => {
  vi.mocked(fetch).mockImplementation(async (url) => String(url).endsWith("/start-env")
    ? new Response(null, { status: 503 }) : Response.json({ tasks: { [TASK]: PLAN }, trials: "1" }));
  render(<Page tags={tags} />, { wrapper: liveWrapper().Wrapper });
  const retry = await screen.findByRole("button", { name: "Retry" });
  expect(startButton()).toBeDisabled();
  expect(screen.queryByText("Agent and judge")).toBeNull();
  vi.mocked(fetch).mockImplementation(async (url) =>
    Response.json(String(url).endsWith("/start-env") ? OFFER : { tasks: { [TASK]: PLAN }, trials: "1" }));
  await userEvent.click(retry);
  await waitFor(() => expect(startButton()).toBeEnabled());
});

it("says which tasks one answer goes to when several ask for the same name", async () => {
  const other = "0b6f7c1e-3f0a-4c55-8a3d-3a7f5f0f2c11";
  render(<LineupHost user="me" start={start} tasks={[TASK, other].map((id) => ({
    id, title: id === TASK ? "Roll call" : "Sprint", tags: ["start-sh"], contributorId: "me" }))} />, { wrapper: liveWrapper().Wrapper });
  expect(await screen.findByText("PROXY · for Roll call, Sprint")).toBeVisible();
});

/** Answer for a package with no team, whose `.env.example` leaves *names* open. */
function solo(names: StartEnvOptions["names"], logins: StartEnvOptions["logins"] = OFFER.logins) {
  vi.mocked(fetch).mockImplementation(async () => Response.json({ ...OFFER, names, logins }));
}

it("sends each filled name as a saved login or a plain value, and leaves out the empty and the commented ones", async () => {
  solo(["PROXY", "TOKEN", "EMPTY", "__proto__"].map((name) => ({ name, optional: false })).concat({ name: "SEAT", optional: true }));
  render(<Page tags={[]} />, { wrapper: liveWrapper().Wrapper });
  await userEvent.selectOptions(await screen.findByLabelText("TOKEN login"), "work key · key");
  await userEvent.type(screen.getByLabelText("PROXY value"), "box");
  await userEvent.type(screen.getByLabelText("__proto__ value"), "kept");
  expect(screen.queryByLabelText("SEAT value")).toBeNull();
  const sent = await run();
  expect(sent.selection).toBe("team-harness");
  expect(JSON.stringify(sent.startEnv)).toBe(
    `{"PROXY":{"value":"box"},"TOKEN":{"credential":"${KEY}","part":"key"},"__proto__":{"value":"kept"}}`);
});

it("offers a login saved after the page opened, and drops one that was removed", async () => {
  solo([{ name: "PROXY", optional: false }]);
  render(<Page tags={[]} />, { wrapper: liveWrapper().Wrapper });
  await userEvent.selectOptions(await screen.findByLabelText("PROXY login"), "work key · key");
  act(markReady);
  solo([{ name: "PROXY", optional: false }], [{ credential_id: TOKEN, label: "new", part: "key" }]);
  act(() => emitChange(["credentials:me"]));
  await waitFor(() => expect(within(screen.getByLabelText("PROXY login")).getByText("new · key")).toBeInTheDocument());
  expect(await run()).toEqual({ selection: "team-harness" });
});

it("never asks for a version another person added", () => {
  render(<Page tags={[]} contributor="someone-else" />, { wrapper: liveWrapper().Wrapper });
  expect(screen.getByText("Agent and judge")).toBeVisible();
  expect(fetch).not.toHaveBeenCalled();
});

it("keeps the ordinary form for a version that starts nothing itself", async () => {
  ordinary();
  const { client, Wrapper } = liveWrapper();
  render(<Page tags={[]} />, { wrapper: Wrapper });
  await waitFor(() => expect(client.getQueryState(["start-env", "me", TASK])?.fetchStatus).toBe("idle"));
  expect(screen.getByText("Agent and judge")).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
});
