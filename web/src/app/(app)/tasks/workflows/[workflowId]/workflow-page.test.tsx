import { QueryClient } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { AgentTraces } from "@/components/agent-traces";
import { AGY_ID, WORKFLOW_PLUGIN_HREF, workflowCredential, workflowPluginCard } from "@/components/workflow-proxy-line.test-support";
import * as analysesApi from "@/data/analyses-client";
import * as api from "@/data/client";
import { DatasetRequestError } from "@/data/dataset-client";
import * as pluginHooks from "@/data/plugin-cards-hooks";
import { recordsOf, refinementKeys } from "@/data/refinement-client";
import * as plugins from "@/data/plugin-settings-client";
import * as tracesApi from "@/data/traces-client";
import type { TraceGroup } from "@/data/traces-client";
import * as runsApi from "@/data/workflow-runs-client";
import type { WorkflowLane, WorkflowRun } from "@/data/workflow-runs-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";

import { WorkflowFolder, WorkflowPageView } from "./workflow-page";

/** The plugin cards the reader is shown as the app's live rows hold them. */
const live = vi.hoisted(() => ({ cards: undefined as object[] | undefined, picks: undefined as object[] | undefined }));
vi.mock("@/lib/zero-reads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroPluginPicks: /** Return the viewer's saved picks. */ (enabled: boolean) => (enabled ? live.picks : undefined),
  useZeroPluginCards: (enabled: boolean) => (enabled ? live.cards : undefined),
}));

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";

/** A time *minutes* before now, as the records write one. */
const ago = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString();

/** The workflow's record. */
function workflowRecord(over: Record<string, unknown> = {}) {
  return {
    id: WF, name: "Refactors", status: "idle", own: true, problem: null, lanes: 1, lanes_on: 1, runs: 1, open: 1,
    master_due: false, hide_off: false, group: null, actions: [], ...over,
  };
}

/** A lane's record. */
function laneRecord(name: string, over: Record<string, unknown> = {}) {
  return {
    workflow: WF, name, on: true, grouping: "off", status: "waiting", runs: 12, open: 3, next_run: null, latest: null,
    actions: [], ...over,
  };
}

/** A button of a record, as the service offers it. */
function action(id: string, label: string, over: Record<string, unknown> = {}) {
  return { id, label, enabled: true, why_not: null, input: [], ...over };
}

/** The app's run row. */
function run(laneName: string, name: string, over: Partial<WorkflowRun> = {}): WorkflowRun {
  return {
    run_id: `r-${laneName}-${name}`, workflow_id: WF, lane: laneName, folder: `f-${name}`, name, source_url: null,
    started_at: ago(180), last_event_at: ago(120), ended_at: ago(120),
    session_count: 4, step_count: 9, total_tokens: 48210, estimated_cost_usd: null, ...over,
  };
}

/** One workflow lane summary row. */
function laneRow(
  name: string,
  runs = 3,
  newest: Partial<WorkflowRun> = {},
  hasOpenRun = newest.ended_at === null,
): WorkflowLane {
  return { name, runs, newest: run(name, "nightly", newest), has_open_run: hasOpenRun };
}

/** One uploaded trace group. */
function group(status: TraceGroup["status"], over: Partial<TraceGroup> = {}): TraceGroup {
  return {
    group_id: `g-${status}`, folder_id: WF, label: `${status} session`, source: "claude_code",
    byte_count: 100, lane_count: 2, status, failure: null, uploaded_at: "2026-12-04T12:00:00Z", ...over,
  };
}

/** A full workflow refinement document. */
function doc(over: { workflows?: unknown[]; lanes?: unknown[]; runs?: unknown[]; rounds?: unknown[] } = {}) {
  return {
    status: 200,
    body: {
      format: 1,
      workflows: [workflowRecord()],
      lanes: [laneRecord("mac")],
      runs: [],
      rounds: [],
      ...over,
    },
  };
}

let databaseOwner = USER;

/** Stand in for the app's `/refinement/` routes. */
function service(answer: { status?: number; body: unknown } = doc()) {
  const staged = new Map<string, { lane: string; name: string; value: string; saved_at: string }>();
  const made = {
    answer,
    calls: [] as string[],
    sent: [] as [string, unknown][],
    staged,
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
    if (!path.startsWith("/refinement/")) throw new Error(`unexpected fetch ${String(input)}`);
    const method = init?.method ?? "GET";
    if (method === "PUT" && path.includes("/staged-settings/")) {
      const name = path.slice(path.lastIndexOf("/") + 1);
      const body = JSON.parse(String(init?.body ?? "{}")) as { value: string | null; lane?: string | null };
      made.sent.push([path, body]);
      const lane = body.lane ?? "";
      const key = `${lane}\0${name}`;
      if (!body.value || !String(body.value).trim()) staged.delete(key);
      else staged.set(key, { lane, name, value: String(body.value), saved_at: "2026-12-28T12:00:00Z" });
      return Response.json({ settings: Array.from(staged.values()) });
    }
    if (method === "POST") {
      made.sent.push([path, init?.body ? JSON.parse(String(init.body)) : undefined]);
      return new Response(JSON.stringify(made.answer.body), { status: made.answer.status ?? 200 });
    }
    made.calls.push(path);
    if (path.includes("/staged-settings")) {
      const query = path.includes("?") ? path.slice(path.indexOf("?") + 1) : "";
      const params = new URLSearchParams(query);
      const allLanes = params.get("all_lanes") === "true";
      const lane = params.get("lane") ?? "";
      const rows = Array.from(staged.values()).filter((row) => allLanes || row.lane === "" || row.lane === lane);
      return Response.json({ settings: rows });
    }
    if (path.endsWith("/refinements")) {
      return new Response(
        JSON.stringify({ format: 1, refinements: [], refinement_texts: [], rounds: [], pull_requests: [], earlier: 0 }),
        { status: 200 },
      );
    }
    if (path.includes("/settings")) {
      return new Response(JSON.stringify({ format: 1, settings: [], setting_texts: [], setting_defaults: [] }), { status: 200 });
    }
    if (path.endsWith("/database")) {
      return new Response(JSON.stringify({ is_set: false, connections: databaseOwner === USER ? [] : null }), { status: 200 });
    }
    if (path.includes("/credentials")) {
      return new Response(JSON.stringify({ clis: [], choices: [], picks: [] }), { status: 200 });
    }
    return new Response(JSON.stringify(made.answer.body), { status: made.answer.status ?? 200 });
  }));
  return made;
}

