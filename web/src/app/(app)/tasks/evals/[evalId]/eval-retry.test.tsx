import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";

import { EVAL, evalDocument, mapDocument, note } from "../eval-records.test-support";
import { EvalPageView } from "./eval-page";

const WF = "f0000000-0000-4000-8000-000000000001";
const KEY = "f0000000-0000-4000-8000-000000000002";
const USER = identityStore.PRESETS.contributor.userId;
const agent = { cli: "codex", model: "orders-model", effort: "high" };
const form = {
  parent: EVAL,
  round: "order-plan",
  mapped: {
    repository: "example/orders", folder: "plugins", commit: "a".repeat(40), must_do: "", scenarios: "",
    success_criteria: "", network: null, mcps: [], use_refinement_rubric: false, members: ["lead"],
    runs: ["shop/run-1"], team_timeout_seconds: 75,
  },
  roles: { builder: agent, solver: agent, judge: agent },
  gates: { lint: true, check: false, analyze: false },
  fields: [
    { name: "repair_rounds", label: "Repair rounds per task", type: "number", minimum: 0, default: 2, help: "", choices: null },
    { name: "image_timeout_minutes", label: "Build each image", type: "number", minimum: 1, default: 9, help: "", choices: null },
    { name: "max_tasks", label: "Tasks per source", type: "number", minimum: 1, maximum: 10, default: null, help: "", choices: null },
  ],
  time_limits_help: "In minutes.",
  actions: [{ id: "start", enabled: true, label: "Retry build", why_not: null, input: [] }],
  refused: null,
};

/** A team build with one optional credential and a child created on the first press. */
function app(status = "failed") {
  const state = {
    parent: evalDocument({ status, actions: [] }),
    offer: form as object,
    readStatus: 200,
    sent: [] as Record<string, unknown>[],
    lost: false,
    available: true,
  };
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith(`/evals/${EVAL}`)) return Response.json(state.parent);
    if (url.endsWith(`/evals/${EVAL}/map`)) return Response.json(mapDocument([]));
    if (url.endsWith(`/evals/${EVAL}/retry-form`)) {
      return Response.json({ format: 1, workflow_id: WF, lane: "shop", retry_form: state.offer }, { status: state.readStatus });
    }
    if (url.endsWith(`/workflows/${WF}/credentials?lane=shop`)) {
      const id = state.available ? KEY : WF;
      const credentials = [{ credential_id: id, label: "Work", kind: "api_key" }];
      return Response.json({ clis: [{ cli: "codex", credentials, default_id: id, default_problem: null }], choices: [] });
    }
    if (url.endsWith(`/evals/${EVAL}/retry`) && init?.method === "POST") {
      state.sent.push(JSON.parse(String(init.body)));
      if (state.lost) return Response.json({}, { status: 503 });
      return Response.json(evalDocument({ id: "eval-child", retry_of: EVAL }));
    }
    throw new Error(`Unexpected URL ${url}`);
  });
  return state;
}

/** Open the same eval in this tab with a fresh query cache. */
function open() {
  return render(<EvalPageView evalId={EVAL} />, { wrapper: liveWrapper().Wrapper });
}

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});
afterEach(() => {
  cleanup();
  window.sessionStorage.clear();
  vi.unstubAllGlobals();
});

it("keeps fixed settings and a tab's request across a lost answer, linking the child", async () => {
  const state = app();
  state.lost = true;
  const page = open();
  expect(page.container.firstElementChild).toHaveClass("h-full", "overflow-y-auto");
  const send = await screen.findByRole("button", { name: "Retry build" });
  expect(await screen.findByRole("region", { name: "Workflow map" })).toBeVisible();
  expect(screen.getByText(/runs on a new machine/)).toBeVisible();
  expect(screen.getAllByText(/orders-model/)).toHaveLength(3);
  expect(screen.getByText(/Lint on/)).toBeVisible();
  fireEvent.change(screen.getByLabelText("Builder sign-in or key"), { target: { value: KEY } });
  fireEvent.change(screen.getByLabelText("Build each image"), { target: { value: "" } });
  fireEvent.change(screen.getByLabelText("Repair rounds per task"), { target: { value: "0" } });
  fireEvent.click(send);
  expect(await screen.findByRole("alert")).toHaveTextContent(/already be under way/);
  expect(state.sent[0]).toEqual({
    id: expect.stringMatching(/^[a-f0-9-]{36}$/), roles: { builder: KEY }, image_timeout_minutes: null, repair_rounds: 0,
  });
  page.unmount();
  state.lost = false;
  open();
  expect(await screen.findByLabelText("Builder sign-in or key")).toHaveValue(KEY);
  fireEvent.click(screen.getByRole("button", { name: "Retry build" }));
  expect(await screen.findByRole("link", { name: "Open retry" })).toHaveAttribute("href", "/tasks/evals/eval-child");
  expect(state.sent[1]).toEqual(state.sent[0]);
});

it("withdraws a cancelled build's offer on a live refusal", async () => {
  const state = app("cancelled");
  open();
  await screen.findByRole("button", { name: "Retry build" });
  state.offer = { ...form, roles: null, mapped: null, gates: null, fields: [], actions: [], refused: note("Map the workflow again.") };
  act(() => emitChange([`refinement_evals:${USER}`]));
  expect(await screen.findByRole("alert")).toHaveTextContent("Map the workflow again.");
  expect(screen.queryByRole("button", { name: "Retry build" })).toBeNull();
});

it("keeps the eval readable when retry is unavailable and rechecks the offer on demand", async () => {
  const state = app();
  state.readStatus = 503;
  open();
  expect(await screen.findByRole("alert")).toHaveTextContent("Refinement is unavailable");
  expect(screen.getByRole("heading", { name: "Ticket triage" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Retry build" })).toBeNull();
  state.readStatus = 200;
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("button", { name: "Retry build" })).toBeEnabled();
  state.readStatus = 404;
  act(() => emitChange([`refinement_evals:${USER}`]));
  await waitFor(() => expect(screen.queryByRole("button", { name: "Retry build" })).toBeNull());
  expect(screen.queryByRole("alert")).toBeNull();
});

it("requires a replacement when a saved sign-in disappears", async () => {
  const state = app();
  const page = open();
  const builder = await screen.findByLabelText("Builder sign-in or key");
  fireEvent.change(builder, { target: { value: KEY } });
  page.unmount();
  state.available = false;
  open();
  expect(await screen.findByText("Choose an available sign-in or key.")).toBeVisible();
  expect(screen.getByRole("button", { name: "Retry build" })).toBeDisabled();
  fireEvent.change(screen.getByLabelText("Builder sign-in or key"), { target: { value: "" } });
  expect(screen.getByRole("button", { name: "Retry build" })).toBeEnabled();
});
