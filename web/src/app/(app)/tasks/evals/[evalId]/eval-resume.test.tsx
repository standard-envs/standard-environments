import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";
import { createQueryClient } from "@/lib/query-client";

import { EVAL, evalDocument } from "../eval-records.test-support";
import { EvalPageView } from "./eval-page";

const USER = identityStore.PRESETS.contributor.userId;
const CHILD = "eval-child-01";
const ROUND = "round-1";
const WORKFLOW = "11111111-1111-4111-8111-111111111111";
const FIRST_KEY = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const SECOND_KEY = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const SLOT = `ge.eval-resume.v1:${USER}:${EVAL}`;

/** Build a mock `resume-form` API response payload. */
function resumePayload({
  mapOnly = false,
  refused = null,
  warning = "Resuming starts a new builder call with the original settings.",
  actions = [{ id: "resume", label: mapOnly ? "Resume mapping" : "Resume map and build" }],
  roles = mapOnly
    ? { builder: { cli: "codex", model: "gpt-6-luna", effort: "high" } }
    : {
        builder: { cli: "codex", model: "gpt-6-luna", effort: "high" },
        solver: { cli: "codex", model: "gpt-6-luna", effort: "medium" },
      },
  scope = { workflow_id: WORKFLOW, workflow_name: "Tickets", lane: "mac" },
}: {
  mapOnly?: boolean;
  refused?: { code: string; summary: string } | null;
  warning?: string | null;
  actions?: { id: string; label: string }[];
  roles?: Record<string, { cli: string; model: string; effort: string }> | null;
  scope?: { workflow_id?: string | null; workflow_name?: string | null; lane?: string | null };
} = {}) {
  return {
    format: 1,
    resume_form: {
      parent: EVAL,
      round: ROUND,
      map_only: refused ? null : mapOnly,
      warning: refused ? null : warning,
      roles: refused ? null : roles,
      fields: refused
        ? []
        : [
            {
              name: "builder_timeout_minutes",
              type: "number",
              label: "Builder and review calls",
              help: "In minutes, for each call. Empty: no limit.",
              choices: null,
              default: 20,
              minimum: 1,
            },
            {
              name: "map_timeout_minutes",
              type: "number",
              label: "Map workflow",
              help: "",
              choices: null,
              default: 15,
              minimum: 0,
            },
          ],
      time_limits_help: "In minutes. Empty: the limit of builder and review calls. 0: no limit.",
      actions: refused ? [] : actions,
      refused,
    },
    ...scope,
  };
}

/** The owner's Codex sign-ins, as `GET /refinement/workflows/{id}/credentials` answers. */
function credentialsBody(over: Record<string, unknown> = {}) {
  return {
    clis: [{
      cli: "codex",
      credentials: [
        { credential_id: FIRST_KEY, label: "First", kind: "oauth_subscription", provider: "openai" },
        { credential_id: SECOND_KEY, label: "Second", kind: "oauth_subscription", provider: "openai" },
      ],
      default_id: FIRST_KEY,
      default_problem: null,
      ...over,
    }],
    choices: [],
    picks: [],
  };
}

/** Mount `EvalPageView` with stubbed fetch handlers for resume tests. */
function setup({
  evalOverrides = {},
  resumeStatus = 200,
  resumeBody = resumePayload(),
  credentials = () => Response.json(credentialsBody()),
  onResume,
  queryClient,
}: {
  evalOverrides?: Record<string, unknown>;
  resumeStatus?: number;
  resumeBody?: unknown;
  credentials?: (lane: string | null) => Response | Promise<Response>;
  onResume?: (body: Record<string, unknown>) => Response | Promise<Response>;
  queryClient?: ReturnType<typeof createQueryClient>;
} = {}) {
  const sent: Record<string, unknown>[] = [];
  const state = { resumeStatus, resumeBody, credentials };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const { pathname, searchParams } = new URL(String(input), "http://localhost");
    const base = `/refinement/evals/${EVAL}`;
    if (pathname.endsWith(base) && (init?.method ?? "GET") === "GET") {
      return new Response(
        JSON.stringify(evalDocument({ type: "mac", status: "failed", ...evalOverrides })),
        { status: 200 },
      );
    }
    if (pathname.endsWith(`${base}/map`)) {
      return new Response(JSON.stringify({ format: 1, map: null }), { status: 200 });
    }
    if (pathname.endsWith(`${base}/retry-form`)) {
      return Response.json({ detail: "Eval not found" }, { status: 404 });
    }
    if (pathname.endsWith(`${base}/resume-form`)) {
      return new Response(JSON.stringify(state.resumeBody), { status: state.resumeStatus });
    }
    if (pathname.endsWith(`${base}/resume`) && init?.method === "POST") {
      const body = JSON.parse(String(init.body ?? "{}")) as Record<string, unknown>;
      sent.push(body);
      if (onResume) return onResume(body);
      return new Response(JSON.stringify({ format: 1, evals: [{ id: CHILD }], tasks: [], gates: [] }), { status: 200 });
    }
    if (pathname.endsWith(`/refinement/workflows/${WORKFLOW}/credentials`)) return state.credentials(searchParams.get("lane"));
    throw new Error(`unexpected fetch ${init?.method ?? "GET"} ${pathname}`);
  }));
  const { client, Wrapper } = liveWrapper(queryClient);
  render(<EvalPageView evalId={EVAL} />, { wrapper: Wrapper });
  return { client, sent, state };
}