/** Mock folder and lanes reads for level 2. */
function app({
  lanes = [laneRow("mac")],
  owner = USER,
  setUp = true,
  groups = [] as TraceGroup[],
  refinement = { repository: null } as tracesApi.TraceFolderDetail["refinement"],
} = {}) {
  databaseOwner = owner;
  const folder = { folder_id: WF, owner_id: owner, name: "Refactors", created_at: "2026-12-04T10:00:00Z" };
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([folder]);
  return {
    folder: vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
      ...folder, groups, refinement: setUp ? refinement : null,
    }),
    lanes: vi.spyOn(runsApi, "fetchWorkflowLanes").mockResolvedValue(lanes),
    runs: vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([]),
  };
}

/** Mount level 2 inside the live stream provider. */
function renderPage(client?: QueryClient) {
  const { Wrapper } = liveWrapper(client);
  return render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });
}

beforeEach(() => {
  databaseOwner = USER;
  installFakeEventSource();
  vi.spyOn(plugins, "fetchOwnPluginPicks").mockResolvedValue([]);
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  live.cards = undefined;
  live.picks = undefined;
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("offers its owner Export workflow (.zip) in the header menu, and shows why none started", async () => {
  app();
  service();
  renderPage();
  const trigger = await screen.findByRole("button", { name: "Actions for Refactors" });
  expect(screen.queryByRole("button", { name: "Export workflow (.zip)" })).toBeNull();
  const others = globalThis.fetch;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) =>
    url.endsWith("/archive")
      ? Response.json({ detail: "Refinement is unavailable. Try again later." }, { status: 503 })
      : others(url, init)));
  await userEvent.click(trigger);
  await userEvent.click(screen.getByRole("menuitem", { name: "Export workflow (.zip)" }));
  expect(await screen.findByText("Refinement is unavailable. Try again later.")).toHaveAttribute("role", "alert");
  await userEvent.click(trigger);
  expect(screen.getByRole("menuitem", { name: "Export workflow (.zip)" })).toBeEnabled();
});

