import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import { DatasetRequestError } from "@/data/dataset-client";
import * as qaApi from "@/data/task-qa-client";
import type { TraceGroupDetail, TraceLane } from "@/data/traces-client";
import * as identityStore from "@/lib/identity-store";
import { FakeSource, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
import type { ModuleHostProps } from "@/modules/host";

import { TraceGroupView } from "./trace-group";

vi.mock("@/modules/host", () => ({
  /** Stand in for the viewer: name the trajectory the page hands its trajectory slot. */
  ModuleHost: ({ slot, resources }: ModuleHostProps) => (
    <output aria-label={`${slot} viewer`}>{resources.trajectory ? `${resources.trajectory.session_id}: ${resources.trajectory.steps.length} steps` : "empty"}</output>
  ),
}));

const FOLDER_ID = "f0000000-0000-4000-8000-000000000001";

/** A lane as the group route nests it. */
function lane(laneId: string, overrides: Partial<TraceLane> = {}): TraceLane {
  return {
    lane_id: laneId, group_id: "g-1", parent_lane_id: null, agent_id: null, harness: "claude-code", event_count: 4,
    started_at: null, ended_at: null, depth: 0, children: [], ...overrides,
  };
}

/** The group detail with *lanes*, in *status*. */
function group(status: TraceGroupDetail["status"], lanes: TraceLane[]): TraceGroupDetail {
  return {
    group_id: "g-1", folder_id: FOLDER_ID, label: "Refactor session", source: "claude-code", status, failure: null,
    uploaded_at: "2026-12-04T11:00:00Z", byte_count: 2048, lane_count: lanes.length, lanes,
  };
}

/** The lane display route's body: *steps* user steps of session *session*, one fragment each. */
function display(session: string, steps: number) {
  return {
    metadata: { schema_version: "ATIF-v1.5", agent: { name: "claude-code" }, session_id: session, step_count: steps },
    chunks: Array.from({ length: steps }, (_, index) => ({
      chunk_index: index, step_index: index, part_index: 0, part_count: 1,
      content: JSON.stringify({ step_id: index + 1, source: "user", message: `step ${index + 1}` }),
    })),
    total_bytes: 512,
  };
}

/** Answer the API by path from *routes*, and every other path with 404. */
function serve(routes: Record<string, () => unknown>) {
  const request = vi.fn(async (url: string) => {
    const route = routes[new URL(url, "http://localhost").pathname.replace(/^\/api\/ge/, "")];
    return route ? new Response(JSON.stringify(route()), { status: 200 }) : new Response(JSON.stringify({ detail: "not found" }), { status: 404 });
  });
  vi.stubGlobal("fetch", request);
  return request;
}

/** Answer the trace-to-skill switch with *refusal*, and whether a kept-out caller has *saved* conversations. */
function launchSwitch(refusal: analysesApi.AnalysisLaunchOptions["refusal"], saved = false) {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "trace-to-skill", version: "0.1.0", targets: [], refusal });
  vi.spyOn(qaApi, "hasSavedConversations").mockResolvedValue(saved);
}

/** Mount the group page with the tab's live stream. */
function renderGroup() {
  const { Wrapper } = liveWrapper();
  return render(<TraceGroupView groupId="g-1" />, { wrapper: Wrapper });
}

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("plays the lead lane first, nests each subagent under its lead, and plays the lane picked", async () => {
  launchSwitch(null);
  const explorer = lane("l-2", { parent_lane_id: "l-1", agent_id: "explorer", depth: 1 });
  serve({
    "/trace-groups/g-1": () => group("ready", [lane("l-1", { children: [explorer] })]),
    "/trace-lanes/l-1/display": () => display("lead-session", 1),
    "/trace-lanes/l-2/display": () => display("explorer-session", 2),
  });

  renderGroup();

  expect(await screen.findByRole("status", { name: "trajectory viewer" })).toHaveTextContent("lead-session: 1 steps");
  expect(screen.getByRole("link", { name: "Workflows" })).toHaveAttribute("href", "/tasks?section=workflows");
  const lead = screen.getByRole("button", { name: /^Lead/ });
  expect(lead).toHaveAttribute("aria-pressed", "true");
  const sub = screen.getByRole("button", { name: /^explorer/ });
  expect(within(screen.getByRole("navigation", { name: "Lanes" })).getAllByRole("button")).toEqual([lead, sub]);
  expect(lead.closest("li")).toHaveAttribute("aria-level", "1");
  expect(sub.closest("li")).toHaveAttribute("aria-level", "2");
  await userEvent.click(sub);
  await waitFor(() => expect(screen.getByRole("status", { name: "trajectory viewer" })).toHaveTextContent("explorer-session: 2 steps"));
  expect(sub).toHaveAttribute("aria-pressed", "true");
});

