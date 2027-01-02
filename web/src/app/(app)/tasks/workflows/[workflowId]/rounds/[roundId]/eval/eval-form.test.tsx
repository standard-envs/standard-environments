import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { key, login, offerModels } from "@/components/loop-model-combobox.test-support";
import * as analysesApi from "@/data/analyses-client";
import { refinementKeys } from "@/data/refinement-client";
import * as tracesApi from "@/data/traces-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, markReady } from "@/lib/live-events.test-support";

import { EvalFormView } from "./eval-form";
import RoundEvalPage from "./page";

const push = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";
const ROUND = "shop-web-1";
const PARENT = "eval-0123456789abcdef";
const LIBRARY = "cd14d2fa-f954-5a59-9c54-2d8aba279e27";
const AT = "2026-12-23T10:00:00Z";

/** One role of the form as the service lists it. */
function role(name: string, label: string, preset: string | null) {
  /** One CLI a role offers. */
  const cli = (value: string, words: string, model: string | null) => ({ value, label: words, efforts: ["low", "high"], model, effort: model ? "high" : null });
  return { role: name, label, default: preset, clis: [cli("codex", "Codex", "made-up-codex"), cli("claude-code", "Claude Code", "made-up-claude")] };
}

/** A refinement's team as the service lists it, or why it has none. */
function teamDoc(why: string | null = null) {
  return {
    folder: why ? null : "plugins/shop",
    members: why ? [] : [
      { name: "build", cli: "codex", model: "made-up-member", effort: "high", role: "builder", start: "on_message" },
      // The engine records a member's CLI as the program it runs, not as a role's CLI is named.
      { name: "lead", cli: "claude", model: "made-up-lead", effort: "", role: "", start: "now" },
    ],
    map_only: true,
    reason: why ? { code: "team_not_recorded", summary: why } : null,
  };
}

/** The form of a refinement that changed one skill, in the service's record format. */
function formDoc({ folders = ["skills/deploy"], rubric = true, team = undefined as ReturnType<typeof teamDoc> | undefined } = {}) {
  /** One field as the service lists it. */
  const field = (name: string, type: string, label: string, fallback: unknown, extra: object = {}) => ({
    name,
    type,
    label,
    help: "",
    choices: null as object[] | null,
    default: fallback,
    ...(extra as { placeholder?: string; minimum?: number }),
  });
  const mac = team && !team.reason;
  return {
    format: 1,
    form: {
      round: ROUND,
      source: { repository: "acme/toolkit", commit: "abc1234def", pull_request: null },
      folders,
      cut: false,
      rubric: { available: rubric, default: rubric, reason: null },
      counts: { findings: 6, causes: 2, worked: 4, sessions: 1 },
      fields: [
        field("scenarios", "long_text", "Scenarios", null),
        field("type", "choice", "Task type", "single", { choices: [{ value: "single", label: "Single" }, ...(mac ? [{ value: "mac", label: "MAC team" }] : [])] }),
        ...(mac ? [field("team_timeout_minutes", "number", "Team time limit", null, { minimum: 1, maximum: 1440, only_with: { field: "type", value: "mac" } })] : []),
        field("max_tasks", "number", "Tasks per source", null, { minimum: 1 }),
        field("check", "boolean", "Check", true),
        field("analyze", "boolean", "Analyze", true),
      ],
      roles: [role("builder", "Builder", "codex"), role("solver", "Solver", "codex"), role("judge", "Judge", null), role("review", "Review", "claude-code")],
      runs: [{ lane: "web", run: "run-1", seconds: 90_000, needs_time_limit: true }],
      running: [],
      newer_round: null,
      refused: null,
      actions: [{ id: "start", label: "Start eval", enabled: true, why_not: null, input: [] }],
      ...(team ? { team } : {}),
    },
  };
}

const KEYS = {
  clis: ["codex", "claude-code"].map((cli) => ({
    cli,
    credentials: [
      { credential_id: `${cli}-mine`, label: "Mine", kind: "api_key" },
      { credential_id: `${cli}-other`, label: "Other", kind: "api_key" },
    ],
    default_id: `${cli}-mine`,
    default_problem: null,
  })),
  choices: [],
};

type Answer = { status?: number; body: unknown };
const STARTED: Answer = { body: { evals: [{ id: "eval-1" }] } };

/** The settings' record of the workflow's own agent. */
const AGENT = {
  lane: "web", name: "agent", type: "agent", label: "Agent", help: "", set: true, inherited_from: "", withheld: null,
  value: { cli: "claude", model: "made-up-opus", effort: "" },
  choices: [{ value: "claude", label: "Claude Code", models: [{ value: "made-up-opus", efforts: ["high"] }] }],
};

/** Stand in for the app's reads of the form and what it starts from, and its start route. */
function app(form = formDoc(), settings: object[] = []) {
  const made = {
    /** Each start sent. */
    sent: [] as Record<string, unknown>[],
    /** The workflow's settings, as the next read finds them. */
    settings,
    /** What each next start answers, in order; the last one stays. */
    answers: [STARTED] as Answer[],
    /** The preview response for the entered draft. */
    teamCheck: undefined as ((body: Record<string, unknown>) => Answer) | undefined,
    /** What the sign-ins read answers, and what it waits for first. */
    keys: KEYS as object,
    unanswered: undefined as Promise<void> | undefined,
    /** A read that fails, by the end of its path. */
    down: "",
    downStatus: 503,
    seed: {} as Record<string, unknown>,
    /** What a start waits for before it is answered. */
    hold: undefined as Promise<void> | undefined,
    /** Map-id keyed build-form answers for `?map=` mode. */
    buildForms: {} as Record<string, Answer>,
    /** Captured POST /refinement/evals/{id}/build calls. */
    buildSent: [] as { evalId: string; body: Record<string, unknown> }[],
    /** Ordered answers for POST /refinement/evals/{id}/build. */
    buildAnswers: [STARTED] as Answer[],
  };
  const read = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const pathname = new URL(String(input), "http://localhost").pathname.toLowerCase();
    const workflow = `/refinement/workflows/${WF}`;
    const buildFormMatch = pathname.match(/\/refinement\/evals\/([^/]+)\/build-form$/);
    const buildPostMatch = pathname.match(/\/refinement\/evals\/([^/]+)\/build$/);
    let answer: Answer;
    if (made.down && pathname.endsWith(made.down)) answer = { status: made.downStatus, body: {} };
    else if (pathname.endsWith(`/eval-library/${LIBRARY}/variation`) || pathname.endsWith(`/eval-library/${PARENT}/variation`)) {
      const source = pathname.split("/").at(-2);
      answer = { body: { format: 1, seed: {
        variation_of: source, eval: PARENT, workflow: WF, round: ROUND, commit: "abc1234", folder: "skills/second",
        use_refinement_rubric: false, scenarios: "Parent scenario", check: false, analyze: false, max_tasks: 3,
        ...made.seed,
      } } };
    } else if (buildFormMatch) {
      answer = made.buildForms[buildFormMatch[1]] ?? { status: 404, body: { detail: "Eval not found" } };
    } else if (buildPostMatch && init?.method === "POST") {
      made.buildSent.push({
        evalId: buildPostMatch[1],
        body: JSON.parse(String(init.body)) as Record<string, unknown>,
      });
      await made.hold;
      answer = made.buildAnswers.length > 1 ? made.buildAnswers.shift()! : made.buildAnswers[0];
    } else if (pathname.endsWith(`${workflow}/rounds/${ROUND}/eval-form`)) answer = { body: form };
    else if (pathname.endsWith(`${workflow}/rounds/${ROUND}/team-check`) && made.teamCheck) {
      answer = made.teamCheck(JSON.parse(String(init?.body)));
    }
    else if (pathname.endsWith(`${workflow}/rounds/${ROUND}`)) {
      answer = { body: { format: 1, rounds: [{ id: ROUND, kind: "lane", workflow: WF, lane: "web", run: "run-1", group: null, sources: [], status: "done", stages: [], failure: null, actions: [] }], plans: [], plan_texts: [], comments: [], comment_texts: [], pull_requests: [] } };
    } else if (pathname.endsWith(`${workflow}/settings`)) answer = { body: { settings: made.settings, setting_texts: [] } };
    else if (pathname.endsWith(`${workflow}/credentials`)) {
      await made.unanswered;
      answer = { body: made.keys };
    }
    else if (pathname.endsWith(`${workflow}/rounds/${ROUND}/evals`) && init?.method === "POST") {
      made.sent.push(JSON.parse(String(init.body)) as Record<string, unknown>);
      await made.hold;
      answer = made.answers.length > 1 ? made.answers.shift()! : made.answers[0];
    } else throw new Error(`unexpected fetch ${init?.method ?? "GET"} ${pathname}`);
    return new Response(JSON.stringify(answer.body), { status: answer.status ?? 200 });
  });
  vi.stubGlobal("fetch", read);
  return Object.assign(made, { read });
}

/** Mount the page for the workflow's owner, unless told otherwise. */
function renderForm(owner = USER, page = <EvalFormView workflowId={WF} draftWorkflowId={WF} roundId={ROUND} />) {
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
    folder_id: WF, owner_id: owner, name: "shop", created_at: AT, groups: [], refinement: { repository: null },
  });
  const { client, Wrapper } = liveWrapper();
  return { ...render(page, { wrapper: Wrapper }), client };
}

/** One role's part of the form. */
function part(name: string) {
  return within(screen.getByRole("group", { name }));
}

/** The Start button, once the form is shown. */
async function startButton() {
  return screen.findByRole("button", { name: "Start eval" });
}

/** Pick a CLI for the judge, which has none to begin with. */
async function chooseJudge() {
  await userEvent.selectOptions(part("Judge").getByLabelText("Harness"), "codex");
}

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  push.mockClear();
});