it("offers no workflow export menu to someone the workflow is shared with", async () => {
  app({ owner: "someone-else" });
  service();
  renderPage();
  await screen.findByRole("listitem", { name: "mac lane" });
  expect(screen.queryByRole("button", { name: "Actions for Refactors" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Export workflow (.zip)" })).toBeNull();
});

it("keeps Export workflow (.zip) in the header menu when refinement is off", async () => {
  app({ setUp: false });
  service();
  renderPage();
  const trigger = await screen.findByRole("button", { name: "Actions for Refactors" });
  expect(screen.queryByRole("button", { name: "Export workflow (.zip)" })).toBeNull();
  await userEvent.click(trigger);
  expect(screen.getByRole("menuitem", { name: "Export workflow (.zip)" })).toBeEnabled();
});

it("follows the viewer's Plugins pick in the workflow header without reloading the lane list", async () => {
  const { lanes } = app({ setUp: false });
  const { plugin, title, version, description, clis } = workflowPluginCard(null);
  live.cards = [{
    plugin, launch: "everyone",
    card: { plugin, title, version, description, clis, targets: [], external: true, own_picks: true, roles: [{ role: "agent", clis }] },
  }];
  live.picks = [];
  const credentials = vi.spyOn(api, "fetchCredentials").mockResolvedValue([workflowCredential()]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const view = renderPage();
  const row = await screen.findByRole("listitem", { name: "mac lane" });
  const header = within(screen.getByRole("banner"));
  expect(header.getByRole("link", { name: "Change Workflow refinement plugin pick in Settings" })).toHaveAttribute("href", WORKFLOW_PLUGIN_HREF);
  expect(header.getByText("Uses your defaults")).toBeVisible();
  expect(credentials).not.toHaveBeenCalled();

  live.picks = [{
    userId: USER, plugin, role: "agent", agent: "antigravity-cli", model: "gemini-3-pro", pickedModel: "gemini-3-pro",
    credentialId: AGY_ID, agentOptions: {}, viaGateway: false, updatedAt: Date.parse("2026-12-25T00:00:00Z"),
  }];
  view.rerender(<WorkflowPageView workflowId={WF} />);
  expect(await header.findByText("antigravity-cli · gemini-3-pro")).toBeVisible();
  expect(await header.findByText("my-agy-login (OAuth subscription)")).toBeVisible();
  expect(plugins.fetchOwnPluginPicks).not.toHaveBeenCalled();

  live.picks = [];
  view.rerender(<WorkflowPageView workflowId={WF} />);
  expect(header.getByText("Uses your defaults")).toBeVisible();
  expect(header.queryByText(/my-agy-login/)).toBeNull();
  expect(row).toBeVisible();
  expect(lanes).toHaveBeenCalledTimes(1);
});

it("renders level 2 lanes with owner Settings and staged Grouping while refinement is off, keeping On and service controls hidden", async () => {
  const { runs } = app({
    setUp: false,
    lanes: [
      laneRow("control/plane", 4, { ended_at: null }),
      laneRow("a%20b", 2),
      laneRow("a b", 1),
    ],
  });
  const made = service();
  made.staged.set("a b\0group", { lane: "a b", name: "group", value: "review", saved_at: "2026-12-28T12:00:00Z" });
  renderPage();

  expect(await screen.findByRole("heading", { level: 1, name: "Refactors" })).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Workflows" })).toHaveAttribute("href", "/tasks?section=workflows");
  expect(screen.queryByRole("navigation", { name: "Workflow views" })).toBeNull();
  expect(screen.getByRole("link", { name: "Settings" })).toHaveAttribute("href", `/tasks/workflows/${WF}/settings`);

  const cp = await screen.findByRole("listitem", { name: "control/plane lane" });
  expect(within(cp).getByRole("link", { name: "control/plane" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WF}/lanes/control%2Fplane`,
  );
  expect(within(cp).getByText("newest running")).toBeInTheDocument();
  expect(within(cp).getByText(/^4 runs · newest /)).toBeInTheDocument();
  expect(within(cp).getByRole("link", { name: "control/plane settings" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WF}/settings?lane=control%2Fplane`,
  );
  const cpGroup = await within(cp).findByRole("combobox", { name: "Grouping" });
  expect(cpGroup).toHaveValue("off");
  expect(within(cp).queryByRole("checkbox")).toBeNull();

  const ab = screen.getByRole("listitem", { name: "a b lane" });
  await waitFor(() => expect(within(ab).getByRole("combobox", { name: "Grouping" })).toHaveValue("review"));

  fireEvent.change(cpGroup, { target: { value: "on" } });
  await waitFor(() =>
    expect(made.sent).toEqual([[`/refinement/workflows/${WF}/staged-settings/group`, { value: "on", lane: "control/plane" }]]),
  );
  await waitFor(() => expect(cpGroup).toHaveValue("on"));

  expect(screen.getByRole("link", { name: "a%20b" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WF}/lanes/a%2520b`,
  );
  expect(screen.getByRole("link", { name: "a b" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WF}/lanes/a%20b`,
  );
  expect(made.calls.filter((call) => call.includes("/staged-settings"))).toEqual([
    `/refinement/workflows/${WF}/staged-settings?all_lanes=true`,
    `/refinement/workflows/${WF}/staged-settings?all_lanes=true`,
  ]);
  expect(runs).not.toHaveBeenCalled();
  await waitFor(() => expect(streamSubjects()).toContain(`trace_folder:${WF}`));
  expect(streamSubjects()).not.toContain(`gateway_calls:${USER}`);
});

it("lists uploaded trace groups at the foot of level 2 with colored status, failure reason, and Open link", async () => {
  app({
    setUp: false,
    lanes: [laneRow("mac", 1)],
    groups: [
      group("uploaded"),
      group("converting"),
      group("ready", { lane_count: 1 }),
      group("failed", { failure: "no lead lane in the upload" }),
    ],
  });
  service();
  renderPage();

  const section = await screen.findByRole("region", { name: "Uploaded traces" });
  const tones = { uploaded: "text-muted", converting: "text-accent", ready: "text-ok", failed: "text-err" } as const;
  for (const [status, tone] of Object.entries(tones)) {
    const item = within(section).getByRole("listitem", { name: `${status} session` });
    expect(within(item).getByText(status)).toHaveClass(tone);
    expect(within(item).getByRole("link", { name: `Open ${status} session` })).toHaveAttribute(
      "href",
      `/tasks/traces/g-${status}`,
    );
  }
  expect(within(within(section).getByRole("listitem", { name: "ready session" })).getByText(/^1 lane ·/)).toBeInTheDocument();
  expect(within(within(section).getByRole("listitem", { name: "failed session" })).getByText("no lead lane in the upload")).toHaveClass("text-err");
});

it("says it is loading until the folder answers", () => {
  app().folder.mockReturnValue(new Promise(() => {}));
  service();
  renderPage();
  expect(screen.getByText("Loading workflow…")).toBeInTheDocument();
});

it("says a workflow that is gone or not the reader's was not found, with no Retry", async () => {
  app().folder.mockRejectedValue(new DatasetRequestError("Trace not found", 404));
  service();
  renderPage();
  expect(await screen.findByText("This workflow was not found.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
});

it.each([
  ["loading", () => app().folder.mockReturnValue(new Promise(() => undefined)), "Loading workflow…"],
  ["gone", () => app().folder.mockRejectedValue(new DatasetRequestError("Trace not found", 404)), "This workflow was not found."],
  ["unreadable", () => app().folder.mockRejectedValue(new DatasetRequestError("broke", 500)), "Could not load this workflow."],
  ["shown", () => app(), "Workflows"],
])("scrolls in itself when %s, as the app shell clips what overflows", async (_state, arrange, words) => {
  arrange();
  service();
  const { container } = renderPage();
  await screen.findByText(words);
  expect(container.firstElementChild).toHaveClass("h-full", "overflow-y-auto");
});

it.each([401, 403, 404])("hides the workflow and stops following plugins after %i until the folder read succeeds", async (status) => {
  const { folder } = app({ setUp: false });
  const follow = vi.spyOn(pluginHooks, "useFollowPlugins");
  const { client } = liveWrapper();
  service();
  renderPage(client);
  const key = tracesApi.traceKeys.folder(USER, WF);
  const title = { level: 1, name: "Refactors" };
  expect(await screen.findByRole("heading", title)).toBeVisible();
  const previous = client.getQueryData(key);
  expect(follow).toHaveBeenLastCalledWith(true);
  folder.mockRejectedValueOnce(new DatasetRequestError("Denied", status));
  act(() => emitChange([`trace_folder:${WF}`]));
  const refusal = status === 404 ? "This workflow was not found." : "You don't have access to this workflow.";
  expect(await screen.findByText(refusal)).toBeVisible();
  expect(screen.queryByRole("heading", title)).toBeNull();
  expect(follow).toHaveBeenLastCalledWith(false);
  act(() => { client.setQueryData(key, previous); });
  await waitFor(() => expect(client.getQueryState(key)?.status).toBe("success"));
  expect(screen.queryByRole("heading", title)).toBeNull();
  folder.mockRejectedValueOnce(new DatasetRequestError("Unavailable", 503));
  act(() => emitChange([`trace_folder:${WF}`]));
  expect(await screen.findByText("Could not load this workflow.")).toBeVisible();
  expect(screen.queryByRole("heading", title)).toBeNull();
  expect(follow).toHaveBeenLastCalledWith(false);
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("heading", title)).toBeVisible();
  expect(follow).toHaveBeenLastCalledWith(true);
});

it("restores a folder when a successful read matches a late cache update", async () => {
  const { folder } = app({ setUp: false });
  const { client } = liveWrapper();
  service();
  renderPage(client);
  const key = tracesApi.traceKeys.folder(USER, WF);
  const title = { level: 1, name: "Refactors" };
  expect(await screen.findByRole("heading", title)).toBeVisible();
  const previous = client.getQueryData(key);
  folder.mockRejectedValueOnce(new DatasetRequestError("Denied", 404));
  act(() => emitChange([`trace_folder:${WF}`]));
  expect(await screen.findByText("This workflow was not found.")).toBeVisible();
  act(() => { client.setQueryData(key, previous); });
  await waitFor(() => expect(client.getQueryState(key)?.status).toBe("success"));
  expect(screen.queryByRole("heading", title)).toBeNull();
  act(() => emitChange([`trace_folder:${WF}`]));
  expect(await screen.findByRole("heading", title)).toBeVisible();
});

it("retains the authorized workflow across a transient folder failure", async () => {
  const { folder } = app({ setUp: false });
  service();
  renderPage();
  const heading = await screen.findByRole("heading", { level: 1, name: "Refactors" });
  folder.mockRejectedValueOnce(new DatasetRequestError("Unavailable", 503));
  act(() => emitChange([`trace_folder:${WF}`]));
  expect(await screen.findByText("Could not load this workflow.")).toBeVisible();
  expect(heading).toBeVisible();
});

it("offers Retry when the app's read fails, and shows the workflow once it answers", async () => {
  const { folder } = app();
  folder.mockRejectedValueOnce(new DatasetRequestError("broke", 500));
  service();
  renderPage();
  expect(await screen.findByText("Could not load this workflow.")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("heading", { level: 1, name: "Refactors" })).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Workflows" })).toHaveAttribute("href", "/tasks?section=workflows");
});

it("keeps lanes with app counts while the service does not answer, and reads again on Retry", async () => {
  app({ lanes: [laneRow("mac", 5)] });
  const made = service({ status: 503, body: { detail: "Refinement is unavailable. Try again later." } });
  renderPage();
  const alert = (await screen.findByText("Refinement is unavailable. Try again later.")).closest('[role="alert"]') as HTMLElement;
  const mac = await screen.findByRole("listitem", { name: "mac lane" });
  expect(within(mac).getByRole("link", { name: "mac" })).toHaveAttribute("href", `/tasks/workflows/${WF}/lanes/mac`);
  expect(within(mac).getByText(/^5 runs · newest /)).toBeInTheDocument();

  made.answer = doc({ lanes: [laneRecord("mac", { runs: 12, open: 3 })] });
  await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
  expect(await within(mac).findByText("12 runs · 3 not refined yet")).toBeInTheDocument();
  expect(screen.queryByText("Refinement is unavailable. Try again later.")).not.toBeInTheDocument();
});

it("keeps what it showed when a later re-read fails, and says so", async () => {
  app();
  const made = service(doc());
  renderPage();
  await screen.findByText("1 lane on · 1 run");
  made.answer = { status: 503, body: {} };
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => emitChange([`refinement:${WF}`]));
  expect(await screen.findByText("Could not refresh refinement results.")).toBeInTheDocument();
  expect(screen.getByText("12 runs · 3 not refined yet")).toBeInTheDocument();
});

it("lists a lane the service knows that has no app run yet, with its counts", async () => {
  app({ lanes: [laneRow("mac")] });
  service(doc({ lanes: [laneRecord("mac"), laneRecord("web", { runs: 30, open: 0 })] }));
  renderPage();
  const web = await screen.findByRole("listitem", { name: "web lane" });
  expect(within(web).getByText("30 runs · 0 not refined yet")).toBeInTheDocument();
  expect(within(web).getByRole("link", { name: "web" })).toHaveAttribute("href", `/tasks/workflows/${WF}/lanes/web`);
});

it("says No runs yet when a workflow has no lanes", async () => {
  app({ lanes: [], setUp: false });
  service();
  renderPage();
  expect(await screen.findByText("No runs yet.")).toBeInTheDocument();
});

it("reads the rounds when the list had cached the workflow without them", async () => {
  app();
  const made = service(doc());
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  const listed = { format: 1, workflows: [workflowRecord()], lanes: [{ ...laneRecord("mac"), actions: [] }] };
  client.setQueryData(refinementKeys.workflow(USER, WF), recordsOf([listed as never], WF));
  renderPage(client);
  expect(await screen.findByText("12 runs · 3 not refined yet")).toBeInTheDocument();
  expect(made.calls.filter((path) => path === `/refinement/workflows/${WF}`)).toHaveLength(1);
  expect(new Set(made.calls)).toEqual(
    new Set([
      `/refinement/workflows/${WF}`,
      `/refinement/workflows/${WF}/refinements`,
      `/refinement/workflows/${WF}/settings`,
      `/refinement/workflows/${WF}/database`,
    ]),
  );
});

it.each([true, false])("links the workflow's name on level 1 to level 2 whether refinement is set up (%s)", async (setUp) => {
  app({ setUp, lanes: [laneRow("mac", 2)] });
  service({ body: [{ format: 1, workflows: [], lanes: [] }] });
  const { Wrapper } = liveWrapper();
  render(<AgentTraces />, { wrapper: Wrapper });
  const card = await screen.findByRole("listitem", { name: "Refactors" });
  expect(within(card).getByRole("link", { name: "Refactors" })).toHaveAttribute("href", `/tasks/workflows/${WF}`);
});

it("offers the owner the workflow's settings and each lane's, and someone it is shared with none", async () => {
  app({ lanes: [laneRow("a&b")] });
  service(doc({ lanes: [laneRecord("a&b")] }));
  const view = renderPage();
  const settings = `/tasks/workflows/${WF}/settings`;
  expect(await screen.findByRole("link", { name: "a&b settings" })).toHaveAttribute("href", `${settings}?lane=a%26b`);
  expect(screen.getByRole("link", { name: "Settings" })).toHaveAttribute("href", settings);
  view.unmount();

  app({ lanes: [laneRow("a&b")], owner: "someone-else" });
  renderPage();
  await screen.findByRole("listitem", { name: "a&b lane" });
  expect(screen.queryByRole("link", { name: /settings/i })).toBeNull();
});

it("turns a lane on and groups it from the workflow's own page", async () => {
  const takes = (name: string, type: string, choices: string[] | null) => [{ name, type, choices, required: true }];
  const off = laneRecord("mac", {
    on: false,
    status: "off",
    actions: [
      action("switch", "On", { input: takes("on", "boolean", null) }),
      action("group", "Grouping", { input: takes("group", "choice", ["on", "review", "off"]) }),
    ],
  });
  app();
  const made = service(doc({ lanes: [off] }));
  renderPage();

  const mac = within(await screen.findByRole("listitem", { name: "mac lane" }));
  await userEvent.click(await mac.findByRole("checkbox", { name: "On" }));
  await userEvent.selectOptions(mac.getByRole("combobox", { name: "Grouping" }), "review");

  await waitFor(() => expect(made.sent).toEqual([
    [`/refinement/workflows/${WF}/switch`, { lane: "mac", on: true }],
    [`/refinement/workflows/${WF}/settings/group`, { value: "review", lane: "mac" }],
  ]));
});

it.each([true, false])("uses the workflow repository for lanes but never a lane override for the master (workflow linked: %s)", async (workflowLinked) => {
  const waiting = { code: "repository", summary: "The linked repository can't be reached." };
  const missing = "No repository is linked.";
  const repository = { full_name: "acme/skills", folder: "", linked_at: ago(60), source_id: null };
  const actionToSwitch = action("switch", "On", { input: [{ name: "on", type: "boolean", choices: null, required: true }] });
  const lane = laneRecord("mac", { next_run: "f-nightly", actions: [actionToSwitch] });
  const masterGroup = {
    number: 1, asked: false, picked: [], note: null, waits_for_button: true,
    done: [], waiting: [], review: [], failed: [], missing: [], last: null,
  };
  const round = {
    id: "master", kind: "master", workflow: WF, lane: null, run: null, status: "plan_failed",
    created_at: ago(30), grouped: false, retry_of: null, group: 1, sources: [], stages: [],
    agent: { cli: "claude", model: "fixture", effort: "high", own_login: false }, failure: waiting, actions: [],
  };
  const source = {
    workflow: WF, lane: "mac", name: "f-nightly", started_at: ago(40), saved_at: ago(30), finished: true,
    trace_files: 0, refined: false, refined_by: null, refined_at: null, importing_since: null, waiting,
    outcomes: null, board: null, rounds: [], round: null, actions: [],
  };
  const held = { workflows: [workflowRecord({ group: masterGroup })], rounds: [round], runs: [source] };
  app({ refinement: {
    repository: workflowLinked ? repository : null,
    lane_repositories: new Map(workflowLinked ? [] : [["mac", repository]]),
  } });
  const made = service(doc({ ...held, lanes: [{ ...lane, on: false, status: "off" }] }));
  renderPage();

  const master = within(await screen.findByRole("region", { name: "Master & rounds" }));
  expect(master.getByText(workflowLinked ? waiting.summary : missing)).toBeVisible();
  const mac = within(screen.getByRole("listitem", { name: "mac lane" }));
  made.answer = doc({ ...held, lanes: [lane] });
  await userEvent.click(mac.getByRole("checkbox", { name: "On" }));
  expect(await mac.findByText(waiting.summary)).toBeVisible();
});

it("hides off lanes with all runs ended, while keeping older-running and newest-running lanes visible", async () => {
  app({
    lanes: [
      laneRow("all-ended", 2, { ended_at: ago(10) }, false),
      laneRow("older-open", 2, { ended_at: ago(10) }, true),
      laneRow("newest-open", 2, { ended_at: null }, true),
    ],
  });
  service(doc({
    workflows: [workflowRecord({ hide_off: true })],
    lanes: [
      laneRecord("all-ended", { on: false, status: "off" }),
      laneRecord("older-open", { on: false, status: "off" }),
      laneRecord("newest-open", { on: false, status: "off" }),
    ],
  }));
  renderPage();

  expect(await screen.findByRole("checkbox", { name: "Hide 1 inactive lane that is off" })).toBeChecked();
  expect(screen.getByRole("listitem", { name: "older-open lane" })).toBeInTheDocument();
  expect(screen.getByRole("listitem", { name: "newest-open lane" })).toBeInTheDocument();
  expect(screen.queryByRole("listitem", { name: "all-ended lane" })).not.toBeInTheDocument();
  // An older open run is not labeled as newest running.
  expect(within(screen.getByRole("listitem", { name: "older-open lane" })).queryByText("newest running")).toBeNull();
  expect(within(screen.getByRole("listitem", { name: "newest-open lane" })).getByText("newest running")).toBeInTheDocument();
  expect(screen.getByRole("listitem", { name: "older-open lane" })).not.toHaveClass("opacity-60");
});

it("keeps a saved hide preference reversible when no lanes are hideable", async () => {
  app({ lanes: [laneRow("running", 1, { ended_at: null }, true)] });
  service(doc({
    workflows: [workflowRecord({ hide_off: true })],
    lanes: [laneRecord("running", { on: false, status: "off" })],
  }));
  renderPage();

  expect(await screen.findByRole("checkbox", { name: "Hide the lanes that are off" })).toBeChecked();
  expect(screen.getByRole("listitem", { name: "running lane" })).toBeVisible();
});

const LEGEND = "✓ done · ● working · ✕ failed · ○ waiting, off or unknown";

it.each([true, false])("explains the lane marks above the rows with refinement set up %s", async (setUp) => {
  app({ setUp, lanes: [laneRow("mac")] });
  service(doc({ lanes: [laneRecord("mac")] }));
  renderPage();
  const row = await screen.findByRole("listitem", { name: "mac lane" });
  expect(within(row).getByRole("img")).toBeVisible();
  const legend = screen.getByText((_, element) => element?.tagName === "P" && element.textContent === LEGEND);
  expect(legend.compareDocumentPosition(row) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

it("shows no legend while every lane is hidden", async () => {
  app({ lanes: [laneRow("mac", 1, { ended_at: ago(10) }, false)] });
  service(doc({ workflows: [workflowRecord({ hide_off: true })], lanes: [laneRecord("mac", { on: false, status: "off" })] }));
  renderPage();
  await screen.findByText("Every lane is off: untick Hide to see them.");
  expect(screen.queryByText(/waiting, off or unknown/)).toBeNull();
});

it("shows the workflow's problem on level 2", async () => {
  app();
  service(doc({
    workflows: [workflowRecord({ problem: { code: "manifest", summary: "Its se.toml does not pass the checker." } })],
  }));
  renderPage();
  expect(await screen.findByText("Its se.toml does not pass the checker.")).toBeInTheDocument();
});

it("gives someone the workflow is shared with the same lane statuses and counts and no buttons", async () => {
  vi.mocked(plugins.fetchOwnPluginPicks).mockResolvedValue([workflowPluginCard(AGY_ID)]);
  const credentials = vi.spyOn(api, "fetchCredentials").mockResolvedValue([workflowCredential()]);
  app({ owner: "someone-else" });
  const switched = vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({
    plugin: "", version: "", targets: [], refusal: null,
  });
  service(doc({ lanes: [laneRecord("mac", { status: "working", runs: 12, open: 3 })] }));
  renderPage();
  expect(await screen.findByText("Working")).toBeInTheDocument();
  expect(screen.getByText("12 runs · 3 not refined yet")).toBeInTheDocument();
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
  await waitFor(() => expect(switched).toHaveResolved());
  expect(screen.queryByRole("link", { name: "Start a refinement" })).toBeNull();
  expect(screen.queryByText("Plugins pick:")).toBeNull();
  expect(plugins.fetchOwnPluginPicks).not.toHaveBeenCalled();
  expect(credentials).not.toHaveBeenCalled();
});

it("shows what changed while the reader was away, with no notice, on coming back", async () => {
  app();
  const made = service(doc({ lanes: [laneRecord("mac", { status: "working" })] }));
  const { Wrapper } = liveWrapper();
  const view = render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });
  expect(await screen.findByText("Working")).toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => markReady());

  view.rerender(<></>);
  await waitFor(() => expect(streamSubjects()).not.toContain(`refinement:${WF}`));
  made.answer = doc({ lanes: [laneRecord("mac", { status: "done" })] });
  view.rerender(<WorkflowPageView workflowId={WF} />);

  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => markReady());
  expect(await screen.findByText("Done")).toBeInTheDocument();
});

it("keeps stored app lane counts and newest time beside mismatched service counts and for app-only lanes", async () => {
  app({ lanes: [laneRow("mac", 5), laneRow("app-only", 3)] });
  service(doc({
    workflows: [workflowRecord({ lanes_on: 1, runs: 12 })],
    lanes: [laneRecord("mac", { runs: 12, open: 3 })],
  }));
  renderPage();

  const mac = await screen.findByRole("listitem", { name: "mac lane" });
  expect(mac.parentElement).toHaveClass("divide-y");
  expect(mac).not.toHaveClass("border");
  expect(await within(mac).findByText("12 runs · 3 not refined yet")).toBeInTheDocument();
  expect(within(mac).getByText(/^Stored: 5 runs · newest /)).toBeInTheDocument();

  const appOnly = screen.getByRole("listitem", { name: "app-only lane" });
  expect(within(appOnly).getByText(/^Stored: 3 runs · newest /)).toBeInTheDocument();
});

it("keeps stored app lane counts and newest time when the refinement service holds no records", async () => {
  app({ lanes: [laneRow("mac", 5)] });
  service(doc({ workflows: [], lanes: [], runs: [], rounds: [] }));
  renderPage();

  expect(await screen.findByText("No refinement records yet.")).toBeInTheDocument();
  const mac = await screen.findByRole("listitem", { name: "mac lane" });
  expect(within(mac).getByText(/^Stored: 5 runs · newest /)).toBeInTheDocument();
});

it("keeps uploaded trace groups visible on level 2 when loading lanes fails", async () => {
  const { lanes } = app({
    setUp: false,
    groups: [group("ready", { lane_count: 1 })],
  });
  lanes.mockRejectedValue(new DatasetRequestError("upstream down", 503));
  service();
  renderPage();

  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("Could not load this workflow's lanes.");
  expect(within(alert).getByRole("button", { name: "Retry" })).toBeInTheDocument();
  const section = screen.getByRole("region", { name: "Uploaded traces" });
  expect(within(section).getByRole("listitem", { name: "ready session" })).toBeInTheDocument();
  expect(within(section).getByRole("link", { name: "Open ready session" })).toHaveAttribute(
    "href",
    "/tasks/traces/g-ready",
  );
});

it("updates an uploaded group's status on level 2 when its trace_folder subject changes", async () => {
  const { folder } = app({ setUp: false, lanes: [laneRow("mac", 1)], groups: [group("converting", { group_id: "g-1", label: "session" })] });
  const baseFolder = { folder_id: WF, owner_id: USER, name: "Refactors", created_at: "2026-12-04T10:00:00Z", refinement: null };
  let current: TraceGroup["status"] = "converting";
  folder.mockImplementation(async () => ({ ...baseFolder, groups: [group(current, { group_id: "g-1", label: "session" })] }));
  service();
  renderPage();

  const row = await screen.findByRole("listitem", { name: "session" });
  expect(within(row).getByText("converting")).toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toContain(`trace_folder:${WF}`));
  current = "ready";
  act(() => emitChange([`trace_folder:${WF}`]));

  await waitFor(() => expect(within(screen.getByRole("listitem", { name: "session" })).getByText("ready")).toBeInTheDocument());
});

it("keeps the Master plan card visible with no start buttons when Settings Plugins blocks launching", async () => {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({
    plugin: "", version: "", targets: [], refusal: "admins_only",
  });
  const masterGroup = {
    number: 1, asked: false, picked: [], note: null, waits_for_button: true,
    done: [], waiting: [], review: [], failed: [], missing: [], last: null,
  };
  app({ lanes: [laneRow("mac", 1)] });
  service(doc({
    workflows: [workflowRecord({ group: masterGroup, actions: [action("master_now", "Plan the master now"), action("replan", "Plan")] })],
  }));
  renderPage();

  expect(await screen.findByRole("region", { name: "Master & rounds" })).toBeVisible();
  expect(screen.queryAllByRole("button", { name: /Plan the master|Plan/ })).toEqual([]);
  expect(screen.queryByRole("link", { name: "Start a refinement" })).toBeNull();
});

it("mounts editable Loop settings, Target, and Database on level 2 before switch-on and keeps shared readers read-only", async () => {
  app({ setUp: false, lanes: [laneRow("mac", 2)] });
  const made = service();
  const ownerView = renderPage();

  const card = await screen.findByRole("region", { name: "Loop settings" });
  const details = card.querySelector("details")!;
  const summary = card.querySelector("summary")!;
  expect(details).not.toHaveAttribute("open");
  expect(within(summary).getByRole("status")).toHaveTextContent(
    "Refinement is not switched on yet. Edits are saved and apply automatically when it is.",
  );
  fireEvent.click(summary);
  expect(within(within(card).getByRole("group", { name: "Target" })).getByRole("button", { name: "Link a repository" })).toBeInTheDocument();
  expect(await within(within(card).getByRole("group", { name: "Database" })).findByRole("button", { name: "Connect a database" })).toBeInTheDocument();

  const brief = within(within(card).getByRole("group", { name: "Brief" })).getByRole("textbox");
  expect(brief).not.toHaveAttribute("readonly");
  expect(brief).toHaveAttribute("placeholder", "Default");

  const stopAt = within(within(card).getByRole("group", { name: "Stop at" })).getByRole("combobox");
  expect(stopAt).not.toBeDisabled();
  expect(stopAt).toHaveValue("plan");
  const options = within(stopAt).getAllByRole("option") as HTMLOptionElement[];
  expect(options.every((option) => !option.disabled)).toBe(true);
  fireEvent.change(stopAt, { target: { value: "pr" } });
  await waitFor(() => expect(made.sent).toContainEqual([`/refinement/workflows/${WF}/staged-settings/stop_at`, { value: "pr" }]));
  expect(within(card).queryByRole("textbox", { name: "Custom model name" })).toBeNull();
  ownerView.unmount();

  // Shared reader off-mode: no Settings links, no lane Grouping select, zero /staged-settings or /credentials calls.
  databaseOwner = "someone-else";
  app({ setUp: false, owner: "someone-else", lanes: [laneRow("mac", 2)] });
  const sharedMade = service();
  renderPage();
  const sharedRow = await screen.findByRole("listitem", { name: "mac lane" });
  expect(screen.queryByRole("link", { name: "Settings" })).toBeNull();
  expect(within(sharedRow).queryByRole("link", { name: /settings/i })).toBeNull();
  expect(within(sharedRow).queryByRole("combobox")).toBeNull();
  expect(sharedMade.calls).toEqual([`/refinement/workflows/${WF}/database`]);
  databaseOwner = USER;
});

it("hides off-mode lane Grouping selects while staged settings fail so Separate is never shown falsely", async () => {
  app({ setUp: false, lanes: [laneRow("mac", 1)] });
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const raw = String(input);
    if (raw.includes("/staged-settings")) return Response.json({ detail: "Unavailable" }, { status: 503 });
    if (raw.endsWith("/database")) return Response.json({ is_set: false, connections: [] });
    if (raw.includes("/credentials")) return Response.json({ clis: [], choices: [], picks: [] });
    throw new Error(`unexpected fetch ${raw}`);
  }));
  renderPage();

  const row = await screen.findByRole("listitem", { name: "mac lane" });
  expect(await screen.findByText("Could not load saved settings.")).toBeInTheDocument();
  expect(within(row).queryByRole("combobox", { name: "Grouping" })).toBeNull();
});

it("unmounts cached workflow and Loop settings immediately on live 403 access loss with no Retry", async () => {
  const { folder } = app({ setUp: false, lanes: [laneRow("mac", 1)] });
  service();
  renderPage();

  expect(await screen.findByRole("region", { name: "Loop settings" })).toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toContain(`trace_folder:${WF}`));

  folder.mockRejectedValue(new DatasetRequestError("Forbidden", 403));
  act(() => emitChange([`trace_folder:${WF}`]));

  expect(await screen.findByRole("alert")).toHaveTextContent("You don't have access to this workflow.");
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  expect(screen.queryByRole("region", { name: "Loop settings" })).toBeNull();
});