it("shows a converting group's lanes once its folder's subject reports the conversion", async () => {
  launchSwitch(null);
  let stored = group("converting", []);
  const request = serve({ "/trace-groups/g-1": () => stored, "/trace-lanes/l-1/display": () => display("lead-session", 1) });

  renderGroup();
  expect(await screen.findByText("converting")).toBeInTheDocument();
  expect(screen.queryByRole("status", { name: "trajectory viewer" })).toBeNull();
  expect(screen.getByText("Lanes play once the group is ready.")).toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toContain(`trace_folder:${FOLDER_ID}`));
  await act(async () => {
    FakeSource.instances.at(-1)!.emit("ready");
    await new Promise((resolve) => setTimeout(resolve));
  });

  stored = group("ready", [lane("l-1")]);
  act(() => FakeSource.instances.at(-1)!.changed([`trace_folder:${FOLDER_ID}`]));

  expect(await screen.findByRole("status", { name: "trajectory viewer" })).toHaveTextContent("lead-session: 1 steps");
  expect(request.mock.calls.some(([url]) => String(url).includes("/trace-lanes/l-1/display"))).toBe(true);
  expect(screen.queryByText("Lanes play once the group is ready.")).toBeNull();
});

it("says the lane is loading while its display is on the way", async () => {
  launchSwitch(null);
  vi.stubGlobal("fetch", vi.fn(async (url: string) => (
    String(url).includes("/trace-lanes/")
      ? new Promise<Response>(() => {})
      : new Response(JSON.stringify(group("ready", [lane("l-1")])), { status: 200 })
  )));

  renderGroup();

  expect(await screen.findByText("Loading lane…")).toBeInTheDocument();
  expect(screen.queryByRole("status", { name: "trajectory viewer" })).toBeNull();
});

it("says a group is missing when the API answers 404, as it does for a group the caller may not read", async () => {
  launchSwitch(null);
  serve({});

  renderGroup();

  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("This trace group was not found.");
  expect(within(alert).queryByRole("button", { name: "Retry" })).toBeNull();
});

it.each(["legacy 404", "empty 204"])("says traces are not open when the plugin is absent (%s)", async (response) => {
  const read = vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions");
  if (response === "legacy 404") read.mockRejectedValue(new DatasetRequestError("unknown_plugin", 404));
  else read.mockResolvedValue(null);
  const request = serve({ "/trace-groups/g-1": () => group("ready", []) });

  renderGroup();

  expect(await screen.findByRole("alert")).toHaveTextContent("Agent traces are not open to your account.");
  expect(screen.queryByText("Loading trace group…")).toBeNull();
  expect(request).not.toHaveBeenCalled();
});

it.each([
  ["saved nothing", false],
  ["saved a trace-to-skill conversation", true],
])("refuses the page, without reading the group, to a caller the switch keeps out who %s", async (_case, saved) => {
  launchSwitch("off", saved);
  const request = serve({ "/trace-groups/g-1": () => group("ready", []) });

  renderGroup();

  expect(await screen.findByRole("alert")).toHaveTextContent("Agent traces are not open to your account.");
  expect(request).not.toHaveBeenCalled();
});

