import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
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

/** Separate cli, model and effort records as STA-1614 sends them. */
function agentTrio(cli: string, lane: string | null = null, inheritedFrom = "workflow") {
  return [
    {
      workflow: WF, lane, name: "cli", type: "choice", label: "Agent CLI", help: "CLI help.", placeholder: null,
      choices: [
        { value: "claude", label: "Name of claude", models: [{ value: "claude-opus-5-5", efforts: ["high"] }] },
        { value: "codex", label: "Name of codex", models: [{ value: "gpt-6.3-astra", efforts: ["high"] }] },
        { value: "new-cli", label: "Name of new-cli", models: [{ value: "m1", efforts: [] }] },
      ],
      value: cli, set: true, inherited_from: inheritedFrom, withheld: null,
    },
    {
      workflow: WF, lane, name: "model", type: "model", label: "Model", help: "Model help.", placeholder: null,
      choices: null, value: cli === "codex" ? "gpt-6.3-astra" : "claude-opus-5-5", set: true,
      inherited_from: inheritedFrom, withheld: null,
    },
    {
      workflow: WF, lane, name: "effort", type: "effort", label: "Effort", help: "Effort help.", placeholder: null,
      choices: null, value: "", set: false, inherited_from: inheritedFrom, withheld: null,
    },
  ];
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

/** Stand in for the app: the service's settings records and the app's credential read. */
function app({
  owner = USER,
  settings = agentTrio("claude"),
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
    reads: [] as string[],
    status: 200,
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
    if (path.startsWith(`/refinement/workflows/${WF}/settings`)) {
      return new Response(JSON.stringify({ format: 1, settings, setting_texts: [] }));
    }
    if (path.endsWith("/database")) return new Response(JSON.stringify({ is_set: false, connections: [] }));
    if (!path.startsWith(CREDENTIALS)) throw new Error(`unexpected fetch ${String(input)}`);
    made.reads.push(path);
    if (made.status !== 200) return new Response(JSON.stringify({ detail: "Made up." }), { status: made.status });
    return new Response(JSON.stringify({ clis: made.clis, choices: made.choices, picks: made.picks }));
  }));
  return made;
}

function renderPage(lane?: string) {
  const { Wrapper } = liveWrapper();
  return render(<WorkflowSettingsView workflowId={WF} lane={lane} />, { wrapper: Wrapper });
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

it("draws no Sign-in or key select rows, shows which credential is really used, and links to Settings, Plugins", async () => {
  const made = app({
    settings: [...agentTrio("claude"), ...agentTrio("claude", "mac")],
    choices: [choice("", "planner", TEAM)],
  });
  renderPage("mac");

  expect(await screen.findByText(/Planner: team_key \(saved for Refactors\) · Builder: work_account \(default\)\./)).toBeInTheDocument();
  expect(screen.queryByRole("group", { name: "Sign-in or key" })).toBeNull();
  expect(screen.queryByRole("combobox", { name: "Planner" })).toBeNull();
  expect(screen.queryByRole("combobox", { name: "Builder" })).toBeNull();
  expect(screen.getByRole("link", { name: "Settings, Plugins, Workflow refinement" })).toHaveAttribute(
    "href",
    "/settings?section=plugins&plugin=workflow-refinement",
  );
  expect(made.reads).toEqual([`${CREDENTIALS}?lane=mac`]);
});

it("shows what Settings, Plugins picked where CLI, model and effort all say default", async () => {
  const pick = { plugin: "workflow-refinement", agent: { cli: "codex", model: "made-up-codex", effort: "high" } };
  app({
    settings: agentTrio("claude", null, "default"),
    clis: [canRun("codex", [CODEX])],
    picks: [
      { ...pick, role: "planner", credential: CODEX, problem: null },
      { ...pick, role: "builder", credential: TEAM, problem: "choice_removed" },
    ],
  });
  renderPage();

  expect(await screen.findByRole("combobox", { name: "Agent CLI" })).toHaveValue("codex");
  expect(screen.getByRole("combobox", { name: "Model" })).toHaveValue("made-up-codex");
  expect(screen.getByRole("combobox", { name: "Effort" })).toHaveValue("high");
  expect(screen.getByText(/Planner: codex_account \(Settings, Plugins\) · Builder: team_key \(removed\) \(Settings, Plugins\) was removed\./)).toBeVisible();
});

it("warns when no sign-in or key is available or when several exist with no default", async () => {
  const view = app({ clis: [canRun("claude-code", [])] });
  const first = renderPage();
  expect(await screen.findByText("Using no sign-in or key for Name of claude.")).toBeInTheDocument();
  first.unmount();

  view.clis = [canRun("claude-code", [WORK, TEAM], { default_id: null, default_problem: "credential_ambiguous" })];
  renderPage();
  expect(await screen.findByText("Using more than one sign-in or key for Name of claude, none set as default.")).toBeInTheDocument();
});

it("asks for no credentials and shows no link for someone the workflow is shared with", async () => {
  const made = app({ owner: "someone-else" });
  renderPage();

  expect(await screen.findByRole("group", { name: "Agent CLI" })).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "Settings, Plugins, Workflow refinement" })).toBeNull();
  expect(made.reads).toEqual([]);
});

it("offers Retry when the credentials read fails, and stays silent on 404", async () => {
  const user = userEvent.setup();
  const made = app();
  made.status = 500;
  renderPage();

  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load your sign-ins and keys.");
  made.status = 200;
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("Using work_account (default).")).toBeInTheDocument();
});

it("updates live when a credential or Settings, Plugins pick changes", async () => {
  const picked = (credential: Saved) => ["planner", "builder"].map((role) => ({
    plugin: "workflow-refinement", role, agent: { cli: "claude-code", model: "claude-opus-5-5", effort: "" }, credential, problem: null,
  }));
  const made = app({ picks: picked(TEAM) });
  live.picks = [{ credentialId: TEAM.credential_id }];
  const view = renderPage();

  expect(await screen.findByText("Using team_key (Settings, Plugins).")).toBeInTheDocument();

  made.picks = picked(WORK);
  live.picks = [{ credentialId: WORK.credential_id }];
  view.rerender(<WorkflowSettingsView workflowId={WF} lane={undefined} />);
  await waitFor(() => expect(screen.getByText("Using work_account (Settings, Plugins).")).toBeInTheDocument());

  made.choices = [choice("", "planner", TEAM), choice("", "builder", TEAM)];
  await waitFor(() => expect(streamSubjects()).toContain(`credentials:${USER}`));
  act(() => emitChange([`credentials:${USER}`]));
  await waitFor(() => expect(screen.getByText("Using team_key (saved for Refactors).")).toBeInTheDocument());
});
