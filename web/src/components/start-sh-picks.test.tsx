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

const member = { name: "lead", cli: "codex", model: "gpt-5", start: "now", role: "lead", reasoning: "high",
  model_in_command: true, reasoning_in_command: true };
const PLAN = { members: [member, { ...member, name: "worker", cli: "claude", model: "opus", role: "worker" }],
  lineups: "1", trials: "1", experiment: "", compute: null, pricing: null };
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