it("omits the Loop settings card on the Event log view", async () => {
  app({ lanes: [laneRow("mac", 1)] });
  service();
  const { Wrapper } = liveWrapper();
  render(<WorkflowPageView workflowId={WF} log />, { wrapper: Wrapper });

  expect(await screen.findByRole("heading", { level: 1, name: "Event log" })).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Loop settings" })).toBeNull();
});

it("puts Start a refinement in the L2 workflow header and hides the empty Custom refinements card", async () => {
  app();
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({
    plugin: "", version: "", targets: [], refusal: null,
  });
  service();
  renderPage();

  const header = within(await screen.findByRole("banner"));
  expect(await header.findByRole("link", { name: "Start a refinement" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WF}/refine`,
  );
  await waitFor(() => expect(screen.queryByRole("region", { name: "Custom refinements" })).toBeNull());
});

it("preserves the route title for nested WorkflowFolder callers that do not opt in", async () => {
  app({ setUp: false, lanes: [laneRow("mac", 1)] });
  service();
  document.title = "Workflow settings — Standard Environments";
  const { Wrapper } = liveWrapper();
  render(
    <WorkflowFolder workflowId={WF} requireRefinement={false}>
      {(folder) => <p>{folder.name}</p>}
    </WorkflowFolder>,
    { wrapper: Wrapper },
  );

  expect(await screen.findByText("Refactors")).toBeInTheDocument();
  expect(document.title).toBe("Workflow settings — Standard Environments");
});

it("syncs document.title for WorkflowFolder callers that opt in with fallbackTitle or titleSuffix", async () => {
  app({ setUp: false, lanes: [laneRow("mac", 1)] });
  service();
  document.title = "";
  const { Wrapper } = liveWrapper();
  render(
    <WorkflowFolder workflowId={WF} requireRefinement={false} fallbackTitle="Workflow log" titleSuffix="Event log">
      {(folder) => <p>{folder.name}</p>}
    </WorkflowFolder>,
    { wrapper: Wrapper },
  );

  expect(await screen.findByText("Refactors")).toBeInTheDocument();
  await waitFor(() => expect(document.title).toBe("Refactors — Event log — Standard Environments"));
});
