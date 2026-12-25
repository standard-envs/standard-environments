import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import * as tracesApi from "@/data/traces-client";
import * as runsApi from "@/data/workflow-runs-client";
import * as identityStore from "@/lib/identity-store";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";

import { restoreDraft } from "./refine-draft";
import { RefineFormView } from "./refine-form";

const push = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";
const AT = "2026-12-23T10:00:00Z";

/** Mount the owner's form over one finished run; *answers* are what each Start gets. */
function renderForm(answers: { status: number; body: object }[] = []) {
  const sent: Record<string, unknown>[] = [];
  vi.stubGlobal("fetch", vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
    sent.push(JSON.parse(String(init?.body)) as Record<string, unknown>);
    const { status, body } = answers.shift()!;
    return new Response(JSON.stringify(body), { status });
  }));
  const repository = { full_name: "acme/shop", folder: "checkout", linked_at: AT, source_id: "s1" };
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
    folder_id: WF, owner_id: USER, name: "shop", created_at: AT, groups: [], refinement: { repository },
  });
  vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([{
    run_id: "r1", workflow_id: WF, lane: "mac", folder: "f-nightly", name: "nightly", source_url: null,
    started_at: AT, last_event_at: AT, ended_at: AT, session_count: 1, step_count: 1, total_tokens: 1, estimated_cost_usd: null,
  }]);
  const { Wrapper } = liveWrapper();
  render(<RefineFormView workflowId={WF} />, { wrapper: Wrapper });
  return sent;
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

it("sends the run and the words, keeps both on a refusal, and renews the id once taken", async () => {
  const sent = renderForm([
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
  const sent = renderForm([{ status: 200, body: {} }, { status: 200, body: {} }]);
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