it("keeps a group that fails for a reason other than 404 retryable, and Retry shows it once the read succeeds", async () => {
  launchSwitch(null);
  let down = true;
  vi.stubGlobal("fetch", vi.fn(async () => (down
    ? new Response(JSON.stringify({ detail: "upstream down" }), { status: 503 })
    : new Response(JSON.stringify(group("converting", [])), { status: 200 }))));

  renderGroup();

  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("Could not load this trace group.");
  const retry = within(alert).getByRole("button", { name: "Retry" });
  expect(retry).toHaveClass("button-secondary");
  down = false;
  await userEvent.click(retry);
  expect(await screen.findByRole("heading", { name: "Refactor session" })).toBeInTheDocument();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("lists every lane of a 2,000-level subagent chain, each one level under the lane that started it", async () => {
  launchSwitch(null);
  let chain: TraceLane | null = null;
  for (let depth = 1999; depth >= 0; depth -= 1) {
    chain = lane(`l-${depth}`, { parent_lane_id: depth ? `l-${depth - 1}` : null, depth, children: chain ? [chain] : [] });
  }
  serve({ "/trace-groups/g-1": () => group("converting", [chain!]) });

  renderGroup();

  expect(await screen.findByRole("heading", { name: "Refactor session" })).toBeInTheDocument();
  const rows = screen.getByRole("navigation", { name: "Lanes" }).querySelectorAll("li");
  expect(rows).toHaveLength(2000);
  expect(rows[1999]).toHaveAttribute("aria-level", "2000");
});

it("plays the next group's lead lane, not the lane picked in the group before, when the page moves to it", async () => {
  launchSwitch(null);
  serve({
    "/trace-groups/g-1": () => group("ready", [lane("l-1", { children: [lane("l-2", { parent_lane_id: "l-1", agent_id: "explorer", depth: 1 })] })]),
    "/trace-groups/g-2": () => ({ ...group("ready", [lane("l-9", { group_id: "g-2" })]), group_id: "g-2", label: "Second session" }),
    "/trace-lanes/l-1/display": () => display("lead-session", 1),
    "/trace-lanes/l-2/display": () => display("explorer-session", 2),
    "/trace-lanes/l-9/display": () => display("second-lead-session", 3),
  });
  const { Wrapper } = liveWrapper();
  const { rerender } = render(<TraceGroupView groupId="g-1" />, { wrapper: Wrapper });
  await userEvent.click(await screen.findByRole("button", { name: /^explorer/ }));
  await waitFor(() => expect(screen.getByRole("status", { name: "trajectory viewer" })).toHaveTextContent("explorer-session: 2 steps"));

  rerender(<TraceGroupView groupId="g-2" />);

  expect(await screen.findByRole("heading", { name: "Second session" })).toBeInTheDocument();
  await waitFor(() => expect(screen.getByRole("status", { name: "trajectory viewer" })).toHaveTextContent("second-lead-session: 3 steps"));
  expect(screen.getByRole("button", { name: /^Lead/ })).toHaveAttribute("aria-pressed", "true");
});

it.each([503, 429])("keeps a lane whose display read fails with %i retryable, and Retry plays it once the read succeeds", async (code) => {
  launchSwitch(null);
  let down = true;
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (!String(url).includes("/trace-lanes/")) return new Response(JSON.stringify(group("ready", [lane("l-1")])), { status: 200 });
    return down
      ? new Response(JSON.stringify({ detail: "upstream down" }), { status: code })
      : new Response(JSON.stringify(display("lead-session", 1)), { status: 200 });
  }));

  renderGroup();

  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("upstream down");
  down = false;
  await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("status", { name: "trajectory viewer" })).toHaveTextContent("lead-session: 1 steps");
  expect(screen.queryByRole("alert")).toBeNull();
});