/** The panel's own button, once the sign-ins are read and it can be pressed. */
async function ready(name: string): Promise<HTMLElement> {
  await waitFor(() => expect(screen.getByRole("button", { name })).toBeEnabled());
  return screen.getByRole("button", { name });
}

beforeEach(() => {
  window.sessionStorage.clear();
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  cleanup();
  window.sessionStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("renders Resume mapping with its warning and fixed role, and clears a limit to null", async () => {
  const user = userEvent.setup();
  const { sent } = setup({ resumeBody: resumePayload({ mapOnly: true }) });

  const heading = await screen.findByRole("heading", { name: "Resume mapping" });
  const section = heading.closest("section")!;
  expect(within(section).getByText("Resuming starts a new builder call with the original settings.")).toBeInTheDocument();
  expect(within(section).getByText(/Resuming this eval runs on a new machine/)).toBeInTheDocument();
  expect(within(section).getByText("Codex · gpt-6-luna · high")).toBeInTheDocument();
  expect(within(section).queryByText("Solver")).not.toBeInTheDocument();
  expect(await within(section).findByRole("combobox")).toHaveAccessibleName("Builder sign-in or key");

  await user.clear(within(section).getByLabelText("Map workflow"));
  await user.click(await ready("Resume mapping"));
  await waitFor(() => expect(sent).toHaveLength(1));
  expect(sent[0]).toEqual({ id: expect.any(String), map_timeout_minutes: null });

  const link = await within(section).findByRole("link", { name: "Open resumed eval" });
  expect(link).toHaveAttribute("href", `/tasks/evals/${CHILD}`);
  const stored = JSON.parse(window.sessionStorage.getItem(SLOT) ?? "{}");
  expect(stored.id).not.toBe(sent[0].id);
  expect(stored.startedId).toBe(CHILD);
});

it.each([
  ["a 503", () => new Response(JSON.stringify({ detail: "Refinement is unavailable." }), { status: 503 })],
  ["a dropped connection", () => Promise.reject(new TypeError("Failed to fetch"))],
])("replays the exact request after %s and a reload, even if the form now refuses", async (_name, onResume) => {
  const user = userEvent.setup();
  const first = setup({ onResume });
  const limit = await screen.findByLabelText("Map workflow");
  await user.clear(limit);
  await user.type(limit, "25");
  await user.click(await ready("Resume map and build"));
  await screen.findByRole("button", { name: "Retry resume" });
  expect(first.sent).toEqual([{ id: expect.any(String), map_timeout_minutes: 25 }]);

  // Simulate reload while only sessionStorage survives and resume-form is now refused.
  cleanup();
  const second = setup({ resumeBody: resumePayload({ refused: { code: "map_changed", summary: "Inputs changed." } }) });
  const retry = await screen.findByRole("button", { name: "Retry resume" });
  expect(screen.getByText("Inputs changed.")).toBeInTheDocument();
  await user.click(retry);
  await waitFor(() => expect(second.sent).toEqual(first.sent));
  expect(await screen.findByRole("link", { name: "Open resumed eval" })).toHaveAttribute("href", `/tasks/evals/${CHILD}`);
});

const SAVED_ID = "12345678-1234-4234-8234-123456789abc";

it.each([
  ["no usable id", { id: "x", values: null, picks: null }],
  ["null limits", { id: SAVED_ID, values: null, submitted: null, startedId: null }],
  ["limits that are not text", { id: SAVED_ID, values: { map_timeout_minutes: { a: 1 } }, submitted: null, startedId: null }],
  ["a damaged request", { id: SAVED_ID, values: {}, submitted: { id: "x", map_timeout_minutes: "9" }, startedId: null }],
  ["damaged picks", { id: SAVED_ID, values: {}, picks: { builder: 7 }, submitted: null, startedId: null }],
  ["a damaged pick in its request", { id: SAVED_ID, values: {}, picks: {}, submitted: { id: SAVED_ID, roles: { builder: "x" } }, startedId: null }],
  ["a damaged child", { id: SAVED_ID, values: {}, submitted: null, startedId: { id: CHILD } }],
])("opens a usable form when the saved draft has %s", async (_name, saved) => {
  window.sessionStorage.setItem(SLOT, JSON.stringify(saved));
  const { sent } = setup({ resumeBody: resumePayload({ mapOnly: true }) });
  const button = await ready("Resume mapping");
  expect(screen.getByLabelText("Map workflow")).toHaveValue(15);
  await userEvent.click(button);
  await waitFor(() => expect(sent).toHaveLength(1));
  // A readable id is kept: a request it was already sent with is then repeated, not doubled.
  expect(sent[0]).toEqual({ id: saved.id === "x" ? expect.not.stringMatching(/^x$/) : saved.id });
});

it("still replays the saved request when only the saved limits are damaged", async () => {
  const submitted = { id: SAVED_ID, map_timeout_minutes: 25 };
  window.sessionStorage.setItem(SLOT, JSON.stringify({ id: SAVED_ID, values: null, submitted, startedId: null }));
  const { sent } = setup({ resumeBody: resumePayload({ mapOnly: true }) });
  await userEvent.click(await screen.findByRole("button", { name: "Retry resume" }));
  await waitFor(() => expect(sent).toEqual([submitted]));
});

it("shows refusal summary without action or warning, and hides silently on 404", async () => {
  setup({ resumeBody: resumePayload({ refused: { code: "map_missing", summary: "Draft is missing." } }) });
  expect(await screen.findByText("Draft is missing.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /Resume/ })).not.toBeInTheDocument();
  cleanup();

  setup({ resumeStatus: 404, resumeBody: { detail: "Eval not found" } });
  await screen.findByRole("heading", { name: "Ticket triage" });
  expect(screen.queryByText(/Resume/)).not.toBeInTheDocument();
});

it("never renders the resume button without its warning", async () => {
  setup({ resumeBody: resumePayload({ warning: null }) });
  await screen.findByRole("heading", { name: "Ticket triage" });
  await waitFor(() => expect(screen.queryByRole("button", { name: /Resume/ })).not.toBeInTheDocument());
});

it("shows retryable unavailable state when resume-form returns 503", async () => {
  setup({ resumeStatus: 503, resumeBody: { detail: "Refinement is unavailable. Try again later." } });
  expect(await screen.findByText("Refinement is unavailable. Try again later.")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
});

it("still offers Retry resume for a saved request while the form cannot be read", async () => {
  const submitted = { id: SAVED_ID, map_timeout_minutes: 25 };
  window.sessionStorage.setItem(SLOT, JSON.stringify({ id: SAVED_ID, values: {}, submitted, startedId: null }));
  const { sent } = setup({ resumeStatus: 503, resumeBody: { detail: "Refinement is unavailable. Try again later." } });
  await userEvent.click(await screen.findByRole("button", { name: "Retry resume" }));
  expect(await screen.findByRole("link", { name: "Open resumed eval" })).toHaveAttribute("href", `/tasks/evals/${CHILD}`);
  expect(sent).toEqual([submitted]);
});

it.each([
  ["a failed single-agent eval", { type: "single", status: "failed" }],
  ["a running team eval", { type: "mac", status: "running" }],
])("does not request resume-form for %s", async (_name, evalOverrides) => {
  setup({ evalOverrides });
  await screen.findByRole("heading", { name: "Ticket triage" });
  expect(screen.queryByText(/Resume/)).not.toBeInTheDocument();
  expect(vi.mocked(fetch).mock.calls.filter(([url]) => String(url).endsWith("/resume-form"))).toEqual([]);
});

it("withdraws Resume on the owner notice when the workflow closes", async () => {
  const { state } = setup();
  await screen.findByRole("button", { name: "Resume map and build" });
  state.resumeStatus = 404;
  state.resumeBody = { detail: "Eval not found" };
  act(() => emitChange([`refinement_evals:${USER}`]));
  await waitFor(() => expect(screen.queryByRole("button", { name: "Resume map and build" })).toBeNull());
  expect(screen.getByRole("heading", { name: "Ticket triage" })).toBeVisible();
});

it("offers Resume on a cancelled team eval", async () => {
  setup({ evalOverrides: { type: "mac", status: "cancelled" }, resumeBody: resumePayload({ mapOnly: true }) });
  expect(await screen.findByRole("button", { name: "Resume mapping" })).toBeInTheDocument();
});

it("says it is waiting while a press is in flight, then names Retry resume and what Start over risks", async () => {
  const user = userEvent.setup();
  let answer: (response: Response) => void = () => {};
  setup({
    resumeBody: resumePayload({ mapOnly: true }),
    onResume: () => new Promise<Response>((resolve) => { answer = resolve; }),
  });
  await user.click(await ready("Resume mapping"));
  expect(await screen.findByRole("button", { name: "Checking…" })).toBeDisabled();
  expect(screen.queryByText(/couldn't confirm/)).not.toBeInTheDocument();

  answer(new Response(JSON.stringify({ detail: "Refinement is unavailable." }), { status: 503 }));
  await screen.findByRole("button", { name: "Start over" });
  const line = screen.getByText(/couldn't confirm the resume/);
  expect(line).toHaveTextContent("Press Retry resume: it won't start a second eval.");
  expect(line).toHaveTextContent("Start over can start and charge for a second eval.");
});

it("locks edits while pending, replays unchanged payload on Retry resume, and unlocks with fresh UUID on Start over", async () => {
  const user = userEvent.setup();
  let calls = 0;
  const { sent } = setup({
    resumeBody: resumePayload({ mapOnly: true }),
    onResume: () => {
      calls += 1;
      if (calls === 1) {
        return new Response(JSON.stringify({ detail: "Refinement is unavailable." }), { status: 503 });
      }
      return new Response(JSON.stringify({ format: 1, evals: [{ id: CHILD }], tasks: [], gates: [] }), { status: 200 });
    },
  });

  const limit = await screen.findByLabelText("Map workflow");
  await user.clear(limit);
  await user.type(limit, "25");
  await user.click(await ready("Resume mapping"));
  await screen.findByRole("button", { name: "Retry resume" });
  expect(sent[0].map_timeout_minutes).toBe(25);
  expect(screen.queryByLabelText("Map workflow")).not.toBeInTheDocument();

  // Start over mints a new UUID so other settings cannot be answered with the earlier request.
  await user.click(screen.getByRole("button", { name: "Start over" }));
  await user.clear(await screen.findByLabelText("Map workflow"));
  await user.click(await ready("Resume mapping"));
  await waitFor(() => expect(sent).toHaveLength(2));
  expect(sent[1].id).not.toBe(sent[0].id);
  expect(sent[1].map_timeout_minutes).toBeNull();
});

it("clears the submitted snapshot and unlocks the form after a definite 409 refusal", async () => {
  const user = userEvent.setup();
  setup({
    resumeBody: resumePayload({ mapOnly: true }),
    onResume: () => new Response(JSON.stringify({ detail: "The lane is being deleted." }), { status: 409 }),
  });

  await user.click(await ready("Resume mapping"));
  expect(await screen.findByText("The lane is being deleted.")).toBeInTheDocument();
  expect(screen.getByLabelText("Map workflow")).toBeInTheDocument();
  const stored = JSON.parse(window.sessionStorage.getItem(SLOT) ?? "{}");
  expect(stored.submitted).toBeNull();
});

it("preserves in-memory limits on submit when sessionStorage is unavailable", async () => {
  const user = userEvent.setup();
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new DOMException("blocked", "SecurityError");
  });
  setup({
    resumeBody: resumePayload({ mapOnly: true }),
    onResume: () => new Response(JSON.stringify({ detail: "The lane is being deleted." }), { status: 409 }),
  });

  const mapLimit = await screen.findByLabelText("Map workflow");
  await user.clear(mapLimit);
  await user.type(mapLimit, "25");
  await user.click(await ready("Resume mapping"));

  expect(await screen.findByText("The lane is being deleted.")).toBeInTheDocument();
  expect(screen.getByLabelText("Map workflow")).toHaveValue(25);
});

it("stores the exact request before the click returns, so a reload at any later moment can replay it", async () => {
  const { sent } = setup({ resumeBody: resumePayload({ mapOnly: true }), onResume: () => new Promise<Response>(() => {}) });
  const button = await ready("Resume mapping");
  let stored: { submitted?: unknown } = {};
  await act(async () => {
    // A native click, read back at once: React has not rendered or run effects yet.
    button.click();
    stored = JSON.parse(window.sessionStorage.getItem(SLOT) ?? "{}");
  });
  await waitFor(() => expect(sent).toHaveLength(1));
  expect(stored.submitted).toEqual(sent[0]);
});

it("keeps the started child across a reload when storage only starts working after the press", async () => {
  const user = userEvent.setup();
  const blocked = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new DOMException("blocked", "SecurityError");
  });
  setup({
    resumeBody: resumePayload({ mapOnly: true }),
    onResume: () => {
      blocked.mockRestore();
      return new Response(JSON.stringify({ format: 1, evals: [{ id: CHILD }], tasks: [], gates: [] }), { status: 200 });
    },
  });
  await user.click(await ready("Resume mapping"));
  await screen.findByRole("link", { name: "Open resumed eval" });

  cleanup();
  setup({ resumeBody: resumePayload({ mapOnly: true }) });
  expect(await screen.findByRole("link", { name: "Open resumed eval" })).toHaveAttribute("href", `/tasks/evals/${CHILD}`);
  expect(screen.getByRole("button", { name: "Resume mapping" })).toBeDisabled();
});

it("leaves a newer draft alone when the answer to an earlier press arrives after its panel closed", async () => {
  const user = userEvent.setup();
  let answer: (response: Response) => void = () => {};
  const first = setup({
    resumeBody: resumePayload({ mapOnly: true }),
    onResume: () => new Promise<Response>((resolve) => { answer = resolve; }),
  });
  await user.click(await ready("Resume mapping"));
  await waitFor(() => expect(first.sent).toHaveLength(1));
  // The form is read again while the press waits: after that render React runs even a closed panel's updater.
  first.state.resumeBody = resumePayload({ refused: { code: "map_changed", summary: "Inputs changed." } });
  await act(() => first.client.invalidateQueries());
  await screen.findByText("Inputs changed.");

  cleanup();
  setup({ resumeBody: resumePayload({ mapOnly: true }) });
  await user.click(await screen.findByRole("button", { name: "Start over" }));
  await user.clear(await screen.findByLabelText("Map workflow"));
  const draft = window.sessionStorage.getItem(SLOT);
  expect(JSON.parse(draft ?? "{}")).toMatchObject({ values: { map_timeout_minutes: "" }, startedId: null });

  answer(new Response(JSON.stringify({ format: 1, evals: [{ id: CHILD }], tasks: [], gates: [] }), { status: 200 }));
  // A mutation turns to success only after its onSuccess has run.
  const [press] = first.client.getMutationCache().getAll();
  await waitFor(() => expect(press.state).toMatchObject({ status: "success", data: CHILD }));
  expect(window.sessionStorage.getItem(SLOT)).toBe(draft);
});

it("starts another child only after Resume again, so a second click cannot", async () => {
  const user = userEvent.setup();
  const { sent } = setup({ resumeBody: resumePayload({ mapOnly: true }) });

  const button = await ready("Resume mapping");
  await user.click(button);
  await screen.findByRole("link", { name: "Open resumed eval" });
  expect(sent).toHaveLength(1);
  const after = screen.getByRole("button", { name: "Resume mapping" });
  expect(after).toBeDisabled();
  await user.click(after);
  expect(sent).toHaveLength(1);

  await user.click(screen.getByRole("button", { name: "Resume again" }));
  expect(screen.queryByRole("link", { name: "Open resumed eval" })).not.toBeInTheDocument();
  await user.click(await ready("Resume mapping"));
  await waitFor(() => expect(sent).toHaveLength(2));
  expect(sent[1].id).not.toBe(sent[0].id);
});

it("sends only the picked roles, reads the lane's sign-ins, and repeats the picks after a reload", async () => {
  const user = userEvent.setup();
  const lanes: (string | null)[] = [];
  const first = setup({
    credentials: (lane) => { lanes.push(lane); return Response.json(credentialsBody()); },
    onResume: () => new Response(JSON.stringify({ detail: "Refinement is unavailable." }), { status: 503 }),
  });
  await user.selectOptions(await screen.findByLabelText("Solver sign-in or key"), SECOND_KEY);
  await user.click(await ready("Resume map and build"));
  await screen.findByRole("button", { name: "Retry resume" });
  expect(first.sent).toEqual([{ id: expect.any(String), roles: { solver: SECOND_KEY } }]);
  expect(new Set(lanes)).toEqual(new Set(["mac"]));

  cleanup();
  const second = setup({ resumeBody: resumePayload({
    refused: { code: "map_changed", summary: "Inputs changed." },
    scope: { workflow_id: null, workflow_name: null, lane: null },
  }) });
  await user.click(await screen.findByRole("button", { name: "Retry resume" }));
  await waitFor(() => expect(second.sent).toEqual(first.sent));
});

it("gives an edited draft a new id, so a copied tab can't send other picks or limits under the same one", async () => {
  const user = userEvent.setup();
  window.sessionStorage.setItem(SLOT, JSON.stringify({ id: SAVED_ID, values: {}, picks: {}, submitted: null, startedId: null }));
  const { sent } = setup({ resumeBody: resumePayload({ mapOnly: true }) });
  /** The id the tab keeps now. */
  const kept = () => (JSON.parse(window.sessionStorage.getItem(SLOT)!) as { id: string }).id;
  await user.selectOptions(await screen.findByLabelText("Builder sign-in or key"), SECOND_KEY);
  const picked = kept();
  await user.type(screen.getByLabelText("Map workflow"), "0");
  const limited = kept();
  expect(new Set([SAVED_ID, picked, limited]).size).toBe(3);
  await user.click(await ready("Resume mapping"));
  await waitFor(() => expect(sent).toEqual([{ id: limited, roles: { builder: SECOND_KEY }, map_timeout_minutes: 150 }]));
});

it("sends a new id after a refused first press, so a pick withdrawn since can't clash with the kept ones", async () => {
  const user = userEvent.setup();
  const { sent } = setup({
    resumeBody: resumePayload({ mapOnly: true }),
    onResume: () => new Response(JSON.stringify({ detail: "This key can't be used." }), { status: 409 }),
  });
  await user.click(await ready("Resume mapping"));
  await screen.findByText("This key can't be used.");
  await user.click(await ready("Resume mapping"));
  await waitFor(() => expect(sent).toHaveLength(2));
  expect(sent[1].id).not.toBe(sent[0].id);
});

it("holds a pick withdrawn during a refused press, though the sign-ins were just read and no live event comes", async () => {
  const user = userEvent.setup();
  const { sent, state } = setup({
    queryClient: createQueryClient(),
    resumeBody: resumePayload({ mapOnly: true }),
    onResume: () => {
      state.credentials = () => Response.json(credentialsBody({
        credentials: [{ credential_id: FIRST_KEY, label: "First", kind: "oauth_subscription", provider: "openai" }],
      }));
      return new Response(JSON.stringify({ detail: "This key can't be used." }), { status: 409 });
    },
  });
  await user.selectOptions(await screen.findByLabelText("Builder sign-in or key"), SECOND_KEY);
  expect(screen.getByRole("option", { name: /^Second/ })).toBeInTheDocument();
  await user.click(await ready("Resume mapping"));
  await screen.findByText("This key can't be used.");
  expect(await screen.findByText("Choose an available sign-in or key.")).toBeInTheDocument();
  expect(screen.queryByRole("option", { name: /^Second/ })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Resume mapping" })).toBeDisabled();
  expect(sent).toHaveLength(1);
});

it.each([
  ["pick", (user: ReturnType<typeof userEvent.setup>) => user.selectOptions(screen.getByLabelText("Builder sign-in or key"), SECOND_KEY)],
  ["limit", (user: ReturnType<typeof userEvent.setup>) => user.clear(screen.getByLabelText("Map workflow"))],
] as const)("takes a refusal away once a %s is edited, since it was about the earlier request", async (_, change) => {
  const user = userEvent.setup();
  setup({
    resumeBody: resumePayload({ mapOnly: true }),
    onResume: () => new Response(JSON.stringify({ detail: "This key can't be used." }), { status: 409 }),
  });
  await user.click(await ready("Resume mapping"));
  await screen.findByText("This key can't be used.");
  await ready("Resume mapping");
  await change(user);
  expect(screen.queryByText("This key can't be used.")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Resume mapping" })).toBeEnabled();
});

it("keeps the unanswered request when repeating it is refused, and says why", async () => {
  const user = userEvent.setup();
  const answers = [503, 409, 200];
  const { sent } = setup({
    resumeBody: resumePayload({ mapOnly: true }),
    onResume: () => {
      const status = answers.shift()!;
      return new Response(
        JSON.stringify(status === 200 ? { format: 1, evals: [{ id: CHILD }], tasks: [], gates: [] } : { detail: "The lane is being deleted." }),
        { status },
      );
    },
  });
  await user.click(await ready("Resume mapping"));
  await user.click(await screen.findByRole("button", { name: "Retry resume" }));
  expect(await screen.findByText("The lane is being deleted.")).toBeInTheDocument();
  await user.click(await screen.findByRole("button", { name: "Retry resume" }));
  expect(await screen.findByRole("link", { name: "Open resumed eval" })).toBeInTheDocument();
  expect(sent).toEqual([sent[0], sent[0], sent[0]]);
});

it("holds Resume until the sign-ins are read, and offers to read them again when they can't be", async () => {
  const user = userEvent.setup();
  const { state } = setup({
    resumeBody: resumePayload({ mapOnly: true }),
    credentials: () => Response.json({ detail: "Unavailable" }, { status: 503 }),
  });
  expect(await screen.findByText("Could not load your sign-ins and keys.")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Resume mapping" })).toBeDisabled();
  state.credentials = () => Response.json(credentialsBody());
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(await ready("Resume mapping")).toBeEnabled();
  expect(screen.queryByText("Could not load your sign-ins and keys.")).not.toBeInTheDocument();
});

it("holds Resume while a role has no usable sign-in, until one is picked", async () => {
  const user = userEvent.setup();
  const { sent } = setup({
    resumeBody: resumePayload({ mapOnly: true }),
    credentials: () => Response.json(credentialsBody({ default_id: null, default_problem: "credential_ambiguous" })),
  });
  expect(await screen.findByText("Choose a sign-in or key for builder.")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Resume mapping" })).toBeDisabled();
  await user.selectOptions(screen.getByLabelText("Builder sign-in or key"), FIRST_KEY);
  await user.click(await ready("Resume mapping"));
  await waitFor(() => expect(sent).toEqual([{ id: expect.any(String), roles: { builder: FIRST_KEY } }]));
});

it("resumes on the saved sign-ins when the form names no workflow", async () => {
  const user = userEvent.setup();
  const { sent } = setup({ resumeBody: resumePayload({ mapOnly: true, scope: {} }) });
  await user.click(await ready("Resume mapping"));
  await waitFor(() => expect(sent).toEqual([{ id: expect.any(String) }]));
  expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
});

it("holds Resume on a saved pick that is no longer offered, until the owner chooses again", async () => {
  const user = userEvent.setup();
  const gone = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
  window.sessionStorage.setItem(SLOT, JSON.stringify({ id: SAVED_ID, values: {}, picks: { builder: gone }, submitted: null, startedId: null }));
  const { sent } = setup({ resumeBody: resumePayload({ mapOnly: true }) });
  const select = await screen.findByLabelText("Builder sign-in or key");
  expect(select).toHaveDisplayValue("Unavailable");
  expect(screen.getByText("Choose an available sign-in or key.")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Resume mapping" })).toBeDisabled();
  await user.selectOptions(select, "");
  expect(screen.queryByRole("option", { name: "Unavailable" })).not.toBeInTheDocument();
  await user.click(await ready("Resume mapping"));
  await waitFor(() => expect(sent).toEqual([{ id: expect.any(String) }]));
});
