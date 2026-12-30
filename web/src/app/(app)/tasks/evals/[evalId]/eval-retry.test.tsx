import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";
import { createQueryClient } from "@/lib/query-client";

import { EVAL, evalDocument, mapDocument, note } from "../eval-records.test-support";
import { EvalPageView } from "./eval-page";

const USER = identityStore.PRESETS.contributor.userId;
const workflow = "38c95d32-b5a9-4927-a0bc-ab022059b126";
const first = { credential_id: "dda3ea38-b89d-4c55-8e19-abc04c47e943", label: "Main", kind: "oauth_subscription", provider: "openai" };
const second = { ...first, credential_id: "7ea3214a-d3d6-4b85-bef7-da708543a970", label: "Other" };
const judge = { ...first, credential_id: "c682f04c-d2e2-4059-8a44-b8a579eb3a34", label: "Judge", provider: "anthropic" };
const slot = `ge.eval-retry.v1:${USER}:${EVAL}`;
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

const unavailable = { status: 503, detail: "Refinement is unavailable. Try again later." };
const conflict = { status: 409, detail: "Build unavailable." };
const rejections = [
  conflict,
  { status: 503, detail: "Refinement is unavailable, so nothing was sent. Try again later." },
];

/** The eval page with a retry offer and a child on success. */
function app(status = "failed") {
  const state = {
    parent: evalDocument({ status, actions: [] }),
    offer: form as object,
    requestedRetryForm: false,
    readStatus: 200,
    credentialStatus: 200,
    keys: [first, second],
    sent: [] as Record<string, unknown>[],
    postFailure: null as { status: number; detail: string } | "dropped" | null,
  };
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith(`/evals/${EVAL}`)) return Response.json(state.parent);
    if (url.endsWith(`/evals/${EVAL}/map`)) return Response.json(mapDocument([]));
    if (url.endsWith(`/evals/${EVAL}/resume-form`)) return Response.json({ detail: "Eval not found" }, { status: 404 });
    if (url.endsWith(`/evals/${EVAL}/retry-form`)) {
      state.requestedRetryForm = true;
      return Response.json({ format: 1, workflow_id: workflow, workflow_name: "Nightly", lane: "mac", retry_form: state.offer }, { status: state.readStatus });
    }
    if (url.endsWith(`/workflows/${workflow}/credentials?lane=mac`)) {
      return Response.json({
        clis: [
          { cli: "codex", credentials: state.keys, default_id: first.credential_id, default_problem: null },
          { cli: "claude-code", credentials: [judge], default_id: judge.credential_id, default_problem: null },
        ],
        choices: [{ role: "builder", lane: "mac", cli: "codex", credential: first, problem: null }],
        picks: [],
      }, { status: state.credentialStatus });
    }
    if (url.endsWith(`/evals/${EVAL}/retry`) && init?.method === "POST") {
      state.sent.push(JSON.parse(String(init.body)));
      const failure = state.postFailure;
      if (failure === "dropped") throw new TypeError("Failed to fetch");
      if (failure) return Response.json({ detail: failure.detail }, { status: failure.status });
      return Response.json(evalDocument({ id: "eval-child", retry_of: EVAL }));
    }
    throw new Error(`Unexpected URL ${url}`);
  });
  return state;
}

