import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as tracesApi from "@/data/traces-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { WorkflowSettingsView } from "./workflow-settings";

/** The viewer's own picks as the app's live rows hold them. */
const live = vi.hoisted(() => ({ picks: undefined as object[] | undefined }));
vi.mock("@/lib/zero-reads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroPluginPicks: () => live.picks,
}));

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";
const CREDENTIALS = `/refinement/workflows/${WF}/credentials`;

const saved = (n: number, label: string, kind: string) => ({
  credential_id: `c0000000-0000-4000-8000-00000000000${n}`,
  label,
  kind,
});
type Saved = ReturnType<typeof saved>;
const WORK = saved(1, "work_account", "oauth_subscription");
const TEAM = saved(2, "team_key", "api_key");
const CODEX = saved(3, "codex_account", "oauth_subscription");

/** The agent setting's record as the service writes it, its CLI by the service's own name. */
function agent(cli: string, lane: string | null = null, over: Record<string, unknown> = {}) {
  return {
    workflow: WF, lane, name: "agent", type: "agent", label: "Agent", help: "Made up.",
    choices: ["claude", "codex", "new-cli"].map((value) => ({ value, label: `Name of ${value}`, models: [] })),
    value: { cli, model: "", effort: "" }, set: true, inherited_from: "workflow", withheld: null, ...over,
  };
}

/** What the app's route says one CLI, by the app's name, can run on. */
function canRun(cli: string, credentials: Saved[], over: Record<string, unknown> = {}) {
  return {
    cli, credentials,
    default_id: credentials[0]?.credential_id ?? null,
    default_problem: credentials.length ? null : "no_credential",
    ...over,
  };
}

/** A saved choice as the app's route answers it. */
function choice(lane: string, role: string, credential: Saved | null, problem: string | null = null) {
  return { lane, role, cli: "claude-code", credential, problem };
}

/** Stand in for the app: the service's settings records and the app's own two credential routes. */
function app({
  owner = USER,
  settings = [agent("claude")] as object[],
  clis = [canRun("claude-code", [WORK, TEAM])],
  choices = [] as ReturnType<typeof choice>[],
  picks = [] as object[],
} = {}) {
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
    folder_id: WF, owner_id: owner, name: "Refactors", created_at: "2026-12-04T10:00:00Z", groups: [],
    refinement: { repository: null },
  });
  const made = {
    clis,
    choices,
    picks,
    /** Every read of the credential route. */
    reads: [] as string[],
    saves: [] as { path: string; body: unknown }[],
    /** What a read of the credential route answers. */
    status: 200,
    hold: null as Promise<void> | null,
    /** What every save is refused with, when set. */
    refusal: null as { code: string; message: string } | null,
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
    if (path.startsWith(`/refinement/workflows/${WF}/settings`)) {
      return new Response(JSON.stringify({ format: 1, settings, setting_texts: [] }));
    }
    if (path.endsWith("/database")) return new Response(JSON.stringify({ is_set: false, connections: [] }));
    if (!path.startsWith(CREDENTIALS)) throw new Error(`unexpected fetch ${String(input)}`);
    if (init?.method === "PUT") {
      made.saves.push({ path, body: JSON.parse(String(init.body)) });
      await made.hold;
      if (made.refusal) return new Response(JSON.stringify({ detail: made.refusal }), { status: 409 });
    } else {
      made.reads.push(path);
      if (made.status !== 200) return new Response(JSON.stringify({ detail: "Made up." }), { status: made.status });
    }
    return new Response(JSON.stringify({ clis: made.clis, choices: made.choices, picks: made.picks }));
  }));
  return made;
}

function renderPage(lane?: string) {
  const { Wrapper } = liveWrapper();
  return render(<WorkflowSettingsView workflowId={WF} lane={lane} />, { wrapper: Wrapper });
}

async function signIns() {
  return within(await screen.findByRole("group", { name: "Sign-in or key" }));
}

/** A role's select, with the words of its options and of the one it shows. */
async function select(role: "Planner" | "Builder") {
  const box = (await signIns()).getByRole("combobox", { name: role }) as HTMLSelectElement;
  return { box, options: [...box.options].map((option) => option.textContent), shows: box.selectedOptions[0]?.textContent };
}

