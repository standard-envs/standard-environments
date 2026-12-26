import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import * as tracesApi from "@/data/traces-client";
import * as runsApi from "@/data/workflow-runs-client";
import * as identityStore from "@/lib/identity-store";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";

import { keepDraft, restoreDraft, untouched } from "./refine-draft";
import { RefineFormView } from "./refine-form";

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

/** Mount the real form and folder reader over trace and service fixtures. */
function renderForm(answers: { status: number; body: object }[] = [], {
  links = { repository: null, lane_repositories: { mac: MAC_REPO } } as Links,
  runs = [run("mac")],
} = {}) {
  const sent: Record<string, unknown>[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input), "http://fixture").pathname;
    if (path.endsWith(`/trace-folders/${WF}`)) {
      const refinement = identityStore.getSnapshot().userId === USER
        ? links
        : { repository: null, lane_repositories: { mac: { ...MAC_REPO, source_id: null } } };
      return Response.json({ folder_id: WF, owner_id: USER, name: "shop", created_at: AT, groups: [], refinement });
    }
    if (init?.method !== "POST" || !path.endsWith(`/refinement/workflows/${WF}/refinements`)) {
      throw new Error(`Unexpected fixture request: ${path}`);
    }
    sent.push(JSON.parse(String(init?.body)) as Record<string, unknown>);
    const { status, body } = answers.shift()!;
    return Response.json(body, { status });
  }));
  vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue(runs);
  const { client, Wrapper } = liveWrapper();
  render(<RefineFormView workflowId={WF} />, { wrapper: Wrapper });
  return { client, sent };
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

it("keeps Start off until there is a run, and a goal or what went wrong", async () => {
  renderForm();
  const start = await screen.findByRole("button", { name: "Start" });
  expect(screen.getByText("Say what went wrong, or give a goal.")).toBeVisible();
  type("Goal", "Faster reviews");
  expect(start).toBeDisabled();
  await userEvent.selectOptions(await screen.findByLabelText("Run"), await screen.findByRole("option", { name: /nightly/ }));
  expect(start).toBeEnabled();
});

it.each([undefined, {}])("does not use a workflow-only link when lane links are %j", async (lane_repositories) => {
  const { sent } = renderForm([], { links: { repository: WORKFLOW_REPO, lane_repositories } });
  await pickLane("mac");
  type("Goal", "Faster reviews");

  const start = screen.getByRole("button", { name: "Start" });
  expect(start).toBeDisabled();
  expect(screen.getByText("None linked")).toBeVisible();
  expect(screen.getByText("Link a repository to this lane first.")).toBeVisible();
  expect(screen.queryByText(/acme\/workflow/)).toBeNull();
  await act(async () => { fireEvent.submit(start.closest("form")!); });
  expect(sent).toEqual([]);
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
  expect(start).toBeDisabled();
  expect(screen.getByText("None linked")).toBeVisible();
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
