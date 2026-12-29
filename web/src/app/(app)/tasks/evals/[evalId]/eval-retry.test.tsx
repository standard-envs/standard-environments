import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";

import { EVAL, evalDocument, mapDocument, note } from "../eval-records.test-support";
import { EvalPageView } from "./eval-page";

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
  roles: { builder: agent, solver: agent, judge: { ...agent, cli: "claude-code" } },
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
const expired = { ...form, roles: null, mapped: null, gates: null, fields: [], actions: [], refused: note("Map the workflow again.") };

/** The eval page with a retry offer and a child on success. */
function app(status = "failed") {
  const state = {
    parent: evalDocument({ status, actions: [] }),
    offer: form as object,
    requestedRetryForm: false,
    readStatus: 200,
    sent: [] as Record<string, unknown>[],
    postStatus: 200 as number | "dropped",
  };
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith(`/evals/${EVAL}`)) return Response.json(state.parent);
    if (url.endsWith(`/evals/${EVAL}/map`)) return Response.json(mapDocument([]));
    if (url.endsWith(`/evals/${EVAL}/retry-form`)) {
      state.requestedRetryForm = true;
      return Response.json({ format: 1, retry_form: state.offer }, { status: state.readStatus });
    }
    if (url.endsWith(`/evals/${EVAL}/retry`) && init?.method === "POST") {
      state.sent.push(JSON.parse(String(init.body)));
      if (state.postStatus === "dropped") throw new TypeError("Failed to fetch");
      if (state.postStatus === 503) return Response.json({}, { status: 503 });
      if (state.postStatus === 409) return Response.json({ detail: "Build unavailable." }, { status: 409 });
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

it.each([
  ["a failed map", { status: "failed", map_only: true }],
  ["a failed single-agent eval", { status: "failed", type: "single" }],
  ["a running team build", { status: "running" }],
  ["a completed team build", { status: "done" }],
] as const)("does not request or show a retry for %s", async (_, record) => {
  const state = app();
  state.parent = evalDocument({ ...record, actions: [] });
  open();
  await screen.findByRole("heading", { name: "Ticket triage" });
  expect(state.requestedRetryForm).toBe(false);
  expect(screen.queryByRole("region", { name: "Retry team build" })).toBeNull();
});

it.each([503, "dropped"] as const)("recovers the same request after a %s response and reload, linking the child", async (status) => {
  const state = app();
  state.postStatus = status;
  const page = open();
  expect(page.container.firstElementChild).toHaveClass("h-full", "overflow-y-auto");
  const send = await screen.findByRole("button", { name: "Retry build" });
  expect(await screen.findByRole("region", { name: "Workflow map" })).toBeVisible();
  expect(screen.getByText(/runs on a new machine/)).toBeVisible();
  expect(screen.getAllByText(/orders-model/)).toHaveLength(3);
  expect(screen.getByText(/Lint on/)).toBeVisible();
  expect(screen.queryByRole("combobox")).toBeNull();
  fireEvent.change(screen.getByLabelText("Build each image"), { target: { value: "" } });
  fireEvent.change(screen.getByLabelText("Repair rounds per task"), { target: { value: "0" } });
  fireEvent.click(send);
  expect(await screen.findByRole("alert")).toHaveTextContent(/already be under way/);
  expect(state.sent[0]).toEqual({
    id: expect.stringMatching(/^[a-f0-9-]{36}$/), image_timeout_minutes: null, repair_rounds: 0,
  });
  page.unmount();
  state.postStatus = 200;
  open();
  const recover = await screen.findByRole("button", { name: "Recover retry" });
  expect(screen.queryByLabelText("Repair rounds per task")).toBeNull();
  expect(screen.queryByRole("button", { name: "Retry build" })).toBeNull();
  expect(screen.getByText(/runs on a new machine/)).toBeVisible();
  fireEvent.click(recover);
  expect(await screen.findByRole("link", { name: "Open retry" })).toHaveAttribute("href", "/tasks/evals/eval-child");
  expect(state.sent[1]).toEqual(state.sent[0]);
});

it("preserves the original settings through a rejected recovery and subsequent map expiry", async () => {
  const state = app();
  state.postStatus = 503;
  const page = open();
  await screen.findByRole("button", { name: "Retry build" });
  fireEvent.change(screen.getByLabelText("Build each image"), { target: { value: "" } });
  fireEvent.change(screen.getByLabelText("Repair rounds per task"), { target: { value: "0" } });
  fireEvent.click(screen.getByRole("button", { name: "Retry build" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(/already be under way/);
  state.postStatus = 409;
  fireEvent.click(screen.getByRole("button", { name: "Recover retry" }));
  expect(await screen.findByText("Build unavailable.")).toBeVisible();
  expect(state.sent[1]).toEqual(state.sent[0]);
  page.unmount();

  state.postStatus = 200;
  state.offer = expired;
  const reopened = open();
  expect(await screen.findByRole("alert")).toHaveTextContent("Map the workflow again.");
  expect(screen.queryByRole("button", { name: "Retry build" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Start over" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Recover retry" }));
  expect(await screen.findByRole("link", { name: "Open retry" })).toHaveAttribute("href", "/tasks/evals/eval-child");
  expect(state.sent[2]).toEqual({
    id: state.sent[0].id, image_timeout_minutes: null, repair_rounds: 0,
  });
  reopened.unmount();
  open();
  expect(await screen.findByRole("alert")).toHaveTextContent("Map the workflow again.");
  expect(screen.queryByRole("button", { name: "Recover retry" })).toBeNull();
});

it("opens a separate draft for changed limits without launching another build on Start over", async () => {
  const state = app();
  state.postStatus = 503;
  const page = open();
  await screen.findByRole("button", { name: "Retry build" });
  fireEvent.change(screen.getByLabelText("Repair rounds per task"), { target: { value: "0" } });
  fireEvent.click(screen.getByRole("button", { name: "Retry build" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(/already be under way/);
  expect(screen.queryByRole("button", { name: "Retry build" })).toBeNull();
  page.unmount();

  state.postStatus = 200;
  open();
  fireEvent.click(await screen.findByRole("button", { name: "Start over" }));
  expect(await screen.findByLabelText("Repair rounds per task")).toHaveValue(0);
  expect(screen.queryByRole("button", { name: "Recover retry" })).toBeNull();
  expect(state.sent).toHaveLength(1);
  fireEvent.change(screen.getByLabelText("Repair rounds per task"), { target: { value: "3" } });
  fireEvent.click(screen.getByRole("button", { name: "Retry build" }));
  expect(await screen.findByRole("link", { name: "Open retry" })).toBeVisible();
  expect(state.sent[1]).toEqual({
    id: expect.stringMatching(/^[a-f0-9-]{36}$/), repair_rounds: 3,
  });
  expect(state.sent[1].id).not.toEqual(state.sent[0].id);
});

it("does not offer recovery for a rejected retry after the map expires", async () => {
  const state = app();
  state.postStatus = 409;
  const page = open();
  fireEvent.click(await screen.findByRole("button", { name: "Retry build" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Build unavailable.");
  page.unmount();
  state.offer = expired;
  open();
  expect(await screen.findByRole("alert")).toHaveTextContent("Map the workflow again.");
  expect(screen.queryByRole("button", { name: "Recover retry" })).toBeNull();
});

it("withdraws a cancelled build's offer on a live refusal", async () => {
  const state = app("cancelled");
  open();
  await screen.findByRole("button", { name: "Retry build" });
  fireEvent.change(screen.getByLabelText("Repair rounds per task"), { target: { value: "1" } });
  state.offer = expired;
  act(() => emitChange([`refinement_evals:${USER}`]));
  expect(await screen.findByRole("alert")).toHaveTextContent("Map the workflow again.");
  expect(screen.queryByRole("button", { name: "Retry build" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Recover retry" })).toBeNull();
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
