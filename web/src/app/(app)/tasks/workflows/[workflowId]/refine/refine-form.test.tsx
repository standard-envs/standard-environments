import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import * as tracesApi from "@/data/traces-client";
import * as runsApi from "@/data/workflow-runs-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, markReady } from "@/lib/live-events.test-support";

import { keepDraft, restoreDraft, untouched } from "./refine-draft";
import RefinePage from "./page";
import { RefineFormView } from "./refine-form";
import { CREDIT_REFUSAL, expectUsageAlert } from "@/components/credit-refusal.test-support";

// A build with the Usage section, as the hosted one has.
vi.mock("@/app/(app)/settings/settings-extensions", () => ({
  EXTRA_SETTINGS_SECTIONS: [{ id: "usage", label: "Usage", audience: "all" }],
}));

const push = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";
const AT = "2026-12-23T10:00:00Z";
const WORKFLOW_REPO = { full_name: "acme/workflow", folder: "checkout", linked_at: AT, source_id: "s1" };
const MAC_REPO = { full_name: "acme/mac", folder: "skills", linked_at: AT, source_id: "s2" };
type Link = Omit<typeof MAC_REPO, "source_id"> & { source_id: string | null };
type Links = { repository: Link | null; lane_repositories?: Record<string, Link> };

/** A finished run of *lane*, with the same name and folder in each lane. */
function run(lane: string): runsApi.WorkflowRun {
  return {
    run_id: `r-${lane}`, workflow_id: WF, lane, folder: "f-nightly", name: "nightly", source_url: null,
    started_at: AT, last_event_at: AT, ended_at: AT, session_count: 1, step_count: 1, total_tokens: 1, estimated_cost_usd: null,
  };
}

type Reply = { status: number; body: object } | Error | DOMException;

/** Mount the real form and folder reader over trace and service fixtures. */
function renderForm(answers: Reply[] = [], {
  links = { repository: null, lane_repositories: { mac: MAC_REPO } } as Links,
  runs = [run("mac")],
  page = <RefineFormView workflowId={WF} draftWorkflowId={WF} />,
} = {}) {
  const sent: Record<string, unknown>[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input), "http://fixture").pathname;
    if (path.toLowerCase().endsWith(`/trace-folders/${WF}`)) {
      const refinement = identityStore.getSnapshot().userId === USER
        ? links
        : { repository: null, lane_repositories: { mac: { ...MAC_REPO, source_id: null } } };
      return Response.json({ folder_id: WF, owner_id: USER, name: "shop", created_at: AT, groups: [], refinement });
    }
    if (init?.method !== "POST" || !path.endsWith(`/refinement/workflows/${WF}/refinements`)) {
      throw new Error(`Unexpected fixture request: ${path}`);
    }
    sent.push(JSON.parse(String(init?.body)) as Record<string, unknown>);
    const next = answers.shift()!;
    if (next instanceof Error || next instanceof DOMException) throw next;
    return Response.json(next.body, { status: next.status });
  }));
  const readRuns = vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue(runs);
  const { client, Wrapper } = liveWrapper();
  render(page, { wrapper: Wrapper });
  return { client, readRuns, sent };
}

/** Choose the exact lane's finished run in the real form. */
async function pickLane(lane: string) {
  await screen.findByRole("option", { name: new RegExp(`^${lane} · nightly`) });
  await userEvent.selectOptions(screen.getByLabelText("Run"), JSON.stringify([lane, "f-nightly"]));
}

/** Type *text* into the field labelled *name*. */
const type = (name: string, text: string) => fireEvent.change(screen.getByLabelText(name), { target: { value: text } });

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "", version: "", targets: [], refusal: null });
  push.mockClear();
});