it.each([
  [404, "Trace not found"],
  [413, "Trace display exceeds the playback limit"],
])("shows a lane whose display read the route refuses with %i as final, with no Retry", async (code, detail) => {
  launchSwitch(null);
  vi.stubGlobal("fetch", vi.fn(async (url: string) => (
    String(url).includes("/trace-lanes/")
      ? new Response(JSON.stringify({ detail }), { status: code })
      : new Response(JSON.stringify(group("ready", [lane("l-1")])), { status: 200 })
  )));

  renderGroup();

  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent(detail);
  expect(within(alert).queryByRole("button", { name: "Retry" })).toBeNull();
});

it("says the access check failed, without reading the group, when the launch switch cannot be read", async () => {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockRejectedValue(new DatasetRequestError("upstream down", 503));
  const request = serve({ "/trace-groups/g-1": () => group("ready", []) });

  renderGroup();

  expect(await screen.findByRole("alert")).toHaveTextContent("Could not check whether agent traces are open to your account.");
  expect(request).not.toHaveBeenCalled();
});

it.each([
  ["the launch switch", () => vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockReturnValue(new Promise(() => {}))],
  ["the group", () => { launchSwitch(null); vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(() => {}))); }],
])("says the page is loading while %s is being read", async (_read, pending) => {
  pending();

  renderGroup();

  expect(await screen.findByRole("status")).toHaveTextContent("Loading trace group…");
});

/** Load g-1 ready with lane l-1 playing, then answer the group's next read with *code*. */
async function reReadGroupAs(code: number) {
  launchSwitch(null);
  let answer = 200;
  vi.stubGlobal("fetch", vi.fn(async (url: string) => (
    String(url).includes("/trace-lanes/")
      ? new Response(JSON.stringify(display("lead-session", 1)), { status: 200 })
      : new Response(JSON.stringify(answer === 200 ? group("ready", [lane("l-1")]) : { detail: "down" }), { status: answer })
  )));
  renderGroup();
  expect(await screen.findByRole("status", { name: "trajectory viewer" })).toHaveTextContent("lead-session: 1 steps");
  await waitFor(() => expect(streamSubjects()).toContain(`trace_folder:${FOLDER_ID}`));
  await act(async () => {
    FakeSource.instances.at(-1)!.emit("ready");
    await new Promise((resolve) => setTimeout(resolve));
  });
  answer = code;
  act(() => FakeSource.instances.at(-1)!.changed([`trace_folder:${FOLDER_ID}`]));
  return () => { answer = 200; };
}

it("keeps the loaded group and its playing lane when a re-read fails, with Retry", async () => {
  const recover = await reReadGroupAs(503);

  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("Could not load this trace group.");
  expect(screen.getByRole("heading", { name: "Refactor session" })).toBeInTheDocument();
  expect(screen.getByRole("status", { name: "trajectory viewer" })).toHaveTextContent("lead-session: 1 steps");
  recover();
  await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
});

it("says the group is gone when a re-read answers 404, as it does once the group is deleted", async () => {
  await reReadGroupAs(404);

  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("This trace group was not found.");
  expect(within(alert).queryByRole("button", { name: "Retry" })).toBeNull();
  expect(screen.queryByRole("status", { name: "trajectory viewer" })).toBeNull();
});

it("says a group with no lanes has none, instead of an empty viewer", async () => {
  launchSwitch(null);
  serve({ "/trace-groups/g-1": () => ({ ...group("failed", []), failure: "no events in trace" }) });

  renderGroup();

  expect(await screen.findByText("no events in trace")).toBeInTheDocument();
  expect(screen.getByRole("status")).toHaveTextContent("This group has no lanes.");
});

it("says traces are not open when the switch keeps the caller out, even if their saved chats cannot be read", async () => {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "trace-to-skill", version: "0.1.0", targets: [], refusal: "off" });
  vi.spyOn(qaApi, "hasSavedConversations").mockRejectedValue(new DatasetRequestError("upstream down", 503));
  const request = serve({ "/trace-groups/g-1": () => group("ready", []) });

  renderGroup();

  expect(await screen.findByRole("alert")).toHaveTextContent("Agent traces are not open to your account.");
  expect(request).not.toHaveBeenCalled();
});