/** Open the same eval in this tab with a fresh query cache. */
function open(client?: ReturnType<typeof createQueryClient>) {
  return render(<EvalPageView evalId={EVAL} />, { wrapper: liveWrapper(client).Wrapper });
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

it("leaves the retry draft unsaved on open and saves an unedited submission for recovery", async () => {
  const state = app();
  state.postFailure = "dropped";
  const page = open();
  const send = await screen.findByRole("button", { name: "Retry build" });
  expect(window.sessionStorage.getItem(`ge.eval-retry.v1:${USER}:${EVAL}`)).toBeNull();
  fireEvent.click(send);
  expect(await screen.findByRole("alert")).toHaveTextContent(/already be under way/);
  page.unmount();

  state.postFailure = null;
  open();
  fireEvent.click(await screen.findByRole("button", { name: "Recover retry" }));
  expect(await screen.findByRole("link", { name: "Open retry" })).toBeVisible();
  expect(state.sent[1]).toEqual(state.sent[0]);
});

it.each([
  ["an ambiguous 503", unavailable],
  ["a dropped connection", "dropped"],
] as const)("recovers the same request after %s and reload, linking the child", async (_, failure) => {
  const state = app();
  state.postFailure = failure;
  const page = open();
  expect(page.container.firstElementChild).toHaveClass("h-full", "overflow-y-auto");
  const send = await screen.findByRole("button", { name: "Retry build" });
  expect(await screen.findByRole("region", { name: "Workflow map" })).toBeVisible();
  expect(screen.getByText(/runs on a new machine/)).toBeVisible();
  expect(screen.getAllByText(/orders-model/)).toHaveLength(3);
  expect(screen.getByText(/Lint on/)).toBeVisible();
  expect(screen.getAllByRole("combobox")).toHaveLength(3);
  expect(screen.getByRole("combobox", { name: "Builder sign-in or key" })).toHaveDisplayValue(/Saved for mac: Main/);
  fireEvent.change(screen.getByLabelText("Build each image"), { target: { value: "" } });
  fireEvent.change(screen.getByLabelText("Repair rounds per task"), { target: { value: "0" } });
  fireEvent.click(send);
  expect(await screen.findByRole("alert")).toHaveTextContent(/already be under way/);
  expect(state.sent[0]).toEqual({
    id: expect.stringMatching(/^[a-f0-9-]{36}$/), image_timeout_minutes: null, repair_rounds: 0,
  });
  page.unmount();
  state.postFailure = null;
  open();
  const recover = await screen.findByRole("button", { name: "Recover retry" });
  expect(screen.queryByLabelText("Repair rounds per task")).toBeNull();
  expect(screen.queryByRole("button", { name: "Retry build" })).toBeNull();
  expect(screen.getByText(/runs on a new machine/)).toBeVisible();
  fireEvent.click(recover);
  expect(await screen.findByRole("link", { name: "Open retry" })).toHaveAttribute("href", "/tasks/evals/eval-child");
  expect(state.sent[1]).toEqual(state.sent[0]);
});

it.each(rejections)("keeps limits editable after a definite $status rejection and reload", async (rejection) => {
  const state = app();
  state.postFailure = rejection;
  const page = open();
  const send = await screen.findByRole("button", { name: "Retry build" });
  fireEvent.change(screen.getByLabelText("Repair rounds per task"), { target: { value: "0" } });
  fireEvent.click(send);
  const alert = await screen.findByRole("alert");
  expect(screen.queryByRole("button", { name: "Recover retry" })).toBeNull();
  expect(screen.getByRole("button", { name: "Retry build" })).toBeEnabled();
  expect(screen.getByLabelText("Repair rounds per task")).toBeEnabled();
  expect(screen.getByLabelText("Repair rounds per task")).toHaveValue(0);
  expect(alert).toHaveTextContent(rejection.detail);
  page.unmount();

  state.postFailure = null;
  open();
  const limit = await screen.findByLabelText("Repair rounds per task");
  expect(limit).toHaveValue(0);
  expect(screen.queryByRole("button", { name: "Recover retry" })).toBeNull();
  fireEvent.change(limit, { target: { value: "3" } });
  fireEvent.click(screen.getByRole("button", { name: "Retry build" }));
  expect(await screen.findByRole("link", { name: "Open retry" })).toBeVisible();
  expect(state.sent[1]).toEqual({ id: expect.any(String), repair_rounds: 3 });
  expect(state.sent[1].id).not.toBe(state.sent[0].id);
});

it.each(rejections)("preserves the original settings through a $status recovery rejection and map expiry", async (rejection) => {
  const state = app();
  state.postFailure = unavailable;
  const page = open();
  await screen.findByRole("button", { name: "Retry build" });
  fireEvent.change(screen.getByLabelText("Build each image"), { target: { value: "" } });
  fireEvent.change(screen.getByLabelText("Repair rounds per task"), { target: { value: "0" } });
  fireEvent.click(screen.getByRole("button", { name: "Retry build" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(/already be under way/);
  state.postFailure = rejection;
  fireEvent.click(screen.getByRole("button", { name: "Recover retry" }));
  expect(await screen.findByText(rejection.detail)).toBeVisible();
  expect(screen.getByRole("button", { name: "Recover retry" })).toBeEnabled();
  expect(screen.queryByRole("button", { name: "Retry build" })).toBeNull();
  expect(state.sent[1]).toEqual(state.sent[0]);
  page.unmount();

  state.postFailure = null;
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
  state.postFailure = unavailable;
  const page = open();
  await screen.findByRole("button", { name: "Retry build" });
  fireEvent.change(screen.getByLabelText("Builder sign-in or key"), { target: { value: second.credential_id } });
  fireEvent.change(screen.getByLabelText("Repair rounds per task"), { target: { value: "0" } });
  fireEvent.click(screen.getByRole("button", { name: "Retry build" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(/already be under way/);
  expect(screen.queryByRole("button", { name: "Retry build" })).toBeNull();
  page.unmount();

  state.postFailure = null;
  open();
  fireEvent.click(await screen.findByRole("button", { name: "Start over" }));
  expect(await screen.findByLabelText("Repair rounds per task")).toHaveValue(0);
  expect(screen.queryByRole("button", { name: "Recover retry" })).toBeNull();
  expect(state.sent).toHaveLength(1);
  expect(screen.getByLabelText("Builder sign-in or key")).toHaveValue(second.credential_id);
  expect(JSON.parse(window.sessionStorage.getItem(slot)!).id).not.toBe(state.sent[0].id);
  fireEvent.change(screen.getByLabelText("Repair rounds per task"), { target: { value: "3" } });
  fireEvent.click(screen.getByRole("button", { name: "Retry build" }));
  expect(await screen.findByRole("link", { name: "Open retry" })).toBeVisible();
  expect(state.sent[1]).toEqual({
    id: expect.stringMatching(/^[a-f0-9-]{36}$/), repair_rounds: 3, roles: { builder: second.credential_id },
  });
  expect(state.sent[1].id).not.toEqual(state.sent[0].id);
});

it("separates edited copies of a draft and recovers the submitted picks without a credential read", async () => {
  const state = app();
  state.postFailure = "dropped";
  const page = open();
  const select = await screen.findByLabelText("Builder sign-in or key");
  fireEvent.change(select, { target: { value: first.credential_id } });
  const copy = window.sessionStorage.getItem(slot)!;
  fireEvent.change(select, { target: { value: second.credential_id } });
  fireEvent.click(screen.getByRole("button", { name: "Retry build" }));
  await screen.findByRole("alert");
  expect(state.sent[0]).toEqual({ id: expect.any(String), roles: { builder: second.credential_id } });
  expect(state.sent[0].id).not.toBe(JSON.parse(copy).id);
  page.unmount();

  state.credentialStatus = 503;
  state.postFailure = null;
  const reopened = open();
  fireEvent.click(await screen.findByRole("button", { name: "Recover retry" }));
  await screen.findByRole("link", { name: "Open retry" });
  expect(state.sent[1]).toEqual(state.sent[0]);
  reopened.unmount();

  window.sessionStorage.setItem(slot, copy);
  state.credentialStatus = 200;
  open();
  expect(await screen.findByLabelText("Builder sign-in or key")).toHaveValue(first.credential_id);
  fireEvent.change(screen.getByLabelText("Repair rounds per task"), { target: { value: "0" } });
  fireEvent.click(screen.getByRole("button", { name: "Retry build" }));
  await screen.findByRole("link", { name: "Open retry" });
  expect(state.sent[2]).toEqual({ id: expect.any(String), roles: { builder: first.credential_id }, repair_rounds: 0 });
  expect(state.sent[2].id).not.toBe(JSON.parse(copy).id);
  expect(state.sent[2].id).not.toBe(state.sent[0].id);
});

it("keeps a withdrawn pick visible until the owner selects a replacement or clears it", async () => {
  const state = app();
  open();
  fireEvent.change(await screen.findByLabelText("Solver sign-in or key"), { target: { value: second.credential_id } });
  state.keys = [first];
  act(() => emitChange([`credentials:${USER}`]));
  expect(await screen.findByText("Choose an available sign-in or key.")).toBeVisible();
  expect(screen.getByRole("button", { name: "Retry build" })).toBeDisabled();
  fireEvent.change(screen.getByLabelText("Solver sign-in or key"), { target: { value: "" } });
  fireEvent.click(screen.getByRole("button", { name: "Retry build" }));
  await screen.findByRole("link", { name: "Open retry" });
  expect(state.sent[0]).toEqual({ id: expect.any(String), roles: { solver: null } });
});

it("shows a pick withdrawn during a refused press, though the sign-ins were just read and no live event comes", async () => {
  const state = app();
  state.postFailure = conflict;
  open(createQueryClient());
  fireEvent.change(await screen.findByLabelText("Solver sign-in or key"), { target: { value: second.credential_id } });
  state.keys = [first];
  fireEvent.click(screen.getByRole("button", { name: "Retry build" }));
  expect(await screen.findByText(conflict.detail)).toBeVisible();
  expect(await screen.findByText("Choose an available sign-in or key.")).toBeVisible();
  expect(screen.getByRole("button", { name: "Retry build" })).toBeDisabled();
});

it("reads the sign-ins again on Start over after a lost answer, though they were just read", async () => {
  const state = app();
  state.postFailure = "dropped";
  open(createQueryClient());
  expect(await screen.findAllByRole("option", { name: /^Other/ })).toHaveLength(2);
  state.keys = [first];
  fireEvent.click(screen.getByRole("button", { name: "Retry build" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Start over" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Start over" }));
  await screen.findByLabelText("Solver sign-in or key");
  await waitFor(() => expect(screen.queryByRole("option", { name: /^Other/ })).toBeNull());
});

it.each([
  ["pick", "Solver sign-in or key", second.credential_id],
  ["limit", "Repair rounds per task", "3"],
])("takes a refusal away once a %s is edited, since it was about the earlier request", async (_, label, value) => {
  const state = app();
  state.postFailure = conflict;
  open();
  fireEvent.click(await screen.findByRole("button", { name: "Retry build" }));
  expect(await screen.findByText(conflict.detail)).toBeVisible();
  fireEvent.change(await screen.findByLabelText(label), { target: { value } });
  expect(screen.queryByText(conflict.detail)).toBeNull();
  expect(screen.getByRole("button", { name: "Retry build" })).toBeEnabled();
});

it("does not offer recovery for a rejected retry after the map expires", async () => {
  const state = app();
  state.postFailure = conflict;
  const page = open();
  fireEvent.click(await screen.findByRole("button", { name: "Retry build" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Build unavailable.");
  page.unmount();
  state.offer = expired;
  open();
  expect(await screen.findByRole("alert")).toHaveTextContent("Map the workflow again.");
  expect(screen.queryByRole("button", { name: "Recover retry" })).toBeNull();
});

it("hides recovery on the owner notice when the workflow closes", async () => {
  const state = app();
  state.postFailure = "dropped";
  open();
  fireEvent.click(await screen.findByRole("button", { name: "Retry build" }));
  await screen.findByRole("button", { name: "Recover retry" });
  state.readStatus = 404;
  act(() => emitChange([`refinement_evals:${USER}`]));
  await waitFor(() => expect(screen.queryByRole("region", { name: "Retry team build" })).toBeNull());
  expect(screen.getByRole("heading", { name: "Ticket triage" })).toBeVisible();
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
  state.readStatus = 200;
  act(() => emitChange([`refinement_evals:${USER}`]));
  expect(await screen.findByRole("button", { name: "Retry build" })).toBeEnabled();
});