beforeEach(() => {
  installFakeEventSource();
  live.picks = undefined;
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("offers a lane the workflow's choice, and saves the lane's own under the app's CLI name", async () => {
  const user = userEvent.setup();
  const made = app({
    settings: [agent("claude"), agent("claude", "mac")],
    choices: [choice("", "planner", TEAM)],
  });
  renderPage("mac");

  const planner = await select("Planner");
  expect(planner.shows).toBe("Same as Refactors: team_key");
  expect(planner.options).toEqual(["Same as Refactors: team_key", "work_account · OAuth subscription", "team_key · API key"]);
  expect((await select("Builder")).shows).toBe("Your default: work_account");
  expect(made.reads).toEqual([`${CREDENTIALS}?lane=mac`]);

  await user.selectOptions(planner.box, WORK.credential_id);

  await waitFor(() => expect(made.saves).toEqual([
    { path: `${CREDENTIALS}/planner`, body: { lane: "mac", cli: "claude-code", credential_id: WORK.credential_id } },
  ]));
});

it("clears a choice with no credential, for the whole workflow with an empty lane", async () => {
  const user = userEvent.setup();
  const made = app({ choices: [choice("", "builder", TEAM)] });
  renderPage();
  const builder = await select("Builder");
  expect(builder.shows).toBe("team_key · API key");

  await user.selectOptions(builder.box, "");

  await waitFor(() => expect(made.saves).toEqual([
    { path: `${CREDENTIALS}/builder`, body: { lane: "", cli: "claude-code", credential_id: null } },
  ]));
});

it("follows the agent the lane runs with, not the workflow's", async () => {
  app({
    settings: [agent("claude"), agent("codex", "mac")],
    clis: [canRun("claude-code", [WORK]), canRun("codex", [CODEX])],
    choices: [choice("", "planner", WORK)],
  });
  renderPage("mac");

  const planner = await select("Planner");
  expect(planner.options).toEqual(["Your default: codex_account", "codex_account · OAuth subscription"]);
});

it("keeps a removed choice selected, and says what it stops", async () => {
  app({
    clis: [canRun("claude-code", [WORK])],
    choices: [
      choice("", "planner", TEAM, "choice_removed"),
      choice("", "builder", TEAM, "choice_unusable"),
    ],
  });
  renderPage();

  expect((await select("Planner")).shows).toBe("team_key (removed)");
  expect((await select("Builder")).shows).toBe("team_key (can't be used)");
  const row = await signIns();
  expect(row.getByText("This one was removed. The next refinement won't start until you choose another.")).toBeInTheDocument();
  expect(row.getByText("This one has expired or can't run Name of claude. The next refinement won't start until you choose another.")).toBeInTheDocument();
});

it("shows a lane the workflow's removed choice, with the same line", async () => {
  app({
    settings: [agent("claude"), agent("claude", "mac")],
    clis: [canRun("claude-code", [WORK])],
    choices: [choice("", "planner", TEAM, "choice_removed")],
  });
  renderPage("mac");

  expect((await select("Planner")).shows).toBe("Same as Refactors: team_key (removed)");
  expect((await signIns()).getByText("This one was removed. The next refinement won't start until you choose another.")).toBeInTheDocument();
});

it("lets a removed choice be cleared when there is nothing left to choose", async () => {
  const user = userEvent.setup();
  const made = app({
    clis: [canRun("claude-code", [])],
    choices: [choice("", "planner", null, "choice_removed")],
  });
  renderPage();
  const planner = await select("Planner");
  expect(planner.shows).toBe("A removed sign-in or key");

  await user.selectOptions(planner.box, "");

  await waitFor(() => expect(made.saves.map((save) => save.body)).toEqual([
    { lane: "", cli: "claude-code", credential_id: null },
  ]));
});

it("says there is no sign-in or key, with no empty select", async () => {
  app({ clis: [canRun("claude-code", [])] });
  renderPage();

  const row = await signIns();
  expect(row.getByText("No sign-in or key for Name of claude. Add one in Settings.")).toBeInTheDocument();
  expect(row.queryByRole("combobox")).toBeNull();
});

it.each([
  ["nothing saved", [] as ReturnType<typeof choice>[]],
  ["the planner's saved one removed", [choice("", "planner", TEAM, "choice_removed")]],
])("does not say to choose one where none is listed, with %s", async (_, choices) => {
  // What the route answers for a CLI the app cannot place: it lists none and refuses the default.
  app({ clis: [canRun("claude-code", [], { default_problem: "credential_unusable" })], choices });
  renderPage();

  const row = await signIns();
  expect(row.getByText("No sign-in or key for Name of claude. Add one in Settings.")).toBeInTheDocument();
  expect(row.queryByText(/Choose one here/)).toBeNull();
});

it("says to choose one when there are several and none is the default", async () => {
  app({
    clis: [canRun("claude-code", [WORK, TEAM], { default_id: null, default_problem: "credential_ambiguous" })],
  });
  renderPage();

  expect((await select("Planner")).shows).toBe("Your default (none set)");
  expect((await signIns()).getAllByText("You have more than one for Name of claude. Choose one here, or set a default in Settings."))
    .toHaveLength(2);
});

it("puts the saved one back and shows the route's sentence when a save is refused", async () => {
  const user = userEvent.setup();
  const made = app();
  made.refusal = { code: "choice_not_offered", message: "this one can't run this CLI" };
  renderPage();
  const planner = await select("Planner");

  await user.selectOptions(planner.box, TEAM.credential_id);

  expect(await (await signIns()).findByRole("alert")).toHaveTextContent("this one can't run this CLI");
  expect((await select("Planner")).shows).toBe("Your default: work_account");
  expect((await signIns()).queryByText("Saved.")).toBeNull();
});

it("draws no row, and asks for nothing, for someone the workflow is shared with", async () => {
  const made = app({ owner: "someone-else" });
  renderPage();

  expect(await screen.findByRole("group", { name: "Agent" })).toBeInTheDocument();
  expect(screen.queryByRole("group", { name: "Sign-in or key" })).toBeNull();
  expect(made.reads).toEqual([]);
});

it("draws no row, and asks for nothing, for a CLI it has no name for", async () => {
  const made = app({ settings: [agent("new-cli")] });
  renderPage();

  expect(await screen.findByRole("group", { name: "Agent" })).toBeInTheDocument();
  expect(screen.queryByRole("group", { name: "Sign-in or key" })).toBeNull();
  expect(made.reads).toEqual([]);
});

it("draws nothing, and no error, where the route answers 404", async () => {
  const made = app();
  made.status = 404;
  renderPage();

  expect(await screen.findByRole("group", { name: "Agent" })).toBeInTheDocument();
  await waitFor(() => expect(made.reads).toHaveLength(1));
  await act(() => new Promise((settled) => setTimeout(settled, 0)));
  expect(screen.queryByRole("group", { name: "Sign-in or key" })).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("offers Retry when the read fails for another reason", async () => {
  const user = userEvent.setup();
  const made = app();
  made.status = 500;
  renderPage();
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load your sign-ins and keys.");

  const summary = screen.getByRole("region", { name: "Loop settings" }).querySelector("summary")!;
  expect(summary).toBeVisible();
  await user.click(summary);
  await waitFor(() => expect(screen.getByRole("alert")).toBeVisible());
  made.status = 200;
  await user.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  await user.click(summary);
  expect(made.reads).toEqual([CREDENTIALS, CREDENTIALS]);

  expect((await select("Planner")).shows).toBe("Your default: work_account");
  expect(screen.queryByRole("alert")).toBeNull();
});

it("reads again when a notice says a credential changed", async () => {
  const made = app({ choices: [choice("", "planner", TEAM)] });
  renderPage();
  expect((await select("Planner")).shows).toBe("team_key · API key");

  made.clis = [canRun("claude-code", [WORK])];
  made.choices = [choice("", "planner", TEAM, "choice_removed")];
  await waitFor(() => expect(streamSubjects()).toContain(`credentials:${USER}`));
  act(() => emitChange([`credentials:${USER}`]));

  await waitFor(async () => expect((await select("Planner")).shows).toBe("team_key (removed)"));
});

it("reads again when another tab saves a choice", async () => {
  const made = app({ choices: [choice("", "planner", TEAM)] });
  renderPage();
  expect((await select("Planner")).shows).toBe("team_key · API key");

  made.choices = [choice("", "planner", WORK)];
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => emitChange([`refinement:${WF}`]));

  await waitFor(async () => expect((await select("Planner")).shows).toContain("work_account"));
});

it("shows what Settings, Plugins picked where neither the lane nor the workflow saved an agent", async () => {
  const pick = { plugin: "workflow-refinement", agent: { cli: "codex", model: "made-up-codex", effort: "high" } };
  app({
    settings: [agent("claude", null, { inherited_from: "default" })],
    clis: [canRun("codex", [CODEX])],
    picks: [
      { ...pick, role: "planner", credential: CODEX, problem: null },
      { ...pick, role: "builder", credential: TEAM, problem: "choice_removed" },
    ],
  });
  renderPage();

  expect((await select("Planner")).shows).toBe("From Settings, Plugins: codex_account");
  const picked = screen.getByRole("group", { name: "Agent" });
  expect(within(picked).getByLabelText("Harness")).toHaveValue("codex");
  expect(within(picked).getByLabelText("Effort")).toHaveValue("high");
  expect(picked).toHaveTextContent("made-up-codex");
  expect((await select("Builder")).shows).toBe("From Settings, Plugins: team_key (removed)");
  expect(screen.getByText("The one picked under Settings, Plugins was removed. The next refinement won't start until you choose another.")).toBeVisible();
});

it("says that the picked key was removed when it was the only one for its CLI", async () => {
  const removed = { plugin: "workflow-refinement", agent: { cli: "codex", model: "made-up-codex", effort: "high" }, credential: CODEX, problem: "choice_removed" };
  app({
    settings: [agent("codex", null, { inherited_from: "default" })],
    clis: [canRun("codex", [])],
    picks: ["planner", "builder"].map((role) => ({ ...removed, role })),
  });
  renderPage();

  expect((await select("Planner")).shows).toBe("From Settings, Plugins: codex_account (removed)");
  expect(screen.getAllByText("The one picked under Settings, Plugins was removed. The next refinement won't start until you choose another.")).toHaveLength(2);
});

it("reads again when another tab saves a pick under Settings, Plugins", async () => {
  /** The planner's pick, on *credential*. */
  const picked = (credential: Saved) => [{
    plugin: "workflow-refinement", role: "planner", agent: { cli: "claude-code", model: "made-up", effort: "" }, credential, problem: null,
  }];
  const made = app({ picks: picked(TEAM) });
  live.picks = [{ credentialId: TEAM.credential_id }];
  const view = renderPage();
  expect((await select("Planner")).shows).toBe("From Settings, Plugins: team_key");

  made.picks = picked(WORK);
  live.picks = [{ credentialId: WORK.credential_id }];
  view.rerender(<WorkflowSettingsView workflowId={WF} lane={undefined} />);

  await waitFor(async () => expect((await select("Planner")).shows).toBe("From Settings, Plugins: work_account"));
});

const separate = [
  {
    workflow: WF, lane: null, name: "cli", type: "choice", label: "Agent CLI", help: "CLI help.",
    choices: [
      { value: "claude", label: "Claude Code", models: [{ value: "claude-opus-5-5", efforts: ["high"] }] },
      { value: "codex", label: "Codex", models: [{ value: "gpt-6.2-sol", efforts: ["high"] }] },
    ],
    value: "claude", set: true, inherited_from: "workflow", withheld: null,
  },
  {
    workflow: WF, lane: null, name: "model", type: "model", label: "Model", help: "Model help.",
    choices: null, value: "claude-opus-5-5", set: true, inherited_from: "workflow", withheld: null,
  },
  {
    workflow: WF, lane: null, name: "effort", type: "effort", label: "Effort", help: "Effort help.",
    choices: null, value: "", set: false, inherited_from: "default", withheld: null,
  },
];

it("keeps RoleSelect clearing and the Settings, Plugins link for separate cli/model/effort records", async () => {
  const user = userEvent.setup();
  const made = app({
    settings: separate,
    clis: [canRun("claude-code", [WORK]), canRun("codex", [CODEX])],
    choices: [choice("", "planner", TEAM, "choice_removed")],
  });
  renderPage();

  const row = await signIns();
  expect(row.getByRole("link", { name: "Settings, Plugins, Workflow refinement" })).toHaveAttribute(
    "href",
    "/settings?section=plugins&plugin=workflow-refinement",
  );
  const planner = await select("Planner");
  expect(planner.shows).toBe("team_key (removed)");

  await user.selectOptions(planner.box, "");
  await waitFor(() => expect(made.saves).toEqual([
    { path: `${CREDENTIALS}/planner`, body: { lane: "", cli: "claude-code", credential_id: null } },
  ]));
});

it.each(["Planner", "Builder"] as const)("shows the late %s refusal while folded and clears it on explicit retry", async (role) => {
  const user = userEvent.setup();
  const made = app({ settings: role === "Planner" ? [agent("claude")] : separate });
  made.refusal = { code: "choice_not_offered", message: "Choice refused." };
  let release!: () => void;
  made.hold = new Promise<void>((resolve) => { release = resolve; });
  renderPage();
  const { box } = await select(role);
  const summary = screen.getByRole("region", { name: "Loop settings" }).querySelector("summary")!;
  expect(summary).toBeVisible();
  await user.selectOptions(box, TEAM.credential_id);
  await waitFor(() => expect(made.saves).toHaveLength(1));
  await user.click(summary);
  release();
  await waitFor(() => expect(screen.getByRole("alert")).toBeVisible());
  expect(screen.getByRole("alert")).toHaveTextContent("Choice refused.");
  expect(screen.getByRole("alert")).toHaveTextContent(role);
  await user.click(summary);
  expect(await (await signIns()).findByRole("alert")).toBeVisible();
  expect(box).toHaveValue("");
  made.refusal = null;
  await user.selectOptions(box, TEAM.credential_id);
  expect(await screen.findByText("Saved.")).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(made.saves.map(({ path }) => path)).toEqual(Array(2).fill(`${CREDENTIALS}/${role.toLowerCase()}`));
});