afterEach(() => {
  cleanup();
  window.sessionStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("refreshes the picker on an uppercase workflow link and keeps its existing draft", async () => {
  const workflowId = WF.toUpperCase();
  const kept = keepDraft(USER, workflowId, { ...untouched(), goal: "Prior draft" });
  const page = await RefinePage({ params: Promise.resolve({ workflowId }) });
  const { client, readRuns } = renderForm([], { page });
  expect(await screen.findByLabelText("Goal")).toHaveValue("Prior draft");
  await screen.findByRole("option", { name: /nightly/ });
  await act(async () => markReady(["gateway_calls:" + USER, "trace_folder:" + WF]));
  await waitFor(() => expect(client.isFetching()).toBe(0));

  const before = readRuns.mock.calls.length;
  const next = { ...run("mac"), folder: "Named%2FRun", name: "New run" };
  readRuns.mockResolvedValue([next]);
  await act(async () => emitChange(["trace_folder:f0000000-0000-4000-8000-000000000099"]));
  expect(readRuns).toHaveBeenCalledTimes(before);
  await act(async () => emitChange(["trace_folder:" + WF]));
  expect(readRuns).toHaveBeenCalledTimes(before + 1);
  expect(readRuns).toHaveBeenLastCalledWith(WF, undefined, expect.any(AbortSignal));
  expect(await screen.findByRole("option", { name: /New run/ })).toHaveValue(JSON.stringify(["mac", next.folder]));
  type("Goal", "Edited draft");
  expect(restoreDraft(USER, workflowId)).toMatchObject({ id: kept.id, goal: "Edited draft" });
});

it("keeps Start off until there is a run, and a goal or what went wrong", async () => {
  renderForm();
  const start = await screen.findByRole("button", { name: "Start" });
  expect(screen.getByText("Say what went wrong, or give a goal.")).toBeVisible();
  type("Goal", "Faster reviews");
  expect(start).toBeDisabled();
  await userEvent.selectOptions(await screen.findByLabelText("Run"), await screen.findByRole("option", { name: /nightly/ }));
  expect(start).toBeEnabled();
});

it.each([undefined, {}])("uses the workflow link when lane links are %j", async (lane_repositories) => {
  const { sent } = renderForm([{ status: 200, body: {} }], { links: { repository: WORKFLOW_REPO, lane_repositories } });
  await pickLane("mac");
  type("Goal", "Faster reviews");
  expect(screen.getByText("acme/workflow · checkout")).toBeVisible();
  const start = screen.getByRole("button", { name: "Start" });
  expect(start).toBeEnabled();
  await userEvent.click(start);
  await waitFor(() => expect(sent).toMatchObject([{ lane: "mac", run: "f-nightly", goal: "Faster reviews" }]));
});

it("switches between identically named runs by exact lane, including object property names", async () => {
  renderForm([], {
    links: { repository: null, lane_repositories: { mac: MAC_REPO, ["__proto__"]: { ...MAC_REPO, full_name: "acme/special", folder: "" } } },
    runs: [run("mac"), run("Mac"), run("__proto__")],
  });
  await pickLane("mac");
  type("Goal", "Faster reviews");
  const start = screen.getByRole("button", { name: "Start" });
  expect(start).toBeEnabled();
  expect(screen.getByText("acme/mac · skills")).toBeVisible();

  await pickLane("Mac");
  expect(start).toBeDisabled();
  expect(screen.getByText("None linked")).toBeVisible();

  await pickLane("__proto__");
  expect(start).toBeEnabled();
  expect(screen.getByText("acme/special · whole repository")).toBeVisible();
});

it("checks an off-page saved selection against refreshed links and isolates the shared viewer's query", async () => {
  const saved = { ...untouched(), run: { lane: "mac", folder: "off-page", name: "Older run" }, goal: "Retained" };
  keepDraft(USER, WF, saved);
  const links: Links = { repository: WORKFLOW_REPO, lane_repositories: { mac: MAC_REPO } };
  const { client, sent } = renderForm([], { links, runs: [] });
  const start = await screen.findByRole("button", { name: "Start" });
  expect(screen.getByLabelText("Run")).toHaveValue(JSON.stringify(["mac", "off-page"]));
  expect(start).toBeEnabled();

  links.lane_repositories = {};
  await act(async () => { await client.invalidateQueries({ queryKey: tracesApi.traceKeys.folder(USER, WF) }); });
  expect(await screen.findByText("acme/workflow · checkout")).toBeVisible();
  expect(start).toBeEnabled();
  links.repository = null;
  await act(async () => { await client.invalidateQueries({ queryKey: tracesApi.traceKeys.folder(USER, WF) }); });
  expect(await screen.findByText("None linked")).toBeVisible();
  expect(start).toBeDisabled();
  expect(screen.getByLabelText("Goal")).toHaveValue("Retained");
  expect(restoreDraft(USER, WF)).toEqual(saved);

  const reader = { ...identityStore.PRESETS.contributor, userId: "shared-viewer" };
  act(() => identityStore.setIdentity(reader));
  expect(await screen.findByText("Only the workflow's owner can start a refinement.")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Start" })).toBeNull();
  const mine = client.getQueryData<tracesApi.TraceFolderDetail>(tracesApi.traceKeys.folder(USER, WF));
  const theirs = client.getQueryData<tracesApi.TraceFolderDetail>(tracesApi.traceKeys.folder(reader.userId, WF));
  expect(tracesApi.repositoryForLane(mine?.refinement, "mac")).toBeNull();
  expect(tracesApi.repositoryForLane(theirs?.refinement, "mac")?.source_id).toBeNull();
  expect(sent).toEqual([]);
});

it("sends the run and the words, keeps both on a refusal, and renews the id once taken", async () => {
  const { sent } = renderForm([
    { status: 409, body: { detail: "an earlier refinement is not merged" } },
    { status: 200, body: {} },
  ]);
  await userEvent.selectOptions(await screen.findByLabelText("Run"), await screen.findByRole("option", { name: /nightly/ }));
  type("What went wrong", "Reviews come too late\n");
  const start = screen.getByRole("button", { name: "Start" });
  await userEvent.click(start);

  expect(await screen.findByRole("alert")).toHaveTextContent("An earlier refinement is not merged");
  expect(screen.getByLabelText("What went wrong")).toHaveValue("Reviews come too late\n");
  await userEvent.click(start);
  await waitFor(() => expect(push).toHaveBeenCalledWith(`/tasks/workflows/${WF}`));

  const [first, again] = sent;
  expect(first).toEqual({ id: first?.id, lane: "mac", run: "f-nightly", goal: "", wrong: "Reviews come too late\n", notes: "" });
  expect(again).toEqual(first);
  const kept = restoreDraft(USER, WF);
  expect([kept.id === first?.id, kept.wrong]).toEqual([false, "Reviews come too late\n"]);
});

it("takes one start until the next page is there, and another after Back", async () => {
  const { sent } = renderForm([{ status: 200, body: {} }, { status: 200, body: {} }]);
  await userEvent.selectOptions(await screen.findByLabelText("Run"), await screen.findByRole("option", { name: /nightly/ }));
  type("Goal", "Faster reviews");
  await userEvent.click(screen.getByRole("button", { name: "Start" }));
  await waitFor(() => expect(push).toHaveBeenCalled());

  const button = await screen.findByRole("button", { name: "Starting…" });
  expect(button).toBeDisabled();
  await act(async () => { fireEvent.submit(button.closest("form")!); });
  expect(sent).toHaveLength(1);

  cleanup();
  renderForm();
  expect(await screen.findByRole("button", { name: "Start" })).toBeEnabled();
  expect(screen.getByLabelText("Goal")).toHaveValue("Faster reviews");
});

it("recovers sequentially from lost reply to relink, same-id 409 retries, fresh copy, and separate Start", async () => {
  const links: Links = { repository: null, lane_repositories: { mac: MAC_REPO } };
  const { client, sent } = renderForm([
    new TypeError("network down"),
    { status: 409, body: { detail: "conflit-depot-42" } },
    { status: 409, body: { detail: "conflit-depot-42" } },
    { status: 200, body: {} },
  ], { links });
  await pickLane("mac");
  type("What went wrong", "Late review");
  type("Goal", "Faster reviews");
  type("Notes", "Keep thread");
  const firstId = restoreDraft(USER, WF).id;
  const start = screen.getByRole("button", { name: "Start" });

  await userEvent.click(start);
  expect(await screen.findByRole("alert")).toHaveTextContent("Refinement is unavailable. Try again later.");
  expect(screen.queryByRole("button", { name: "Start again" })).toBeNull();
  expect(restoreDraft(USER, WF).id).toBe(firstId);

  links.lane_repositories = { mac: { ...MAC_REPO, full_name: "acme/mac-v2", folder: "updated" } };
  await act(async () => { await client.invalidateQueries({ queryKey: tracesApi.traceKeys.folder(USER, WF) }); });
  expect(await screen.findByText("acme/mac-v2 · updated")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Start again" })).toBeNull();
  expect(restoreDraft(USER, WF).id).toBe(firstId);

  await userEvent.click(start);
  expect(await screen.findByRole("alert")).toHaveTextContent("Conflit-depot-42");
  expect(screen.getByRole("button", { name: "Start again" })).toBeVisible();
  await userEvent.click(start);
  await waitFor(() => expect(sent).toHaveLength(3));
  expect(sent.map((item) => item.id)).toEqual([firstId, firstId, firstId]);

  await userEvent.click(screen.getByRole("button", { name: "Start again" }));
  expect(sent).toHaveLength(3);
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByRole("button", { name: "Start again" })).toBeNull();
  const fresh = restoreDraft(USER, WF);
  expect(fresh.id).not.toBe(firstId);
  expect(fresh).toMatchObject({ run: { lane: "mac", folder: "f-nightly", name: "nightly" }, wrong: "Late review", goal: "Faster reviews", notes: "Keep thread" });
  expect(screen.getByText("acme/mac-v2 · updated")).toBeVisible();

  await userEvent.click(start);
  await waitFor(() => expect(push).toHaveBeenCalledWith(`/tasks/workflows/${WF}`));
  expect(sent).toHaveLength(4);
  expect(sent[3]).toEqual({ id: fresh.id, lane: "mac", run: "f-nightly", wrong: "Late review", goal: "Faster reviews", notes: "Keep thread" });
  expect(restoreDraft(USER, WF).id).not.toBe(fresh.id);
});

it.each([
  ["lost reply", new TypeError("network down"), "Refinement is unavailable. Try again later."],
  ["timeout", new DOMException("Timed out", "TimeoutError"), "Refinement is unavailable. Try again later."],
  ["500", { status: 500, body: { detail: "boom" } }, "Refinement is unavailable. Try again later."],
  ["502", { status: 502, body: { detail: "bad gateway" } }, "Refinement is unavailable. Try again later."],
  ["503", { status: 503, body: { detail: "Refinement is unavailable. Try again later." } }, "Refinement is unavailable. Try again later."],
  ["422", { status: 422, body: { detail: "invalid field" } }, "Invalid field"],
  ["404", { status: 404, body: { detail: "missing" } }, "This run was not found."],
] as [string, Reply, string][])("does not offer Start again after %s", async (_label, reply, expected) => {
  const { sent } = renderForm([reply]);
  await pickLane("mac");
  type("Goal", "Faster reviews");
  const firstId = restoreDraft(USER, WF).id;

  await userEvent.click(screen.getByRole("button", { name: "Start" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(expected);
  expect(screen.queryByRole("button", { name: "Start again" })).toBeNull();
  expect(restoreDraft(USER, WF).id).toBe(firstId);
  expect(sent).toHaveLength(1);
});

it("treats a 200 response carrying plan_at_work as accepted rather than a 409 conflict", async () => {
  const { sent } = renderForm([{
    status: 200,
    body: { refinements: [{ id: "r1", status: "not_started", waiting: { code: "plan_at_work", summary: "Another plan is being made from this run." } }] },
  }]);
  await pickLane("mac");
  type("Goal", "Faster reviews");
  const firstId = restoreDraft(USER, WF).id;

  await userEvent.click(screen.getByRole("button", { name: "Start" }));
  await waitFor(() => expect(push).toHaveBeenCalledWith(`/tasks/workflows/${WF}`));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByRole("button", { name: "Start again" })).toBeNull();
  expect(sent[0]?.id).toBe(firstId);
  expect(restoreDraft(USER, WF).id).not.toBe(firstId);
});

it("allows Start again after a 409 when clearing the only link leaves no target", async () => {
  const links: Links = { repository: null, lane_repositories: { mac: MAC_REPO } };
  const { client, sent } = renderForm([{ status: 409, body: { detail: "different repository" } }], { links });
  await pickLane("mac");
  type("Goal", "Faster reviews");
  const firstId = restoreDraft(USER, WF).id;
  const start = screen.getByRole("button", { name: "Start" });

  await userEvent.click(start);
  expect(await screen.findByRole("alert")).toHaveTextContent("Different repository");

  links.lane_repositories = {};
  await act(async () => { await client.invalidateQueries({ queryKey: tracesApi.traceKeys.folder(USER, WF) }); });
  expect(await screen.findByText("None linked")).toBeVisible();
  expect(screen.getByText("Link a repository to the workflow or this lane first.")).toBeVisible();
  expect(screen.queryByText(/acme\/workflow/)).toBeNull();
  expect(start).toBeDisabled();

  await userEvent.click(screen.getByRole("button", { name: "Start again" }));
  expect(sent).toHaveLength(1);
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByRole("button", { name: "Start again" })).toBeNull();
  expect(restoreDraft(USER, WF).id).not.toBe(firstId);
  expect(restoreDraft(USER, WF).goal).toBe("Faster reviews");
  expect(start).toBeDisabled();
  await act(async () => { fireEvent.submit(start.closest("form")!); });
  expect(sent).toHaveLength(1);
});

it("replaces an inherited draft id and keeps edits made after the 409", async () => {
  keepDraft(USER, WF, { ...untouched(), id: "inherited-id", run: { lane: "mac", folder: "f-nightly", name: "nightly" }, goal: "Old goal" });
  const { sent } = renderForm([
    { status: 409, body: { detail: "conflict" } },
    { status: 200, body: {} },
  ]);
  const start = await screen.findByRole("button", { name: "Start" });
  await userEvent.click(start);
  expect(await screen.findByRole("alert")).toHaveTextContent("Conflict");

  type("Goal", "Edited after 409");
  await userEvent.click(screen.getByRole("button", { name: "Start again" }));
  expect(sent).toHaveLength(1);
  const fresh = restoreDraft(USER, WF);
  expect(fresh.id).not.toBe("inherited-id");
  expect(fresh.goal).toBe("Edited after 409");

  await userEvent.click(start);
  await waitFor(() => expect(sent).toHaveLength(2));
  expect(sent[0]?.id).toBe("inherited-id");
  expect(sent[1]).toMatchObject({ id: fresh.id, goal: "Edited after 409" });
});

it("updates the open form id even when sessionStorage refuses writes", async () => {
  keepDraft(USER, WF, { ...untouched(), id: "stale-id", run: { lane: "mac", folder: "f-nightly", name: "nightly" }, goal: "Keep me" });
  const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("quota"); });
  const { sent } = renderForm([
    { status: 409, body: { detail: "conflict" } },
    { status: 200, body: {} },
  ]);
  const start = await screen.findByRole("button", { name: "Start" });
  await userEvent.click(start);
  expect(await screen.findByRole("alert")).toHaveTextContent("Conflict");

  await userEvent.click(screen.getByRole("button", { name: "Start again" }));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(setItem).toHaveBeenCalled();

  await userEvent.click(start);
  await waitFor(() => expect(sent).toHaveLength(2));
  expect(sent[0]?.id).toBe("stale-id");
  expect(sent[1]?.id).not.toBe("stale-id");
  expect(sent[1]?.goal).toBe("Keep me");
});

it("renders WorkflowCrumbs in the header", async () => {
  renderForm();
  await screen.findByRole("button", { name: "Start" });
  const crumbs = within(screen.getByRole("navigation", { name: "Where you are" }));
  expect(crumbs.getByRole("link", { name: "Workflows" })).toHaveAttribute("href", "/tasks?section=workflows");
  expect(crumbs.getByRole("link", { name: "shop" })).toHaveAttribute("href", `/tasks/workflows/${WF}`);
});

it("shows example placeholders and keeps the untouched validation hint muted until interaction", async () => {
  renderForm();
  await screen.findByRole("button", { name: "Start" });
  expect(screen.getByLabelText("What went wrong")).toHaveAttribute(
    "placeholder",
    "the lead gave lanes tasks that were too hard; lanes stopped without reporting back",
  );
  expect(screen.getByLabelText("Goal")).toHaveAttribute("placeholder", "refine the plugin from this run's failures");
  expect(screen.getByLabelText("Notes")).toHaveAttribute("placeholder", "Optional context or constraints");
  const hint = screen.getByText("Say what went wrong, or give a goal.");
  expect(hint).toHaveClass("text-muted");
  expect(hint).not.toHaveClass("text-warn");

  type("Goal", "Faster reviews");
  expect(screen.queryByText("Say what went wrong, or give a goal.")).toBeNull();
  type("Goal", "");
  const warned = screen.getByText("Say what went wrong, or give a goal.");
  expect(warned).toHaveClass("text-warn");
});

it("clears the run, text, error, and draft id on Start over without sending a request", async () => {
  const { sent } = renderForm([{ status: 409, body: { detail: "conflict" } }]);
  await pickLane("mac");
  type("What went wrong", "Late review");
  type("Goal", "Faster reviews");
  type("Notes", "Keep thread");
  const firstId = restoreDraft(USER, WF).id;

  await userEvent.click(screen.getByRole("button", { name: "Start" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Conflict");
  expect(screen.getByRole("button", { name: "Start again" })).toBeVisible();

  await userEvent.click(screen.getByRole("button", { name: "Start over" }));
  expect(sent).toHaveLength(1);
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByRole("button", { name: "Start again" })).toBeNull();
  expect(screen.getByLabelText("Run")).toHaveValue("");
  expect(screen.getByLabelText("What went wrong")).toHaveValue("");
  expect(screen.getByLabelText("Goal")).toHaveValue("");
  expect(screen.getByLabelText("Notes")).toHaveValue("");
  expect(screen.getByText("Say what went wrong, or give a goal.")).toHaveClass("text-muted");
  expect(screen.getByRole("button", { name: "Start" })).toBeDisabled();
  const fresh = restoreDraft(USER, WF);
  expect(fresh.id).not.toBe(firstId);
  expect(fresh).toMatchObject({ run: null, wrong: "", goal: "", notes: "" });
});

it("disables Start over while a start is pending and after it succeeds", async () => {
  renderForm([{ status: 200, body: {} }]);
  await pickLane("mac");
  type("Goal", "Faster reviews");
  await userEvent.click(screen.getByRole("button", { name: "Start" }));
  await waitFor(() => expect(push).toHaveBeenCalledWith(`/tasks/workflows/${WF}`));
  expect(screen.getByRole("button", { name: "Start over" })).toBeDisabled();
});

it("links a start refused for spent credit to the balance", async () => {
  renderForm([{ status: 402, body: { detail: CREDIT_REFUSAL } }]);
  await pickLane("mac");
  type("What went wrong", "Reviews come too late");
  await userEvent.click(screen.getByRole("button", { name: "Start" }));
  await expectUsageAlert();
});