afterEach(() => {
  cleanup();
  window.localStorage.clear();
  window.sessionStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

it("refreshes the direct eval on its round notice while keeping the existing draft slot", async () => {
  const workflowId = WF.toUpperCase();
  const key = "ge.eval-form.v1:" + USER + ":" + workflowId + ":" + ROUND;
  const id = "fad00000-0000-4000-8000-000000000001";
  window.sessionStorage.setItem(key, JSON.stringify({ id, values: { scenarios: "Kept scenario" } }));
  const made = app();
  const page = await RoundEvalPage({ params: Promise.resolve({ workflowId, roundId: ROUND }) });
  const { client } = renderForm(USER, page);
  const scenarios = await screen.findByLabelText("Scenarios");
  expect(scenarios).toHaveValue("Kept scenario");
  const subject = "refinement:" + WF + ":" + ROUND;
  await act(async () => markReady(["trace_folder:" + WF, "refinement:" + WF, subject]));
  await waitFor(() => expect(client.isFetching()).toBe(0));

  const before = made.read.mock.calls.length;
  await act(async () => emitChange(["refinement:" + WF + ":another-round"]));
  expect(made.read).toHaveBeenCalledTimes(before);
  await act(async () => emitChange([subject]));
  expect(made.read).toHaveBeenCalledTimes(before + 1);
  expect(String(made.read.mock.lastCall?.[0])).toContain("/refinement/workflows/" + WF + "/rounds/" + ROUND + "/eval-form");
  fireEvent.change(scenarios, { target: { value: "Edited scenario" } });
  expect(JSON.parse(window.sessionStorage.getItem(key)!)).toMatchObject({ id, values: { scenarios: "Edited scenario" } });
});

it("keeps Start off, with why, until the judge has a CLI", async () => {
  const made = app();
  renderForm();
  expect(await startButton()).toBeDisabled();
  expect(screen.getByText("Choose a CLI and a model for the judge.")).toBeVisible();
  await chooseJudge();
  expect(await startButton()).toBeEnabled();
  expect(made.sent).toEqual([]);
});

it("maps a team's workflow with the builder alone, once the time limit the run needs is typed", async () => {
  const made = app(formDoc({ folders: [], team: teamDoc() }));
  renderForm();
  const map = await screen.findByRole("button", { name: "Map the workflow" });
  const member = screen.getByText("made-up-member", { exact: false });
  expect(member).toBeVisible();
  expect(screen.getByText("made-up-lead", { exact: false })).toHaveTextContent("lead · Claude Code · made-up-lead · starts at once");
  // Who is in the team is listed with the type, not after every other field.
  expect(member.compareDocumentPosition(screen.getByLabelText("Task type")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(screen.queryAllByRole("group", { name: /^(Solver|Judge|Review)$/ })).toEqual([]);
  expect(map).toBeDisabled();
  expect(screen.getByText("Choose a team time limit.")).toBeVisible();
  expect(screen.queryByLabelText("Starting state")).toBeNull();
  await userEvent.type(screen.getByLabelText("Team time limit"), "240");
  await userEvent.click(map);
  await waitFor(() => expect(made.sent).toHaveLength(1));
  expect(made.sent[0]).toMatchObject({ folder: "plugins/shop", map_only: true, values: { type: "mac", team_timeout_minutes: 240 } });
  expect(Object.keys(made.sent[0].roles as object)).toEqual(["builder"]);
});

const opening = {
  id: "opening", name: "Shop opening", base: "rex-agent-teams", work_repo: "acme/shop",
  initial_checkout: "1234abc".padEnd(40, "0"), captured_at: AT, lane: "web", run: "run-1",
};

it("restores the chosen starting state and maps it with its base and the original refinement", async () => {
  const doc = formDoc({ folders: [], team: teamDoc() });
  Object.assign(doc.form, { state_packs: [{ ...opening, id: "other", name: "Other" }, opening] });
  const made = app(doc);
  const first = renderForm();
  const choice = await screen.findByLabelText("Starting state");
  expect(choice).toHaveDisplayValue("No state pack");
  fireEvent.change(choice, { target: { value: "opening" } });
  first.unmount();
  renderForm();
  expect(await screen.findByLabelText("Starting state")).toHaveValue("opening");
  for (const text of ["Sanitized state pack Shop opening", "Base environment rex-agent-teams", "acme/shop · 1234abc", AT, "web / run-1"]) {
    expect(document.body).toHaveTextContent(text);
  }
  fireEvent.change(screen.getByLabelText("Team time limit"), { target: { value: "240" } });
  fireEvent.click(screen.getByText("Map the workflow"));
  await waitFor(() => expect(made.sent).toHaveLength(1));
  expect(made.sent[0]).toMatchObject({
    state_pack: "opening", base: "rex-agent-teams", commit: "abc1234def", folder: "plugins/shop", map_only: true,
    values: { type: "mac", team_timeout_minutes: 240 },
  });
});

it("clears the selected starting state and maps without it after Start over", async () => {
  const doc = formDoc({ folders: [], team: teamDoc() });
  Object.assign(doc.form, { state_packs: [opening] });
  const made = app(doc);
  renderForm();
  const choice = await screen.findByLabelText("Starting state");
  fireEvent.change(choice, { target: { value: "opening" } });
  expect(choice).toHaveValue("opening");
  fireEvent.click(screen.getByRole("button", { name: "Start over" }));
  expect(screen.getByLabelText("Starting state")).toHaveValue("");
  fireEvent.change(screen.getByLabelText("Team time limit"), { target: { value: "240" } });
  fireEvent.click(screen.getByText("Map the workflow"));
  await waitFor(() => expect(made.sent).toHaveLength(1));
  expect(made.sent[0]).not.toHaveProperty("state_pack");
  expect(made.sent[0]).not.toHaveProperty("base");
});

it("builds a team variation with the starting state chosen for this draft", async () => {
  const doc = buildDoc();
  doc.form.runs = [{ lane: "web", run: "run-1", seconds: 90_000, needs_time_limit: true }];
  Object.assign(doc.form, { state_packs: [opening] });
  const made = app(doc);
  made.seed = { type: "mac", folder: "plugins/shop", team_timeout_minutes: 240 };
  renderForm(USER, await variationPage(PARENT));
  fireEvent.change(await screen.findByLabelText("Starting state"), { target: { value: "opening" } });
  fireEvent.click(screen.getByRole("radio", { name: "Build eval" }));
  fireEvent.change(part("Builder").getByLabelText("Harness"), { target: { value: "codex" } });
  fireEvent.click(screen.getByLabelText("Solver: same as builder"));
  fireEvent.change(part("Judge").getByLabelText("Harness"), { target: { value: "claude-code" } });
  fireEvent.click(screen.getByRole("button", { name: "Build eval" }));
  await waitFor(() => expect(made.sent).toHaveLength(1));
  expect(made.sent[0]).toMatchObject({
    map_only: false, variation_of: PARENT, state_pack: "opening", base: "rex-agent-teams",
    values: { type: "mac", team_timeout_minutes: 240 },
  });
});

it.each(["cleared", "withdrawn", "skill"])("omits the starting state and base after a %s choice", async (change) => {
  const doc = formDoc({ team: teamDoc() });
  const offers = [opening];
  Object.assign(doc.form, { state_packs: offers });
  const made = app(doc);
  const first = renderForm();
  fireEvent.change(await screen.findByLabelText("Task type"), { target: { value: "mac" } });
  fireEvent.change(screen.getByLabelText("Starting state"), { target: { value: "opening" } });
  if (change === "cleared") {
    fireEvent.change(screen.getByLabelText("Starting state"), { target: { value: "" } });
    expect(screen.queryByText("acme/shop", { exact: false })).toBeNull();
  } else if (change === "withdrawn") {
    first.unmount();
    offers.pop();
    renderForm();
    await screen.findByLabelText("Task type");
  } else {
    fireEvent.change(screen.getByLabelText("Task type"), { target: { value: "single" } });
    await chooseJudge();
  }
  if (change !== "cleared") expect(screen.queryByLabelText("Starting state")).toBeNull();
  if (change !== "skill") fireEvent.change(screen.getByLabelText("Team time limit"), { target: { value: "240" } });
  fireEvent.click(screen.getByText(change === "skill" ? "Start eval" : "Map the workflow"));
  await waitFor(() => expect(made.sent).toHaveLength(1));
  expect(made.sent[0]).not.toHaveProperty("state_pack");
  expect(made.sent[0]).not.toHaveProperty("base");
});

const savedPlan = {
  id: "checkout-saved", name: "Checkout scope plan", revision: "a".repeat(64),
  base_gym: "rex-agent-teams", state_pack_id: "opening", in_scope_count: 3, gap_count: 1, updated_at: AT,
};

it("restores a selected saved eval plan, submits its id and revision, and clears on Start over", async () => {
  const doc = formDoc();
  Object.assign(doc.form, { eval_plans: [savedPlan] });
  const made = app(doc);
  const first = renderForm();
  const picker = await screen.findByLabelText("Saved eval plan");
  expect(picker).toHaveDisplayValue("No saved eval plan");
  fireEvent.change(picker, { target: { value: "checkout-saved" } });
  first.unmount();
  renderForm();
  expect(await screen.findByLabelText("Saved eval plan")).toHaveValue("checkout-saved");
  for (const text of ["Saved eval plan Checkout scope plan", "aaaaaaaaaaaa", "Base gym rex-agent-teams", "3 in-scope components · 1 gap"]) {
    expect(document.body).toHaveTextContent(text);
  }
  fireEvent.click(screen.getByRole("button", { name: "Start over" }));
  expect(screen.getByLabelText("Saved eval plan")).toHaveValue("");

  fireEvent.change(screen.getByLabelText("Saved eval plan"), { target: { value: "checkout-saved" } });
  await chooseJudge();
  fireEvent.click(await startButton());
  await waitFor(() => expect(made.sent).toHaveLength(1));
  expect(made.sent[0]).toMatchObject({
    eval_plan_id: "checkout-saved",
    eval_plan_revision: "a".repeat(64),
  });
});

it.each(["cleared", "withdrawn"])("omits saved eval plan fields when %s", async (change) => {
  const doc = formDoc();
  const offers = [savedPlan];
  Object.assign(doc.form, { eval_plans: offers });
  const made = app(doc);
  const first = renderForm();
  fireEvent.change(await screen.findByLabelText("Saved eval plan"), { target: { value: "checkout-saved" } });
  if (change === "cleared") {
    fireEvent.change(screen.getByLabelText("Saved eval plan"), { target: { value: "" } });
  } else {
    first.unmount();
    offers.pop();
    renderForm();
    await screen.findByLabelText("Scenarios");
  }
  await chooseJudge();
  fireEvent.click(await startButton());
  await waitFor(() => expect(made.sent).toHaveLength(1));
  expect(made.sent[0]).not.toHaveProperty("eval_plan_id");
  expect(made.sent[0]).not.toHaveProperty("eval_plan_revision");
});

it("checks the edited member, shows its row problem and submits its typed override for the map", async () => {
  const doc = buildDoc();
  doc.form.folders = [];
  doc.form.runs = [{ lane: "web", run: "run-1", seconds: 120, needs_time_limit: false }];
  Object.assign(doc.form, { state_packs: [opening] });
  const made = app(doc);
  const plugin = { name: "shop", source: "plugins/shop" };
  const member = { name: "build", cli: "script", model: "", reasoning: "", seat: "", plugins: "shop", start: "now", may_message: "", role: "", command: "echo ready", ends_run: false };
  const problem = { field: "members.may_message", row: 0, code: "recipient_unknown", summary: "Choose a recipient listed in this draft." };
  const startProblem = { field: "members.plugins", row: 0, code: "plugin_cli", summary: "Choose a plugin that declares how to load this CLI." };
  made.answers = [{ status: 422, body: { detail: { summary: "Check the draft.", problems: [startProblem] } } }];
  made.teamCheck = ({ team_overrides }) => {
    const edited = (team_overrides as { members?: (typeof member)[] } | undefined)?.members?.[0] ?? member;
    const invalid = edited.may_message === "missing";
    return { body: { format: 1, team_check: {
      linked_plugins: [plugin],
      draft: invalid ? null : { plugins: [plugin], members: [edited], timeout_sec: 120, setup_timeout_sec: null },
      problems: invalid ? [problem] : [],
      commands: invalid ? [] : [{ row: 0, kind: "script", command: edited.command }],
    } } };
  };
  renderForm();
  const minutes = await screen.findByLabelText("Team time limit", { exact: true });
  fireEvent.change(minutes, { target: { value: "1.01" } });
  await userEvent.click(await screen.findByRole("button", { name: "Edit team" }));
  const row = await screen.findByRole("group", { name: "Member 1" });
  const routing = within(row).getByLabelText("May message");
  const map = screen.getByRole("button", { name: "Map the workflow" });
  const correction = screen.getByLabelText("Team time limit", { exact: true });
  expect(correction).toHaveValue(1.01);
  for (const value of ["1.01", "0.1", "1441"]) {
    fireEvent.change(correction, { target: { value } });
    expect(screen.getByRole("button", { name: "Check team" })).toBeDisabled();
    expect(map).toBeDisabled();
    fireEvent.submit(map.closest("form")!);
    expect(made.sent).toHaveLength(0);
  }
  fireEvent.change(correction, { target: { value: "2" } });
  expect(screen.getByLabelText("Team time limit (seconds)")).toHaveValue(120);
  for (const label of ["Team time limit (seconds)", "Setup time limit (seconds)"]) {
    const limit = screen.getByLabelText(label);
    fireEvent.change(limit, { target: { value: "1.5" } });
    expect(screen.getByRole("button", { name: "Check team" })).toBeDisabled();
    expect(map).toBeDisabled();
    fireEvent.submit(map.closest("form")!);
    expect(made.sent).toHaveLength(0);
    fireEvent.change(limit, { target: { value: "" } });
  }
  fireEvent.change(routing, { target: { value: "missing" } });
  expect(within(row).queryByText("Effective command")).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Check team" }));
  expect(await within(row).findByText(problem.summary)).toBeVisible();
  fireEvent.change(routing, { target: { value: "*" } });
  await userEvent.click(screen.getByRole("button", { name: "Check team" }));
  const preview = await within(row).findByText("echo ready", { selector: "pre > code" });
  expect(preview).toBeVisible();
  expect(preview.parentElement).toHaveAttribute("data-theme", "dark");
  fireEvent.change(screen.getByLabelText("Starting state"), { target: { value: "opening" } });
  fireEvent.click(screen.getByRole("radio", { name: "Build eval" }));
  expect(screen.queryByRole("group", { name: "Member 1" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Edit team" })).toBeNull();
  expect(screen.getByLabelText("Team time limit", { exact: true })).toHaveValue(2);
  fireEvent.click(screen.getByRole("radio", { name: "Map the workflow" }));
  const restoredRow = await screen.findByRole("group", { name: "Member 1" });
  expect(within(restoredRow).getByLabelText("May message")).toHaveValue("*");
  await userEvent.click(screen.getByRole("button", { name: "Map the workflow" }));
  await waitFor(() => expect(made.sent[0]).toMatchObject({
    map_only: true,
    state_pack: "opening",
    base: "rex-agent-teams",
    team_overrides: { members: [{ ...member, may_message: "*" }] },
  }));
  expect(await within(restoredRow).findByText(startProblem.summary)).toBeVisible();
});

it("shows only the service's reason when the refinement has no team", async () => {
  app(formDoc({ team: teamDoc("This refinement was made before teams were recorded.") }));
  renderForm();
  await startButton();
  expect(screen.getByText("This refinement was made before teams were recorded.")).toBeVisible();
  expect(screen.queryByRole("option", { name: "MAC team" })).toBeNull();
});

it("picks none of two changed skills, and sends the one picked", async () => {
  const made = app(formDoc({ folders: ["plugins/notes/skills/draft", "plugins/notes/skills/links"] }));
  renderForm();
  await startButton();
  await chooseJudge();
  expect(screen.getAllByRole("radio").filter((radio) => (radio as HTMLInputElement).checked)).toEqual([]);
  expect(await startButton()).toBeDisabled();
  expect(screen.getByText("Choose a skill.")).toBeVisible();
  await userEvent.click(screen.getByLabelText("links"));
  await userEvent.click(await startButton());
  await waitFor(() => expect(made.sent).toHaveLength(1));
  expect(made.sent[0].folder).toBe("plugins/notes/skills/links");
});

it("pairs a gateway model and key for the builder and the matching solver", async () => {
  const made = app();
  made.keys = { ...KEYS, clis: [offerModels(), KEYS.clis[1]] };
  renderForm();
  await startButton();
  await chooseJudge();
  const builder = part("Builder");
  fireEvent.click(builder.getByRole("button", { name: /^Model:/ }));
  fireEvent.change(builder.getByRole("searchbox"), { target: { value: "deepseek" } });
  await waitFor(() => expect(builder.queryByRole("option", { name: "deepseek-v4-pro" })).toBeVisible());
  fireEvent.click(builder.getByRole("option", { name: "deepseek-v4-pro" }));
  expect(builder.getByLabelText("Sign-in or key")).toHaveValue(key.credential_id);
  expect(builder.getByLabelText("Effort")).toHaveValue("");
  fireEvent.click(await startButton());
  const pick = { cli: "codex", model: "deepseek-v4-pro", effort: "", credential_id: key.credential_id };
  await waitFor(() => expect(made.sent[0]?.roles).toMatchObject({ builder: pick, solver: pick }));
});

it.each(["refresh", "remount", "absent", "removed"])("resolves both roles after the model key disappears (%s)", async (mode) => {
  const made = app();
  const offered = offerModels();
  const saved = { ...login, credential_id: "f0000000-0000-4000-8000-000000000002", label: "Work" };
  const choices = [{ lane: "", role: "builder", cli: "codex", credential: saved, problem: null }];
  made.keys = { choices, clis: [{ ...offered, credentials: [...offered.credentials, saved] }, KEYS.clis[1]] };
  const first = renderForm();
  await startButton();
  await chooseJudge();
  const builder = part("Builder");
  if (mode !== "absent") fireEvent.change(builder.getByLabelText("Sign-in or key"), { target: { value: login.credential_id } });
  fireEvent.click(builder.getByRole("button", { name: /^Model:/ }));
  fireEvent.change(builder.getByRole("searchbox"), { target: { value: "deepseek" } });
  fireEvent.click(await builder.findByRole("option", { name: "deepseek-v4-pro" }));
  expect(builder.getByLabelText("Sign-in or key")).toHaveValue(key.credential_id);

  const credentials = mode === "removed" ? [saved] : [login, saved];
  made.keys = { choices, clis: [{ ...offered, credentials, default_id: saved.credential_id }, KEYS.clis[1]] };
  if (mode === "remount") {
    first.unmount();
    renderForm();
    await startButton();
  } else {
    await act(async () => first.client.invalidateQueries({ queryKey: refinementKeys.credentials(USER, WF) }));
    await waitFor(() => expect(builder.queryByRole("option", { name: /Lab/ })).toBeNull());
  }
  const signIn = part("Builder").getByLabelText("Sign-in or key");
  // The model pick replaced the manual one, so the withdrawn key is held until the owner chooses again.
  expect(signIn).toHaveDisplayValue("Unavailable");
  expect(screen.getByText("Choose an available sign-in or key.")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Start eval" })).toBeDisabled();
  fireEvent.change(signIn, { target: { value: "" } });
  fireEvent.click(await startButton());
  await waitFor(() => expect(made.sent).toHaveLength(1));
  const roles = made.sent[0].roles as Record<string, object>;
  const pick = { cli: "codex", model: "deepseek-v4-pro", effort: "" };
  expect(roles.builder).toEqual(pick);
  expect(roles.solver).toEqual({ ...pick, credential_id: saved.credential_id });
});

it("warns when a manual sign-in lacks the selected model without changing the eval or blocking Start", async () => {
  const made = app();
  made.keys = { ...KEYS, clis: [offerModels(), KEYS.clis[1]] };
  renderForm();
  await startButton();
  await chooseJudge();
  const builder = part("Builder");
  fireEvent.click(builder.getByRole("button", { name: /^Model:/ }));
  fireEvent.change(builder.getByRole("searchbox"), { target: { value: "deepseek" } });
  fireEvent.click(await builder.findByRole("option", { name: "deepseek-v4-pro" }));
  fireEvent.change(builder.getByLabelText("Effort"), { target: { value: "low" } });
  fireEvent.change(builder.getByLabelText("Sign-in or key"), { target: { value: login.credential_id } });
  expect(builder.queryByText(/Builder.*doesn.t list deepseek-v4-pro/)).toBeVisible();
  fireEvent.click(await startButton());
  const pick = { cli: "codex", model: "deepseek-v4-pro", effort: "low", credential_id: login.credential_id };
  await waitFor(() => expect(made.sent[0]?.roles).toMatchObject({ builder: pick, solver: pick }));
});

it.each([false, true])("drops the previous model's key on a built-in pick and restores a manual sign-in (%s)", async (manual) => {
  const made = app();
  made.keys = { ...KEYS, clis: [offerModels(), KEYS.clis[1]] };
  renderForm();
  await startButton();
  await chooseJudge();
  const builder = part("Builder");
  const signIn = builder.getByLabelText("Sign-in or key");
  if (manual) fireEvent.change(signIn, { target: { value: login.credential_id } });
  fireEvent.click(builder.getByRole("button", { name: /^Model:/ }));
  fireEvent.change(builder.getByRole("searchbox"), { target: { value: "deepseek" } });
  fireEvent.click(await builder.findByRole("option", { name: "deepseek-v4-pro" }));
  fireEvent.change(builder.getByLabelText("Effort"), { target: { value: "low" } });
  expect(signIn).toHaveValue(key.credential_id);
  fireEvent.click(builder.getByRole("button", { name: /^Model:/ }));
  fireEvent.click(builder.getByRole("option", { name: "made-up-codex" }));
  expect(signIn).toHaveValue(manual ? login.credential_id : "");
  fireEvent.click(await startButton());
  const pick = { cli: "codex", model: "made-up-codex", effort: "low", ...(manual ? { credential_id: login.credential_id } : {}) };
  await waitFor(() => expect(made.sent).toHaveLength(1));
  const roles = made.sent[0].roles as Record<string, unknown>;
  expect(roles.builder).toEqual(pick);
  expect(roles.solver).toEqual(pick);
});

it("sends what the form shows: no sign-in unless one is picked, the solver as the builder", async () => {
  const made = app();
  renderForm();
  await startButton();
  await chooseJudge();
  await userEvent.selectOptions(part("Builder").getByLabelText("Sign-in or key"), "codex-other");
  await userEvent.type(screen.getByLabelText("Scenarios"), "a rollback");
  await userEvent.click(await startButton());
  await waitFor(() => expect(push).toHaveBeenCalledWith("/tasks/evals/eval-1"));
  const codex = { cli: "codex", model: "made-up-codex", effort: "high" };
  expect(made.sent[0]).toEqual({
    id: expect.stringMatching(/^[0-9a-f-]{36}$/),
    commit: "abc1234def",
    folder: "skills/deploy",
    roles: {
      builder: { ...codex, credential_id: "codex-other" },
      solver: { ...codex, credential_id: "codex-other" },
      judge: codex,
      review: { cli: "claude-code", model: "made-up-claude", effort: "high" },
    },
    use_refinement_rubric: true,
    values: { scenarios: "a rollback" },
  });
});

/** The settings a newer service offers, with an approved plan and a run issue. */
function offered() {
  const base = formDoc({ folders: [], team: teamDoc() });
  const form = base.form;
  /** One field as the service lists it. */
  const field = (name: string, type: string, label: string, fallback: unknown, extra: object = {}) => ({
    name, type, label, help: "", choices: null as object[] | null, default: fallback, ...extra,
  });
  return {
    ...base,
    form: {
      ...form,
      rubric: {
        ...form.rubric,
        sections: [
          { heading: "Changes", count: 3 },
          { heading: "Findings by node", count: 2 },
          { heading: "What worked", count: 1 },
        ],
      },
      runs: [{ lane: "web", run: "run-1", seconds: 90, needs_time_limit: false }],
      team: { ...form.team!, run_issue: { code: "multiple_team_lanes", summary: "Choose a refinement with runs from a single lane." } },
      fields: [
        ...form.fields,
        field("author", "long_text", "Author name (optional)", null, { help: "The name written to the generated task's author field." }),
        field("mcps", "long_text", "MCP server names", null, { placeholder: "Comma-separated MCP names (optional)" }),
        field("map_timeout_minutes", "number", "Map workflow", null, { minimum: 0, only_with: { field: "type", value: "mac" } }),
      ],
    },
  };
}

it("offers the author, the MCP names and a map timeout of zero, with the plan's sections and the run issue", async () => {
  const made = app(offered());
  renderForm();
  const map = await screen.findByRole("button", { name: "Map the workflow" });
  expect(screen.getByText("Approved plan: Changes (3), Findings by node (2), What worked (1)")).toBeVisible();
  expect(screen.getByText("Choose a refinement with runs from a single lane.")).toBeVisible();
  await userEvent.click(screen.getByText("Time limits"));
  expect(screen.getByText(/mapping deadline is different/)).toBeVisible();
  const timeout = screen.getByLabelText("Map workflow");
  expect(timeout).toHaveAttribute("min", "0");
  await userEvent.type(screen.getByLabelText("Author name (optional)"), "Ada");
  await userEvent.type(screen.getByLabelText("MCP server names"), "notes, files");
  fireEvent.change(timeout, { target: { value: "0" } });
  await userEvent.click(map);
  await waitFor(() => expect(made.sent).toHaveLength(1));
  expect(made.sent[0]).toMatchObject({
    values: { type: "mac", author: "Ada", mcps: "notes, files", map_timeout_minutes: 0 },
  });
});

it("hides the mapping deadline on a task and keeps a form that omits the new fields", async () => {
  const team = { ...teamDoc(), map_only: false };
  const withDeadline = offered();
  const deadline = withDeadline.form.fields.find((field) => field.name === "map_timeout_minutes");
  const base = formDoc({ team });
  const made = app({ ...base, form: { ...base.form, fields: [...base.form.fields, deadline!] } });
  renderForm();
  await screen.findByRole("button", { name: "Start eval" });
  await userEvent.selectOptions(screen.getByLabelText("Task type"), "single");
  await userEvent.click(screen.getByText("Time limits"));
  expect(screen.queryByLabelText("Map workflow")).toBeNull();
  expect(screen.queryByText(/Approved plan:/)).toBeNull();
  await chooseJudge();
  await userEvent.click(await startButton());
  await waitFor(() => expect(made.sent).toHaveLength(1));
  expect(made.sent[0]).not.toHaveProperty("map_only");
  expect(Object.keys(made.sent[0].values as object)).not.toContain("map_timeout_minutes");
});

it("leaves the rubric off, with why, when the plan has no numbered list", async () => {
  const made = app(formDoc({ rubric: false }));
  renderForm();
  await startButton();
  const box = screen.getByLabelText("Use the approved refinement as the rubric");
  expect(box).toBeDisabled();
  expect(box).not.toBeChecked();
  expect(screen.getByText("Not available: the approved plan has no numbered list of changes.")).toBeVisible();
  await chooseJudge();
  await userEvent.click(await startButton());
  await waitFor(() => expect(made.sent).toHaveLength(1));
  expect(made.sent[0].use_refinement_rubric).toBe(false);
});

it("shows a refusal's sentence, keeps what was typed and sends the same id again", async () => {
  const made = app();
  made.answers = [{ status: 409, body: { detail: "the refinement has another commit now." } }, STARTED];
  renderForm();
  await startButton();
  await chooseJudge();
  await userEvent.type(screen.getByLabelText("Scenarios"), "a rollback");
  await userEvent.click(await startButton());
  expect(await screen.findByRole("alert")).toHaveTextContent("The refinement has another commit now.");
  expect(screen.getByLabelText("Scenarios")).toHaveValue("a rollback");
  await userEvent.click(await startButton());
  await waitFor(() => expect(made.sent).toHaveLength(2));
  expect(made.sent[1].id).toBe(made.sent[0].id);
});

it("says an unanswered start may have happened, and sends the same id after a reload", async () => {
  const made = app();
  made.answers = [{ status: 502, body: {} }, STARTED];
  const first = renderForm();
  await startButton();
  await chooseJudge();
  await userEvent.click(await startButton());
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "We couldn't confirm the start. Press Start again: it won't start a second eval.",
  );
  first.unmount();
  renderForm();
  await userEvent.click(await startButton());
  await waitFor(() => expect(made.sent).toHaveLength(2));
  expect(made.sent[1].id).toBe(made.sent[0].id);
});

it("makes a new id once a start is accepted, and keeps what was typed until Start over", async () => {
  const made = app();
  const first = renderForm();
  await startButton();
  await chooseJudge();
  await userEvent.type(screen.getByLabelText("Scenarios"), "a rollback");
  await userEvent.click(await startButton());
  await waitFor(() => expect(made.sent).toHaveLength(1));
  first.unmount();
  renderForm();
  await userEvent.click(await startButton());
  await waitFor(() => expect(made.sent).toHaveLength(2));
  expect(made.sent[1].id).not.toBe(made.sent[0].id);
  expect(made.sent[1].values).toEqual({ scenarios: "a rollback" });
  cleanup();
  renderForm();
  await startButton();
  await userEvent.click(screen.getByRole("button", { name: "Start over" }));
  expect(screen.getByLabelText("Scenarios")).toHaveValue("");
});

/** Hold the next start's answer until what comes back is called. */
function held(made: ReturnType<typeof app>) {
  let release = () => {};
  made.hold = new Promise<void>((done) => { release = done; });
  return () => release();
}

it("leaves what was typed while a start was being answered", async () => {
  const made = app();
  renderForm();
  await startButton();
  await chooseJudge();
  const release = held(made);
  await userEvent.click(await startButton());
  await userEvent.type(screen.getByLabelText("Scenarios"), "a rollback");
  release();
  await waitFor(() => expect(push).toHaveBeenCalledTimes(1));
  expect(screen.getByLabelText("Scenarios")).toHaveValue("a rollback");
});

it("holds Start over while a start is answered, and renews only the id that press sent", async () => {
  const made = app();
  const first = renderForm();
  await startButton();
  await chooseJudge();
  const release = held(made);
  await userEvent.click(await startButton());
  expect(screen.getByRole("button", { name: "Start over" })).toBeDisabled();
  // A form opened again has no press of its own, and can be started over while the first is answered.
  first.unmount();
  const again = renderForm();
  await startButton();
  await userEvent.click(screen.getByRole("button", { name: "Start over" }));
  await chooseJudge();
  made.hold = undefined;
  made.answers = [{ status: 502, body: {} }, STARTED];
  await userEvent.click(await startButton());
  await screen.findByRole("alert");
  release();
  await waitFor(() => expect(push).toHaveBeenCalledTimes(1));
  again.unmount();
  renderForm();
  await userEvent.click(await startButton());
  await waitFor(() => expect(made.sent).toHaveLength(3));
  expect(made.sent[1].id).not.toBe(made.sent[0].id);
  expect(made.sent[2].id).toBe(made.sent[1].id);
});

it.each([`refinement:${WF}`, `refinement_models:${USER}`])("takes the workflow's agent again on %s", async (notice) => {
  const made = app(formDoc(), [AGENT]);
  renderForm();
  await startButton();
  expect(part("Builder").getByLabelText("Harness")).toHaveValue("claude-code");
  act(() => markReady());
  made.settings = [{ ...AGENT, value: { cli: "codex", model: "made-up-codex", effort: "low" } }];
  act(() => emitChange([notice]));
  await waitFor(() => expect(part("Builder").getByLabelText("Harness")).toHaveValue("codex"));
});

it("keeps what a form opened again was given while the first start was being answered", async () => {
  const made = app();
  const first = renderForm();
  await startButton();
  await chooseJudge();
  const release = held(made);
  await userEvent.click(await startButton());
  first.unmount();
  const again = renderForm();
  await startButton();
  await userEvent.type(screen.getByLabelText("Scenarios"), "a rollback");
  release();
  await waitFor(() => expect(push).toHaveBeenCalledTimes(1));
  again.unmount();
  renderForm();
  await startButton();
  expect(screen.getByLabelText("Scenarios")).toHaveValue("a rollback");
});

it("keeps Start off after the answer until the eval's page has opened", async () => {
  const made = app();
  const first = renderForm();
  await startButton();
  await chooseJudge();
  await userEvent.click(await startButton());
  await waitFor(() => expect(push).toHaveBeenCalledTimes(1));
  // The press has settled and its answer is drawn. The mocked router opens no page, as a slow one does for a while.
  await waitFor(() => expect(first.client.isMutating()).toBe(0));
  await act(() => new Promise<void>((done) => setTimeout(done, 0)));
  const button = screen.getByRole("button", { name: "Starting…" });
  expect(button).toBeDisabled();
  expect(screen.getByRole("button", { name: "Start over" })).toBeDisabled();
  fireEvent.submit(button.closest("form")!);
  await act(() => new Promise<void>((done) => setTimeout(done, 0)));
  expect(made.sent).toHaveLength(1);
  // The browser's Back mounts the form anew, which takes a start again.
  first.unmount();
  renderForm();
  await userEvent.click(await startButton());
  await waitFor(() => expect(made.sent).toHaveLength(2));
});

it("shows and sends a team's map only what a map uses", async () => {
  const doc = formDoc({ team: teamDoc() });
  const number = (name: string, label: string) => ({ name, type: "number", label, help: "", choices: null, default: null });
  doc.form.fields.push(
    number("builder_timeout_minutes", "Builder and review calls"),
    number("solver_timeout_minutes", "Solver limit"),
    number("repair_rounds", "Repair rounds per task"),
    { name: "lint", type: "boolean", label: "Harbor lint", help: "", choices: null, default: true },
    { name: "network", type: "choice", label: "Network", help: "", choices: [{ value: "open", label: "Open" }], default: null },
  );
  const made = app(doc);
  renderForm();
  await startButton();
  // Typed and unticked while the eval was of one task, then left behind by the pick of the team.
  await userEvent.type(screen.getByLabelText("Tasks per source"), "3");
  await userEvent.type(screen.getByLabelText("Repair rounds per task"), "1");
  await userEvent.type(screen.getByLabelText("Solver limit"), "30");
  await userEvent.type(screen.getByLabelText("Builder and review calls"), "20");
  await userEvent.click(screen.getByLabelText("Check"));
  await userEvent.selectOptions(screen.getByLabelText("Network"), "open");
  await userEvent.selectOptions(screen.getByLabelText("Task type"), "mac");
  for (const unused of ["Tasks per source", "Repair rounds per task", "Harbor lint", "Check", "Analyze", "Solver limit"]) {
    expect(screen.queryByLabelText(unused)).toBeNull();
  }
  expect(screen.queryByRole("group", { name: "Gates" })).toBeNull();
  // A map reads the rubric, and a later build from it has to match the map's rubric and network.
  expect(screen.getByLabelText("Use the approved refinement as the rubric")).toBeChecked();
  expect(screen.getByLabelText("Network")).toHaveValue("open");
  await userEvent.type(screen.getByLabelText("Team time limit"), "240");
  await userEvent.click(screen.getByRole("button", { name: "Map the workflow" }));
  await waitFor(() => expect(made.sent).toHaveLength(1));
  expect(made.sent[0].values).toEqual({ type: "mac", team_timeout_minutes: 240, builder_timeout_minutes: 20, network: "open" });
  expect(made.sent[0].use_refinement_rubric).toBe(true);
});

/** The form of a team as a service that also builds offers it: the build's builder is held to Codex. */
function buildDoc() {
  const doc = formDoc({ team: teamDoc() });
  /** One role an action takes, as the service lists it. */
  const takes = (name: string, choices: string[] | null = null, required = true) => ({ name, type: "agent", choices, required });
  /** One action the service offers. */
  const action = (id: string, label: string, input: object[]) => ({ id, label, enabled: true, why_not: null, input });
  /** One number field with nothing typed. */
  const number = (name: string, label: string) => ({ name, type: "number", label, help: "", choices: null, default: null });
  doc.form.runs = [];
  doc.form.fields.push(number("plan_timeout_minutes", "Plan limit"), number("solver_timeout_minutes", "Solver limit"));
  (doc.form.actions as object[]).push(
    action("map_workflow", "Map workflow", [takes("builder")]),
    action("build_eval", "Build eval", [takes("builder", ["codex"]), takes("solver"), takes("judge"), takes("review", null, false)]),
  );
  return doc;
}

/** Open a team's form and pick the team, with the choice between a map and a build shown. */
async function openTeam(doc = buildDoc()) {
  const made = app(doc);
  renderForm();
  fireEvent.change(await screen.findByLabelText("Task type"), { target: { value: "mac" } });
  return made;
}

/** The names of the roles the form shows. */
const rolesShown = () => screen.getAllByRole("group", { name: /^(Builder|Solver|Judge|Review)$/ }).map((each) => each.getAttribute("aria-label"));

it("maps a team unless Build eval is picked, and sends a build with every role and its gates", async () => {
  const made = await openTeam();
  expect(screen.getByRole("radio", { name: "Map the workflow" })).toBeChecked();
  expect(rolesShown()).toEqual(["Builder"]);
  expect(screen.queryByLabelText("Plan limit")).toBeNull();

  fireEvent.click(screen.getByRole("radio", { name: "Build eval" }));
  expect(screen.getByRole("radio", { name: "Build eval" })).toHaveAccessibleDescription(/no live team trial/);
  // The engine drops a team's solver limit, so the form asks for none.
  expect(screen.queryByLabelText("Solver limit")).toBeNull();
  expect(screen.getByText(/^This map and build runs on a new machine/)).toBeVisible();
  expect(within(part("Builder").getByLabelText("Harness")).getAllByRole("option").map((each) => each.textContent)).toEqual(["Codex"]);
  fireEvent.change(part("Judge").getByLabelText("Harness"), { target: { value: "claude-code" } });
  fireEvent.click(screen.getByLabelText("Solver: same as builder"));
  expect(rolesShown()).toEqual(["Builder", "Solver", "Judge", "Review"]);
  fireEvent.change(screen.getByLabelText("Plan limit"), { target: { value: "15" } });
  fireEvent.click(screen.getByLabelText("Check"));
  fireEvent.click(screen.getByRole("button", { name: "Build eval" }));

  await waitFor(() => expect(made.sent).toHaveLength(1));
  const [sent] = made.sent as { map_only: boolean; roles: Record<string, { cli: string }>; values: object }[];
  expect(sent).toMatchObject({ map_only: false, folder: "plugins/shop" });
  expect(sent.values).toEqual({ type: "mac", plan_timeout_minutes: 15, check: false });
  expect(Object.entries(sent.roles).map(([name, agent]) => [name, agent.cli])).toEqual([
    ["builder", "codex"], ["solver", "codex"], ["judge", "claude-code"], ["review", "claude-code"],
  ]);
});

it("leaves the review out of a build whose check and analyze are off", async () => {
  await openTeam();
  fireEvent.click(screen.getByRole("radio", { name: "Build eval" }));
  fireEvent.click(screen.getByLabelText("Check"));
  fireEvent.click(screen.getByLabelText("Analyze"));
  expect(rolesShown()).toEqual(["Builder", "Judge"]);
});

it.each([["only start", ["start"]], ["no map", ["start", "build_eval"]]])("only maps when the service offers %s, whatever was picked before", async (_, ids) => {
  const doc = buildDoc();
  doc.form.actions = doc.form.actions.filter((action) => ids.includes(action.id));
  window.sessionStorage.setItem(`ge.eval-form.v1:${USER}:${WF}:${ROUND}`, JSON.stringify({ id: "fad00000-0000-4000-8000-000000000001", builds: true }));
  const made = await openTeam(doc);
  expect(screen.queryByRole("radio", { name: "Build eval" })).toBeNull();
  expect(rolesShown()).toEqual(["Builder"]);
  fireEvent.click(screen.getByRole("button", { name: "Map the workflow" }));
  await waitFor(() => expect(made.sent).toHaveLength(1));
  expect(made.sent[0].map_only).toBe(true);
});

it("offers no build from a form that leaves out which roles it takes", async () => {
  const doc = buildDoc();
  delete (doc.form.actions.at(-1) as { input?: object[] }).input;
  app(doc);
  renderForm();
  expect(await screen.findByText("Could not load this form.")).toBeVisible();
});

it("sends a build under its own id, which a map without an answer does not take", async () => {
  const made = await openTeam();
  made.answers = [{ status: 503, body: {} }];
  /** Press the named start button and wait for the expected number of submissions. */
  const press = async (name: string, count: number) => {
    fireEvent.click(screen.getByRole("button", { name }));
    await waitFor(() => expect(made.sent).toHaveLength(count));
  };
  await press("Map the workflow", 1);
  expect(await screen.findByRole("alert")).toHaveTextContent("Press Map the workflow again");
  fireEvent.click(screen.getByRole("radio", { name: "Build eval" }));
  expect(screen.queryByRole("alert")).toBeNull();
  fireEvent.change(part("Judge").getByLabelText("Harness"), { target: { value: "claude-code" } });
  await press("Build eval", 2);
  expect(await screen.findByRole("alert")).toHaveTextContent("Press Build eval again");
  // The tab opened again presses the same build.
  cleanup();
  renderForm();
  await press((await screen.findByRole("button", { name: "Build eval" })).textContent!, 3);
  fireEvent.click(await screen.findByRole("radio", { name: "Map the workflow" }));
  await press("Map the workflow", 4);
  const [map, build, buildAgain, mapAgain] = made.sent.map((each) => each.id);
  expect(build).not.toBe(map);
  expect([buildAgain, mapAgain]).toEqual([build, map]);
});

it("renews only the build's id once a build is accepted", async () => {
  const slot = `ge.eval-form.v1:${USER}:${WF}:${ROUND}`;
  const made = await openTeam();
  fireEvent.click(screen.getByRole("radio", { name: "Build eval" }));
  fireEvent.change(part("Judge").getByLabelText("Harness"), { target: { value: "claude-code" } });
  const before = JSON.parse(window.sessionStorage.getItem(slot)!) as { id: string; buildId: string };
  fireEvent.click(screen.getByRole("button", { name: "Build eval" }));
  await waitFor(() => expect(push).toHaveBeenCalled());
  const after = JSON.parse(window.sessionStorage.getItem(slot)!) as { id: string; buildId: string };
  expect(made.sent[0].id).toBe(before.buildId);
  expect(after.id).toBe(before.id);
  expect(after.buildId).not.toBe(before.buildId);
});

it("gives a map its Claude builder back after a build held to Codex, until Start over", async () => {
  await openTeam();
  /** The builder's CLI as the form shows it. */
  const harness = () => part("Builder").getByLabelText("Harness");
  fireEvent.change(harness(), { target: { value: "claude-code" } });
  fireEvent.click(screen.getByRole("radio", { name: "Build eval" }));
  expect(harness()).toHaveValue("codex");
  // The build's own pick is kept apart from the map's.
  fireEvent.change(part("Builder").getByLabelText("Effort"), { target: { value: "low" } });
  fireEvent.click(screen.getByRole("radio", { name: "Map the workflow" }));
  expect(harness()).toHaveValue("claude-code");
  fireEvent.click(screen.getByRole("radio", { name: "Build eval" }));
  expect(part("Builder").getByLabelText("Effort")).toHaveValue("low");

  fireEvent.click(screen.getByRole("button", { name: "Start over" }));
  fireEvent.change(screen.getByLabelText("Task type"), { target: { value: "mac" } });
  expect(screen.getByRole("radio", { name: "Map the workflow" })).toBeChecked();
  expect(harness()).toHaveValue("codex");
});

it("asks before a link takes a person away from typed text", async () => {
  app();
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  renderForm();
  await startButton();
  const away = screen.getByRole("link", { name: "shop" });
  // jsdom does not navigate; a click that is not stopped is the link followed.
  away.addEventListener("click", (event) => event.preventDefault());
  fireEvent.click(away);
  expect(confirm).not.toHaveBeenCalled();
  await userEvent.type(screen.getByLabelText("Scenarios"), "a rollback");
  fireEvent.click(away);
  expect(confirm).toHaveBeenCalledWith("What you typed stays in this tab until you close it. Leave the form?");
});

it("renders WorkflowCrumbs with a link back to the round plan", async () => {
  app();
  renderForm();
  await startButton();
  const crumbs = within(screen.getByRole("navigation", { name: "Where you are" }));
  expect(crumbs.getByRole("link", { name: "Workflows" })).toHaveAttribute("href", "/tasks?section=workflows");
  expect(crumbs.getByRole("link", { name: "shop" })).toHaveAttribute("href", `/tasks/workflows/${WF}`);
  expect(crumbs.getByRole("link", { name: "web · run-1" })).toHaveAttribute("href", `/tasks/workflows/${WF}/rounds/${ROUND}`);
});

it("shows someone the workflow is shared with no form", async () => {
  app();
  renderForm("someone-else");
  expect(await screen.findByRole("alert")).toHaveTextContent("This refinement was not found.");
  expect(screen.queryByRole("button", { name: "Start eval" })).toBeNull();
});

it("starts a role that has no model of its own on the workflow's for that CLI, and leaves the judge unpicked", async () => {
  const form = formDoc();
  form.form.roles = form.form.roles.map((each) => ({ ...each, clis: each.clis.map((cli) => ({ ...cli, model: null, effort: null })) }));
  const made = app(form, [AGENT]);
  renderForm();
  await startButton();
  expect(screen.getByText("Choose a CLI and a model for the judge.")).toBeVisible();
  await chooseJudge();
  expect(screen.getByText("Choose a CLI and a model for the judge.")).toBeVisible();
  await userEvent.selectOptions(part("Judge").getByLabelText("Harness"), "claude-code");
  expect(await startButton()).toBeDisabled();
  await userEvent.click(part("Judge").getByRole("button", { name: /Choose a model/ }));
  await userEvent.click(part("Judge").getByRole("option", { name: "made-up-opus" }));
  await userEvent.click(await startButton());
  await waitFor(() => expect(made.sent).toHaveLength(1));
  const opus = { cli: "claude-code", model: "made-up-opus", effort: "" };
  expect(made.sent[0].roles).toEqual({ builder: opus, solver: opus, judge: opus, review: opus });
});

it("names only the builder as short of a sign-in when the solver is the builder", async () => {
  const made = app();
  made.keys = { ...KEYS, clis: KEYS.clis.map((each) => ({ ...each, default_id: null, default_problem: "credential_ambiguous" })) };
  renderForm();
  await startButton();
  const missing = screen.getByText(/^Choose .+\.$/);
  expect(missing).toHaveTextContent("a key or sign-in for the builder");
  expect(missing).not.toHaveTextContent("solver");
});

it("holds a pick withdrawn during a refused press, and keeps it out of the next start", async () => {
  const made = app();
  made.answers = [{ status: 409, body: { detail: "This key can't be used." } }, STARTED];
  const { client } = renderForm();
  await startButton();
  await chooseJudge();
  await userEvent.selectOptions(part("Builder").getByLabelText("Sign-in or key"), "codex-other");
  await userEvent.click(await startButton());
  await screen.findByText("This key can't be used.");
  made.keys = { ...KEYS, clis: KEYS.clis.map((each) => ({ ...each, credentials: each.credentials.slice(0, 1) })) };
  await act(() => client.invalidateQueries({ queryKey: refinementKeys.credentials(USER, WF) }));
  expect(await screen.findByRole("option", { name: "Unavailable" })).toBeInTheDocument();
  expect(screen.getByText("Choose an available sign-in or key.")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Start eval" })).toBeDisabled();
  await userEvent.selectOptions(part("Builder").getByLabelText("Sign-in or key"), "");
  expect(screen.queryByRole("option", { name: "Unavailable" })).not.toBeInTheDocument();
  await userEvent.click(await startButton());
  await waitFor(() => expect(made.sent).toHaveLength(2));
  const roles = made.sent[1].roles as Record<string, object>;
  expect([roles.builder, roles.solver].filter((role) => "credential_id" in role)).toEqual([]);
});

it.each([
  ["pick", () => userEvent.selectOptions(part("Builder").getByLabelText("Sign-in or key"), "codex-other")],
  ["limit", () => userEvent.type(screen.getByLabelText("Tasks per source"), "2")],
] as const)("takes a refusal away once a %s is edited, since it was about the earlier request", async (_, change) => {
  const made = app();
  made.answers = [{ status: 409, body: { detail: "This key can't be used." } }];
  renderForm();
  await startButton();
  await chooseJudge();
  await userEvent.click(await startButton());
  await screen.findByText("This key can't be used.");
  await change();
  expect(screen.queryByText("This key can't be used.")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Start eval" })).toBeEnabled();
});

it("holds a pick whose CLI the credentials read no longer lists", async () => {
  const made = app();
  const first = renderForm();
  await startButton();
  await userEvent.selectOptions(part("Builder").getByLabelText("Sign-in or key"), "codex-other");
  first.unmount();
  made.keys = { ...KEYS, clis: KEYS.clis.filter((each) => each.cli !== "codex") };
  renderForm();
  await startButton();
  expect(part("Builder").queryByLabelText("Sign-in or key")).toBeNull();
  expect(screen.queryByText("Choose an available sign-in or key.")).not.toBeInTheDocument();
  expect(screen.getByText(/No sign-in or key is offered for this CLI/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Start eval" })).toBeDisabled();
});

it("sends no picked sign-in that has since gone", async () => {
  const made = app();
  const first = renderForm();
  await startButton();
  await userEvent.selectOptions(part("Builder").getByLabelText("Sign-in or key"), "codex-other");
  first.unmount();
  made.keys = { ...KEYS, clis: KEYS.clis.map((each) => ({ ...each, credentials: each.credentials.slice(0, 1) })) };
  renderForm();
  await startButton();
  await chooseJudge();
  // The kept pick is no longer offered, so it is shown and the start waits for another choice.
  const signIn = part("Builder").getByLabelText("Sign-in or key");
  expect(signIn).toHaveDisplayValue("Unavailable");
  expect(screen.getByRole("button", { name: "Start eval" })).toBeDisabled();
  await userEvent.selectOptions(signIn, "");
  await userEvent.click(await startButton());
  await waitFor(() => expect(made.sent).toHaveLength(1));
  const roles = made.sent[0].roles as Record<string, object>;
  expect([roles.builder, roles.solver].filter((role) => "credential_id" in role)).toEqual([]);
});

it("shows no form until the sign-ins are read, so the solver is never sent without the builder's saved one", async () => {
  const made = app();
  const saved = { credential_id: "codex-other", label: "Other", kind: "api_key" };
  made.keys = { ...KEYS, choices: [{ lane: "", role: "builder", cli: "codex", credential: saved, problem: null }] };
  let release = () => {};
  made.unanswered = new Promise<void>((done) => { release = done; });
  renderForm();
  // Every other read answers at once; the sign-ins are held.
  await expect(screen.findByRole("button", { name: "Start eval" }, { timeout: 500 })).rejects.toThrow();
  release();
  await startButton();
  await chooseJudge();
  await userEvent.click(await startButton());
  await waitFor(() => expect(made.sent).toHaveLength(1));
  expect(made.sent[0].roles).toMatchObject({ solver: { credential_id: "codex-other" } });
});

it("keeps the eval form hidden after a settings refusal and manual patch until its lane read succeeds", async () => {
  const made = app(formDoc(), [AGENT]);
  const { client, rerender } = renderForm();
  await startButton();
  const queryKey = [...refinementKeys.settings(USER, WF), "web"];
  const cached = client.getQueryData(queryKey);
  expect(cached).toBeDefined();
  made.down = "settings";
  made.downStatus = 403;
  await act(async () => { await client.refetchQueries({ queryKey, exact: true }); });
  expect(client.getQueryState(queryKey)?.error).toMatchObject({ status: 403 });
  act(() => { client.setQueryData(queryKey, cached); });
  rerender(<EvalFormView workflowId={WF} draftWorkflowId={WF} roundId={ROUND} />);
  expect(screen.queryByRole("button", { name: "Start eval" })).toBeNull();
  expect(screen.queryByRole("group", { name: "Builder" })).toBeNull();
  made.downStatus = 503;
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(client.getQueryState(queryKey)?.error).toMatchObject({ status: 503 }));
  expect(screen.queryByRole("button", { name: "Start eval" })).toBeNull();
  made.down = "";
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await startButton()).toBeVisible();
  expect(made.sent).toEqual([]);
});

it.each([`rounds/${ROUND}`, "settings", "credentials"])("shows no form while the %s read fails, as it would start from other defaults", async (down) => {
  const made = app();
  made.down = down;
  renderForm();
  expect(await screen.findByRole("alert")).toHaveTextContent("Refinement is unavailable.");
  expect(screen.queryByRole("button", { name: "Start eval" })).toBeNull();
  made.down = "";
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await startButton()).toBeVisible();
});

it("starts each role on its pick under Settings, Plugins, and the builder on the workflow's agent first", async () => {
  /** A pick for one role of an eval. */
  const pick = (name: string, cli: string) => ({
    plugin: "eval-creator", role: name, agent: { cli, model: `picked-${name}`, effort: "low" },
    credential: { credential_id: `${cli}-other`, label: "Other", kind: "api_key" }, problem: null,
  });
  const made = app(formDoc(), [AGENT]);
  made.keys = { ...KEYS, picks: [pick("builder", "codex"), pick("judge", "codex"), pick("review", "claude-code")] };
  renderForm();
  await startButton();
  expect(part("Judge").getByLabelText("Sign-in or key")).toHaveDisplayValue("From Settings, Plugins: Other");
  await userEvent.click(await startButton());
  await waitFor(() => expect(made.sent).toHaveLength(1));
  expect(made.sent[0].roles).toMatchObject({
    builder: { cli: "claude-code", model: "made-up-opus" },
    judge: { cli: "codex", model: "picked-judge", effort: "low" },
    review: { cli: "claude-code", model: "picked-review", effort: "low" },
  });

  cleanup();
  window.sessionStorage.clear();
  made.settings = [{ ...AGENT, inherited_from: "default" }];
  renderForm();
  await userEvent.click(await startButton());
  await waitFor(() => expect(made.sent).toHaveLength(2));
  expect(made.sent[1].roles).toMatchObject({ builder: { cli: "codex", model: "picked-builder", effort: "low" } });
});

it("tells an owner whom Settings, Plugins leaves out why there is no form", async () => {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "", version: "", targets: [], refusal: "off" });
  app();
  renderForm();
  expect(await screen.findByText("This is not switched on for your account. An admin can switch it on under Settings, Plugins.")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Start eval" })).toBeNull();
});

it("starts the builder from separate cli, model and effort records, and falls back when default or absent", async () => {
  /** Build split cli, model and effort records for one level, with an optional model replacement. */
  const split = (
    lane: string | null,
    cli: string,
    model: string,
    effort: string,
    inherited: readonly [string, string, string],
    instead?: string,
  ) => [
    {
      lane,
      name: "cli",
      type: "choice",
      label: "Agent CLI",
      help: "",
      placeholder: null,
      choices: [
        { value: "claude", label: "Claude Code", models: [{ value: "made-up-opus", efforts: ["high"] }] },
        { value: "codex", label: "Codex", models: [{ value: "made-up-codex", efforts: ["low", "high"], added: true }] },
      ],
      value: cli,
      set: true,
      inherited_from: inherited[0],
      withheld: null,
    },
    {
      lane,
      name: "model",
      type: "model",
      label: "Model",
      help: "",
      placeholder: null,
      choices: null,
      value: model,
      ...(instead !== undefined ? { instead } : {}),
      set: true,
      inherited_from: inherited[1],
      withheld: null,
    },
    {
      lane,
      name: "effort",
      type: "effort",
      label: "Effort",
      help: "",
      placeholder: null,
      choices: null,
      value: effort,
      set: Boolean(effort),
      inherited_from: inherited[2],
      withheld: null,
    },
  ];
  const pick = {
    plugin: "eval-creator",
    role: "builder",
    agent: { cli: "claude-code", model: "picked-builder", effort: "low" },
    credential: null,
    problem: null,
  };
  const made = app(formDoc(), [
    ...split(null, "claude", "made-up-opus", "high", ["workflow", "workflow", "workflow"]),
    ...split("web", "codex", "made-up-codex", "low", ["lane", "lane", "lane"]),
  ]);
  made.keys = { ...KEYS, picks: [pick] };
  renderForm();
  await startButton();
  expect(part("Builder").getByLabelText("Harness")).toHaveValue("codex");
  expect(part("Builder").getByRole("button", { name: "Model: made-up-codex" })).toBeVisible();
  expect(part("Builder").getByLabelText("Effort")).toHaveValue("low");

  // When a lane overrides only CLI and the service sends model.instead, Builder uses that replacement model.
  cleanup();
  window.sessionStorage.clear();
  made.settings = [
    ...split(null, "claude", "made-up-opus", "high", ["workflow", "workflow", "workflow"]),
    ...split("web", "codex", "made-up-opus", "", ["lane", "workflow", "default"], "made-up-codex"),
  ];
  renderForm();
  await startButton();
  expect(part("Builder").getByLabelText("Harness")).toHaveValue("codex");
  expect(part("Builder").getByRole("button", { name: "Model: made-up-codex" })).toBeVisible();

  // When all three split records inherit default, Builder uses the Eval creator Plugins pick.
  cleanup();
  window.sessionStorage.clear();
  made.settings = [
    ...split(null, "codex", "made-up-codex", "low", ["default", "default", "default"]),
    ...split("web", "codex", "made-up-codex", "low", ["default", "default", "default"]),
  ];
  renderForm();
  await startButton();
  expect(part("Builder").getByLabelText("Harness")).toHaveValue("claude-code");
  expect(part("Builder").getByRole("button", { name: "Model: picked-builder" })).toBeVisible();

  // When agent settings are absent altogether, Builder falls back cleanly without crashing.
  cleanup();
  window.sessionStorage.clear();
  made.settings = [];
  renderForm();
  await startButton();
  expect(part("Builder").getByLabelText("Harness")).toHaveValue("claude-code");
  expect(part("Builder").getByRole("button", { name: "Model: picked-builder" })).toBeVisible();
});

it("groups sections, shows prefill counts beside Source, and uses STA-1762 placeholders and time_limits_help", async () => {
  const doc = formDoc();
  const stageHint = "In minutes. Empty: the limit of builder and review calls. 0: no limit.";
  doc.form.fields = [
    { name: "must_do", type: "long_text", label: "Evaluation objective (optional)", help: "", placeholder: "Which outcome or decision should the evaluation measure?", choices: null, default: null },
    { name: "scenarios", type: "long_text", label: "Scenarios", help: "", placeholder: "Concrete situations, failure modes, edge cases", choices: null, default: null },
    { name: "success_criteria", type: "long_text", label: "What success looks like", help: "Observable artifacts note", placeholder: "Observable artifacts, invariants, quality bar", choices: null, default: null },
    { name: "builder_timeout_minutes", type: "number", label: "Builder and review calls", help: "In minutes, for each call. Empty: no limit.", choices: null, default: null },
    { name: "plan_timeout_minutes", type: "number", label: "Plan", help: "", choices: null, default: null },
    { name: "create_timeout_minutes", type: "number", label: "Create task", help: "", choices: null, default: null },
    ...doc.form.fields.filter((f) => f.name !== "scenarios"),
  ];
  Object.assign(doc.form, { time_limits_help: stageHint });
  app(doc);
  renderForm();
  await startButton();

  expect(screen.getByText("6 findings · 4 worked notes")).toBeVisible();
  expect(screen.getByRole("region", { name: "Evaluation brief" })).toBeVisible();
  expect(screen.getByRole("region", { name: "Agents" })).toBeVisible();
  expect(screen.getByRole("region", { name: "Shape & gates" })).toBeVisible();

  expect(screen.getByLabelText("Evaluation objective (optional)")).toHaveAttribute(
    "placeholder",
    "Which outcome or decision should the evaluation measure?",
  );
  const scenarios = screen.getByLabelText("Scenarios");
  expect(scenarios).toHaveAttribute("placeholder", "Concrete situations, failure modes, edge cases");
  expect(screen.queryByText("Concrete situations, failure modes, edge cases")).toBeNull();
  const success = screen.getByLabelText("What success looks like");
  expect(success).toHaveAttribute("placeholder", "Observable artifacts, invariants, quality bar");
  expect(screen.getByText("Observable artifacts note")).toBeVisible();

  const limitsDetails = screen.getByText("Time limits").closest("details")!;
  await userEvent.click(screen.getByText("Time limits"));
  expect(within(limitsDetails).getAllByText(stageHint)).toHaveLength(1);
});

it("keeps persistent help text visible on older responses without placeholder and hoists repeated stage time-limit help", async () => {
  const doc = formDoc();
  const stageHint = "In minutes. Empty: the limit of builder and review calls. 0: no limit.";
  doc.form.fields = [
    { name: "scenarios", type: "long_text", label: "Scenarios", help: "Concrete situations", choices: null, default: null },
    { name: "success_criteria", type: "long_text", label: "What success looks like", help: "Observable artifacts", choices: null, default: null },
    { name: "plan_timeout_minutes", type: "number", label: "Plan", help: stageHint, choices: null, default: null },
    { name: "create_timeout_minutes", type: "number", label: "Create task", help: stageHint, choices: null, default: null },
    { name: "repair_timeout_minutes", type: "number", label: "Repair task", help: stageHint, choices: null, default: null },
    { name: "review_timeout_minutes", type: "number", label: "Review, check or analyze", help: stageHint, choices: null, default: null },
    ...doc.form.fields.filter((f) => f.name !== "scenarios"),
  ];
  delete (doc.form as { counts?: unknown }).counts;
  app(doc);
  renderForm();
  await startButton();

  expect(screen.queryByText(/findings/)).toBeNull();
  const scenarios = screen.getByLabelText("Scenarios");
  expect(scenarios).not.toHaveAttribute("placeholder");
  expect(screen.getByText("Concrete situations")).toBeVisible();
  await userEvent.type(scenarios, "a rollback");
  expect(screen.getByText("Concrete situations")).toBeVisible();
  expect(screen.getByLabelText("What success looks like")).not.toHaveAttribute("placeholder");
  expect(screen.getByText("Observable artifacts")).toBeVisible();

  const limitsDetails = screen.getByText("Time limits").closest("details")!;
  await userEvent.click(screen.getByText("Time limits"));
  expect(within(limitsDetails).getAllByText(stageHint)).toHaveLength(1);
});

it("scopes the horizontal Agents role grid to 52rem and the Model/Effort split to its own 22rem container", async () => {
  app();
  renderForm();
  await startButton();
  const agents = screen.getByRole("region", { name: "Agents" });
  expect(agents).toHaveClass("@container");
  const header = agents.querySelector('[aria-hidden="true"]')!;
  expect(header.className).toMatch(/@\[52rem\]:grid\b/);
  expect(header.className).not.toMatch(/@\[50rem\]:/);
  const headerModelEffort = within(header as HTMLElement).getByText("Effort").parentElement!;
  expect(headerModelEffort.className).toMatch(/@\[22rem\]:/);
  expect(headerModelEffort.className).not.toMatch(/@\[24rem\]:/);
  expect(headerModelEffort.parentElement).toHaveClass("@container");

  const builder = part("Builder");
  const group = screen.getByRole("group", { name: "Builder" });
  expect(group.className).not.toMatch(/\blg:|@\[50rem\]:/);
  expect(group.className).toMatch(/@\[52rem\]:/);
  const harnessLabel = builder.getByLabelText("Harness").closest("div")?.querySelector("label");
  expect(harnessLabel?.className).toMatch(/@\[52rem\]:sr-only/);
  expect(harnessLabel?.className).not.toMatch(/\blg:|@\[50rem\]:/);
  const signInLabel = builder.getByLabelText("Sign-in or key").closest("div")?.querySelector("label");
  expect(signInLabel?.className).toMatch(/@\[52rem\]:sr-only/);
  expect(signInLabel?.className).not.toMatch(/\blg:|@\[50rem\]:/);
  const judgeHelp = screen.getByRole("group", { name: "Judge" }).querySelector("p");
  expect(judgeHelp?.className).toMatch(/@\[52rem\]:col-span-3/);
  expect(judgeHelp?.className).not.toMatch(/\blg:|@\[50rem\]:/);
  const modelEffortGrid = builder.getByLabelText("Effort").closest("div")!.parentElement!;
  expect(modelEffortGrid.className).toMatch(/@\[22rem\]:/);
  expect(modelEffortGrid.className).not.toMatch(/\bsm:|@\[24rem\]:/);
  expect(modelEffortGrid.parentElement).toHaveClass("@container");
});

/** Open the variation through the real round page, including query parsing. */
function variationPage(variation: string | string[]) {
  return RoundEvalPage({ params: Promise.resolve({ workflowId: WF, roundId: ROUND }), searchParams: Promise.resolve({ variation }) });
}

it("starts a task variation with edited settings, new role choices and the current commit", async () => {
  const doc = formDoc({ folders: ["skills/deploy", "skills/second"] });
  doc.form.fields.push(
    { ...doc.form.fields[0], name: "mcps", label: "MCP names" },
    { ...doc.form.fields[2], name: "repair_rounds", label: "Repairs", minimum: 0 },
  );
  const made = app(doc, [AGENT]);
  made.seed = { mcps: ["calendar", "notes"], repair_rounds: 0 };
  renderForm(USER, await variationPage(LIBRARY));
  expect(await screen.findByLabelText("Scenarios")).toHaveValue("Parent scenario");
  expect(screen.getByLabelText("second")).toBeChecked();
  expect(screen.getByLabelText("MCP names")).toHaveValue("calendar, notes");
  expect(screen.getByLabelText("Repairs")).toHaveValue(0);
  expect(screen.getByText("Source eval")).toHaveAttribute("href", `/tasks/evals/${PARENT}`);
  expect(screen.getByText("Source task")).toHaveAttribute("href", `/tasks/eval-library/${LIBRARY}`);
  const [builder, solver, judge] = screen.getAllByLabelText("Harness");
  const submit = screen.getByText("Start eval");
  expect(builder).toHaveValue("");
  expect(submit).toBeDisabled();
  fireEvent.change(screen.getByLabelText("Scenarios"), { target: { value: "Changed" } });
  fireEvent.change(builder, { target: { value: "codex" } });
  expect(solver).toHaveValue("");
  fireEvent.click(screen.getByLabelText("Solver: same as builder"));
  fireEvent.change(judge, { target: { value: "codex" } });
  expect(submit).toBeEnabled();
  expect(screen.getByLabelText("Repairs")).toBeValid();
  fireEvent.click(submit);
  await waitFor(() => expect(made.sent).toHaveLength(1));
  const role = { cli: "codex", model: "made-up-codex", effort: "high" };
  expect(made.sent[0]).toEqual({
    id: expect.any(String), variation_of: LIBRARY, commit: "abc1234def", folder: "skills/second",
    use_refinement_rubric: false, roles: { builder: role, solver: role, judge: role },
    values: { scenarios: "Changed", mcps: "calendar, notes", repair_rounds: 0, check: false, analyze: false, max_tasks: 3 },
  });
});

it("isolates variation drafts and restores the seed and a fresh ID on Start over", async () => {
  app();
  const slot = `ge.eval-form.v1:${USER}:${WF}:${ROUND}`;
  const plain = JSON.stringify({ id: "original", values: { scenarios: "Plain" } });
  window.sessionStorage.setItem(slot, plain);
  const page = renderForm(USER, await variationPage(PARENT));
  expect(await screen.findByLabelText("Scenarios")).toHaveValue("Parent scenario");
  fireEvent.change(screen.getByLabelText("Scenarios"), { target: { value: "Edited" } });
  /** The request ID that would be reused on reload. */
  const id = (source: string) => JSON.parse(window.sessionStorage.getItem(`${slot}:variation:${source}`)!).id;
  const first = id(PARENT);
  expect(first).not.toBe("original");
  page.rerender(await variationPage(LIBRARY));
  expect(await screen.findByLabelText("Scenarios")).toHaveValue("Parent scenario");
  expect(id(LIBRARY)).not.toBe(first);
  page.rerender(await variationPage(PARENT));
  expect(await screen.findByLabelText("Scenarios")).toHaveValue("Edited");
  expect(id(PARENT)).toBe(first);

  const builder = part("Builder");
  fireEvent.change(builder.getByLabelText("Harness"), { target: { value: "codex" } });
  fireEvent.change(builder.getByLabelText("Sign-in or key"), { target: { value: "codex-other" } });
  expect(builder.getByLabelText("Sign-in or key")).toHaveValue("codex-other");
  fireEvent.click(screen.getByLabelText("Solver: same as builder"));
  fireEvent.change(part("Judge").getByLabelText("Harness"), { target: { value: "codex" } });
  expect(screen.getByText("Start eval")).toBeEnabled();

  fireEvent.click(screen.getByRole("button", { name: "Start over" }));
  expect(screen.getByLabelText("Scenarios")).toHaveValue("Parent scenario");
  expect(id(PARENT)).not.toBe(first);
  expect(screen.getByText("Start eval")).toBeDisabled();
  const roles = screen.getAllByLabelText("Harness");
  expect(roles).toHaveLength(3);
  for (const role of roles) expect(role).toHaveValue("");

  // Choosing the same builder again reveals the credential and solver controls.
  fireEvent.change(part("Builder").getByLabelText("Harness"), { target: { value: "codex" } });
  expect(part("Builder").getByLabelText("Sign-in or key")).toHaveValue("");
  expect(screen.getByLabelText("Solver: same as builder")).not.toBeChecked();
  expect(window.sessionStorage.getItem(slot)).toBe(plain);
});

it.each<[string, string | string[], Record<string, unknown>, number?]>([
  ["empty", "", {}], ["repeated", [PARENT, LIBRARY], {}], ["malformed", "eval-bad", {}],
  ["wrong source", PARENT, { variation_of: LIBRARY }], ["wrong round", LIBRARY, { round: "other" }],
  ["wrong workflow", PARENT, { workflow: null }], ["not found", LIBRARY, {}, 404], ["older service", PARENT, {}, 503],
])("refuses variation (%s) without opening the plain form", async (_, source, seed, status) => {
  const made = app();
  made.seed = seed;
  if (status) {
    made.down = "/variation";
    made.downStatus = status;
  }
  renderForm(USER, await variationPage(source));
  const refusal = await screen.findByRole("alert");
  expect(refusal).toBeVisible();
  expect(refusal).toHaveTextContent("This variation is unavailable.");
  expect(screen.queryByLabelText("Scenarios")).toBeNull();
  expect(window.sessionStorage.length).toBe(0);
});

it("lets the owner clear a variation folder outside the shortened list", async () => {
  const doc = formDoc();
  doc.form.cut = true;
  app(doc);
  renderForm(USER, await variationPage(PARENT));
  const extra = await screen.findByLabelText("Another folder in the repository");
  expect(extra).toHaveValue("skills/second");
  fireEvent.change(extra, { target: { value: "" } });
  expect(extra).toHaveValue("");
  fireEvent.click(screen.getByRole("button", { name: "Start over" }));
  expect(extra).toHaveValue("skills/second");
});

it("maps a team variation from its eval with the current team and a fresh builder", async () => {
  const made = app(formDoc({ team: teamDoc() }));
  made.seed = { type: "mac", folder: "plugins/shop", team_timeout_minutes: 240 };
  renderForm(USER, await variationPage(PARENT));
  const map = await screen.findByText("Map the workflow");
  expect(map).toBeDisabled();
  expect(screen.getByLabelText("Team time limit")).toHaveValue(240);
  fireEvent.change(part("Builder").getByLabelText("Harness"), { target: { value: "codex" } });
  fireEvent.click(map);
  await waitFor(() => expect(made.sent).toHaveLength(1));
  expect(made.sent[0]).toEqual({
    id: expect.any(String), variation_of: PARENT, commit: "abc1234def", folder: "plugins/shop", map_only: true,
    roles: { builder: { cli: "codex", model: "made-up-codex", effort: "high" } }, use_refinement_rubric: false,
    values: { scenarios: "Parent scenario", type: "mac", team_timeout_minutes: 240 },
  });
});

const MAP_A = "eval-map-a";
const MAP_B = "eval-map-b";

/** A valid build-from-map form payload matching the frozen M3 contract. */
function buildFormPayload(over: Record<string, unknown> = {}, workflow: string = WF) {
  const field = (name: string, type: string, label: string, fallback: unknown, extra: object = {}) => ({
    name, type, label, help: "", choices: null, default: fallback, ...extra,
  });
  return {
    format: 1,
    workflow,
    build_form: {
      parent: MAP_A,
      round: ROUND,
      mapped: {
        repository: "acme/toolkit",
        folder: "plugins/shop",
        commit: "abc1234def5678",
        must_do: "Call GET /orders first <script>alert(1)</script>",
        scenarios: "Late webhook retry",
        success_criteria: "Order row updated once",
        network: "allowlist",
        mcps: ["ORDER_API", "BILLING"],
        use_refinement_rubric: true,
        members: ["lead", "worker"],
        runs: ["mac/run-1"],
        team_timeout_seconds: 900,
      },
      fields: [
        field("builder_timeout_minutes", "number", "Builder and review calls", null, { minimum: 1 }),
        field("plan_timeout_minutes", "number", "Plan", null, { minimum: 0 }),
        field("max_tasks", "number", "Tasks per source", null, { minimum: 1 }),
        field("repair_rounds", "number", "Repair rounds", 2, { minimum: 0 }),
        field("lint", "boolean", "Lint", true),
        field("check", "boolean", "Check", true),
        field("analyze", "boolean", "Analyze", true),
      ],
      roles: [role("builder", "Builder", "codex"), role("solver", "Solver", "codex"), role("judge", "Judge", null), role("review", "Review", "claude-code")],
      time_limits_help: "In minutes. Empty: the limit of builder and review calls. 0: no limit.",
      actions: [{ id: "start", label: "Build from this map" }],
      refused: null,
      ...over,
    },
  };
}

it("holds a withdrawn pick on the build form, and clears a refusal once it is edited", async () => {
  const user = userEvent.setup();
  const made = app();
  made.buildForms[MAP_A] = { body: buildFormPayload() };
  made.buildAnswers = [{ status: 409, body: { detail: "This key can't be used." } }];
  const { client } = renderForm(USER, <EvalFormView workflowId={WF} draftWorkflowId={WF} roundId={ROUND} mapEvalId={MAP_A} />);
  await screen.findByRole("button", { name: "Build from this map" });
  await chooseJudge();
  await user.selectOptions(part("Builder").getByLabelText("Sign-in or key"), "codex-other");
  await user.click(screen.getByRole("button", { name: "Build from this map" }));
  await screen.findByText("This key can't be used.");
  const reads = () => made.read.mock.calls.filter((call) => String(call[0]).includes("/credentials")).length;
  const before = reads();
  made.keys = { ...KEYS, clis: KEYS.clis.map((each) => ({ ...each, credentials: each.credentials.slice(0, 1) })) };
  await act(() => client.invalidateQueries({ queryKey: refinementKeys.credentials(USER, WF) }));
  expect(reads()).toBeGreaterThan(before);
  expect(await screen.findByRole("option", { name: "Unavailable" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Build from this map" })).toBeDisabled();
  await user.selectOptions(part("Builder").getByLabelText("Sign-in or key"), "");
  expect(screen.queryByText("This key can't be used.")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Build from this map" })).toBeEnabled();
});

it("renders locked plain-text mapped inputs, submits only build fields + roles, and isolates drafts across map IDs and fresh form", async () => {
  const user = userEvent.setup();
  const made = app();
  made.buildForms[MAP_A] = { body: buildFormPayload() };
  made.buildForms[MAP_B] = { body: buildFormPayload({ parent: MAP_B }) };

  // Seed a fresh-form draft first to confirm `?map=` never reads or overwrites it.
  const freshSlot = `ge.eval-form.v1:${USER}:${WF}:${ROUND}`;
  window.sessionStorage.setItem(freshSlot, JSON.stringify({ id: "fresh-uuid-1", folder: "skills/deploy", extra: "", values: { scenarios: "Fresh scenario" }, agents: {}, picks: {}, rubric: null, sameSolver: true }));

  const first = renderForm(USER, <EvalFormView workflowId={WF} draftWorkflowId={WF} roundId={ROUND} mapEvalId={MAP_A} />);
  const submit = await screen.findByRole("button", { name: "Build from this map" });
  expect(screen.getByRole("heading", { name: "Build from this map" })).toBeVisible();
  expect(screen.getByRole("link", { name: "Saved map" })).toHaveAttribute("href", `/tasks/evals/${MAP_A}`);

  const locked = screen.getByRole("region", { name: "Locked from saved map" });
  expect(locked).toHaveTextContent("acme/toolkit");
  expect(locked).toHaveTextContent("abc1234");
  expect(locked).toHaveTextContent("plugins/shop");
  expect(locked).toHaveTextContent("Call GET /orders first <script>alert(1)</script>");
  expect(locked).toHaveTextContent("Late webhook retry");
  expect(locked).toHaveTextContent("Order row updated once");
  expect(locked).toHaveTextContent("Allowlist");
  expect(locked).toHaveTextContent("ORDER_API, BILLING");
  expect(locked).toHaveTextContent("15 min");
  expect(locked).toHaveTextContent("lead, worker");
  expect(locked).toHaveTextContent("mac/run-1");
  expect(within(locked).queryByRole("textbox")).toBeNull();
  expect(locked.textContent).not.toContain('"must_do"');
  expect(first.container.querySelector("script")).toBeNull();

  // Only build fields appear; no mapped controls or live trial toggle.
  expect(screen.queryByLabelText("Scenarios")).toBeNull();
  expect(screen.queryByLabelText("Task type")).toBeNull();
  expect(screen.queryByLabelText(/Use the approved refinement/)).toBeNull();

  await user.type(screen.getByLabelText("Tasks per source"), "3");
  await user.click(screen.getByLabelText("Check"));
  await chooseJudge();
  expect(submit).toBeEnabled();

  // Fresh form draft is untouched, and MAP_A draft is stored under its own key.
  expect(JSON.parse(window.sessionStorage.getItem(freshSlot)!).values.scenarios).toBe("Fresh scenario");
  const mapASlot = `ge.eval-build-form.v1:${USER}:${WF}:${ROUND}:${MAP_A}`;
  const mapBSlot = `ge.eval-build-form.v1:${USER}:${WF}:${ROUND}:${MAP_B}`;
  expect(JSON.parse(window.sessionStorage.getItem(mapASlot)!).values.max_tasks).toBe("3");
  expect(window.sessionStorage.getItem(mapBSlot)).toBeNull();

  // Opening MAP_B starts clean and does not inherit MAP_A's edits.
  first.unmount();
  const second = renderForm(USER, <EvalFormView workflowId={WF} draftWorkflowId={WF} roundId={ROUND} mapEvalId={MAP_B} />);
  await screen.findByRole("button", { name: "Build from this map" });
  expect(screen.getByLabelText("Tasks per source")).toHaveValue(null);
  second.unmount();

  // Returning to MAP_A restores its isolated draft and submits only build fields + roles.
  renderForm(USER, <EvalFormView workflowId={WF} draftWorkflowId={WF} roundId={ROUND} mapEvalId={MAP_A} />);
  const submitAgain = await screen.findByRole("button", { name: "Build from this map" });
  expect(screen.getByLabelText("Tasks per source")).toHaveValue(3);
  const draftId = JSON.parse(window.sessionStorage.getItem(mapASlot)!).id as string;

  await user.click(submitAgain);
  await waitFor(() => expect(made.buildSent).toHaveLength(1));
  expect(made.buildSent[0]?.evalId).toBe(MAP_A);
  expect(made.buildSent[0]?.body).toEqual({
    id: draftId,
    roles: {
      builder: { cli: "codex", model: "made-up-codex", effort: "high" },
      solver: { cli: "codex", model: "made-up-codex", effort: "high" },
      judge: { cli: "codex", model: "made-up-codex", effort: "high" },
      review: { cli: "claude-code", model: "made-up-claude", effort: "high" },
    },
    max_tasks: 3,
    check: false,
  });
  expect(push).toHaveBeenCalledWith("/tasks/evals/eval-1");
  expect(JSON.parse(window.sessionStorage.getItem(mapASlot)!).id).not.toBe(draftId);
});

it("preserves the idempotent UUID across 503 retries and blocks double presses while in flight", async () => {
  const user = userEvent.setup();
  const made = app();
  made.buildForms[MAP_A] = { body: buildFormPayload() };
  made.buildAnswers = [{ status: 503, body: { detail: "Refinement is unavailable." } }, STARTED];

  renderForm(USER, <EvalFormView workflowId={WF} draftWorkflowId={WF} roundId={ROUND} mapEvalId={MAP_A} />);
  const submit = await screen.findByRole("button", { name: "Build from this map" });
  await chooseJudge();

  // First press fails 503: shows unconfirmed message and retains the exact same UUID.
  await user.click(submit);
  expect(await screen.findByRole("alert")).toHaveTextContent("Press Build from this map again: it won't start a second eval.");
  expect(made.buildSent).toHaveLength(1);
  const firstId = made.buildSent[0]?.body.id;

  // Hold second press to verify double-press guard.
  const release = Promise.withResolvers<void>();
  made.hold = release.promise;
  await user.click(screen.getByRole("button", { name: "Build from this map" }));
  const pending = await screen.findByRole("button", { name: "Starting…" });
  expect(pending).toBeDisabled();
  await user.click(pending);
  expect(made.buildSent).toHaveLength(2);
  expect(made.buildSent[1]?.body.id).toBe(firstId);
  await act(async () => release.resolve());
  await waitFor(() => expect(push).toHaveBeenCalledWith("/tasks/evals/eval-1"));
});

it("handles stale/refused build-form, 409 submission refusal, and forged/mismatched map URLs", async () => {
  const user = userEvent.setup();
  const made = app();
  made.buildForms[MAP_A] = {
    body: buildFormPayload({
      mapped: null,
      actions: [],
      refused: { code: "map_changed", summary: "The saved map no longer matches its inputs. Map the workflow again." },
    }),
  };
  const refusedView = renderForm(USER, <EvalFormView workflowId={WF} draftWorkflowId={WF} roundId={ROUND} mapEvalId={MAP_A} />);
  expect(await screen.findByRole("alert")).toHaveTextContent("The saved map no longer matches its inputs. Map the workflow again.");
  expect(screen.queryByRole("button", { name: "Build from this map" })).toBeNull();
  refusedView.unmount();

  // Foreign or nonexistent map returns 404.
  const missingView = renderForm(USER, <EvalFormView workflowId={WF} draftWorkflowId={WF} roundId={ROUND} mapEvalId="eval-foreign" />);
  expect(await screen.findByRole("alert")).toHaveTextContent("This map was not found.");
  missingView.unmount();

  // Map belonging to a different round or workflow is refused cleanly.
  made.buildForms[MAP_A] = { body: buildFormPayload({ round: "other-round" }) };
  const wrongRound = renderForm(USER, <EvalFormView workflowId={WF} draftWorkflowId={WF} roundId={ROUND} mapEvalId={MAP_A} />);
  expect(await screen.findByRole("alert")).toHaveTextContent("This map does not belong to this refinement round.");
  wrongRound.unmount();

  // 409 refusal on submit surfaces service summary and reloads build-form.
  made.buildForms[MAP_A] = { body: buildFormPayload() };
  made.buildAnswers = [{ status: 409, body: { detail: "Open a new form for this eval" } }];
  renderForm(USER, <EvalFormView workflowId={WF} draftWorkflowId={WF} roundId={ROUND} mapEvalId={MAP_A} />);
  const submit = await screen.findByRole("button", { name: "Build from this map" });
  await chooseJudge();
  await user.click(submit);
  expect(await screen.findByRole("alert")).toHaveTextContent("Open a new form for this eval");
});

it("passes searchParams.map through RoundEvalPage and rejects empty or repeated map query params", async () => {
  const withMap = await RoundEvalPage({
    params: Promise.resolve({ workflowId: WF, roundId: ROUND }),
    searchParams: Promise.resolve({ map: MAP_A }),
  });
  expect(withMap.props).toMatchObject({ workflowId: WF, roundId: ROUND, mapEvalId: MAP_A });

  const plain = await RoundEvalPage({
    params: Promise.resolve({ workflowId: WF, roundId: ROUND }),
    searchParams: Promise.resolve({}),
  });
  expect(plain.props).toMatchObject({ workflowId: WF, roundId: ROUND, mapEvalId: undefined });

  for (const forged of [{ map: "" }, { map: [MAP_A, MAP_B] }]) {
    const page = await RoundEvalPage({
      params: Promise.resolve({ workflowId: WF, roundId: ROUND }),
      searchParams: Promise.resolve(forged),
    });
    expect(page.props).toMatchObject({ mapEvalId: "" });
  }
});
