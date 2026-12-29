import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as pluginHooks from "@/data/plugin-cards-hooks";
import * as identityStore from "@/lib/identity-store";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";

import { EVAL, evalDocument } from "../eval-records.test-support";
import { EvalPageView } from "./eval-page";

const USER = identityStore.PRESETS.contributor.userId;
const WF = "11111111-1111-4111-8111-111111111111";
const CHILD = "eval-child-01";
const CRED_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const CRED_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const ROUND = "round-1";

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
  workflowId = WF as string | null,
  workflowName = "My workflow" as string | null,
  lane = "mac" as string | null,
}: {
  mapOnly?: boolean;
  refused?: { code: string; summary: string } | null;
  warning?: string | null;
  actions?: { id: string; label: string }[];
  roles?: Record<string, { cli: string; model: string; effort: string }> | null;
  workflowId?: string | null;
  workflowName?: string | null;
  lane?: string | null;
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
    workflow_id: workflowId,
    workflow_name: workflowName,
    lane,
  };
}

/** Build a mock workflow credentials response for Codex. */
function credentialsBody() {
  return {
    clis: [
      {
        cli: "codex",
        credentials: [
          { credential_id: CRED_A, label: "Primary OpenAI", kind: "oauth_subscription" },
          { credential_id: CRED_B, label: "Backup OpenAI", kind: "oauth_subscription" },
        ],
        default_id: CRED_A,
        default_problem: null,
      },
    ],
    choices: [],
    picks: [],
  };
}

/** Mount `EvalPageView` with stubbed fetch handlers for resume tests. */
function setup({
  evalOverrides = {},
  resumeStatus = 200,
  resumeBody = resumePayload(),
  credentialsStatus = 200,
  onResume,
}: {
  evalOverrides?: Record<string, unknown>;
  resumeStatus?: number;
  resumeBody?: unknown;
  credentialsStatus?: number;
  onResume?: (body: Record<string, unknown>) => Response | Promise<Response>;
} = {}) {
  const sent: Record<string, unknown>[] = [];
  const state = { resumeStatus, resumeBody };
  const follow = vi.spyOn(pluginHooks, "useFollowPlugins").mockImplementation(() => {});
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const { pathname } = new URL(String(input), "http://localhost");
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
    if (pathname.endsWith(`${base}/resume-form`)) {
      return new Response(JSON.stringify(state.resumeBody), { status: state.resumeStatus });
    }
    if (pathname.endsWith(`${base}/resume`) && init?.method === "POST") {
      const body = JSON.parse(String(init.body ?? "{}")) as Record<string, unknown>;
      sent.push(body);
      if (onResume) return onResume(body);
      return new Response(JSON.stringify({ format: 1, evals: [{ id: CHILD }], tasks: [], gates: [] }), { status: 200 });
    }
    if (pathname.includes(`/refinement/workflows/${WF}/credentials`)) {
      return new Response(
        JSON.stringify(credentialsStatus === 200 ? credentialsBody() : { detail: "Unavailable" }),
        { status: credentialsStatus },
      );
    }
    throw new Error(`unexpected fetch ${init?.method ?? "GET"} ${pathname}`);
  }));
  const { Wrapper } = liveWrapper();
  render(<EvalPageView evalId={EVAL} />, { wrapper: Wrapper });
  return { sent, state, follow };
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

it("renders Resume mapping with warning, fixed builder role, credential picker, and clears a limit to null", async () => {
  const user = userEvent.setup();
  const { sent, follow } = setup({ resumeBody: resumePayload({ mapOnly: true }) });

  const heading = await screen.findByRole("heading", { name: "Resume mapping" });
  const section = heading.closest("section")!;
  expect(within(section).getByText("Resuming starts a new builder call with the original settings.")).toBeInTheDocument();
  expect(within(section).getByText(/Resuming this eval runs on a new machine/)).toBeInTheDocument();
  expect(within(section).getByText(/gpt-6-luna/)).toBeInTheDocument();
  expect(within(section).queryByText("Solver")).not.toBeInTheDocument();
  expect(follow).toHaveBeenCalledWith(true);

  const picker = await within(section).findByLabelText("Builder sign-in or key");
  await user.selectOptions(picker, CRED_B);
  const mapLimit = within(section).getByLabelText("Map workflow");
  await user.clear(mapLimit);

  await user.click(within(section).getByRole("button", { name: "Resume mapping" }));
  await waitFor(() => expect(sent).toHaveLength(1));
  expect(sent[0]).toMatchObject({
    roles: { builder: CRED_B },
    map_timeout_minutes: null,
  });
  expect(sent[0]).not.toHaveProperty("builder_timeout_minutes");
  expect(typeof sent[0].id).toBe("string");

  const link = await within(section).findByRole("link", { name: "Open resumed eval" });
  expect(link).toHaveAttribute("href", `/tasks/evals/${CHILD}`);
  const stored = JSON.parse(window.sessionStorage.getItem(`ge.eval-resume.v1:${USER}:${EVAL}`) ?? "{}");
  expect(stored.id).not.toBe(sent[0].id);
  expect(stored.startedId).toBe(CHILD);
});

it("persists the submitted snapshot before dispatch and replays it verbatim across remount even if refused", async () => {
  const user = userEvent.setup();
  let calls = 0;
  const firstRun = setup({
    onResume: () => {
      calls += 1;
      if (calls === 1) {
        return new Response(JSON.stringify({ detail: "Refinement is unavailable." }), { status: 503 });
      }
      return new Response(JSON.stringify({ format: 1, evals: [{ id: CHILD }], tasks: [], gates: [] }), { status: 200 });
    },
  });

  const picker = await screen.findByLabelText("Builder sign-in or key");
  await user.selectOptions(picker, CRED_B);
  await user.click(screen.getByRole("button", { name: "Resume map and build" }));
  await screen.findByRole("button", { name: "Retry resume" });
  await waitFor(() => expect(firstRun.sent).toHaveLength(1));
  const original = firstRun.sent[0];
  expect(original.roles).toEqual({ builder: CRED_B, solver: null });

  // Simulate reload while only sessionStorage survives and resume-form is now refused.
  cleanup();
  const secondRun = setup({
    resumeBody: resumePayload({ refused: { code: "map_changed", summary: "Inputs changed." } }),
    onResume: () =>
      new Response(JSON.stringify({ format: 1, evals: [{ id: CHILD }], tasks: [], gates: [] }), { status: 200 }),
  });
  const retry = await screen.findByRole("button", { name: "Retry resume" });
  expect(screen.getByText("Inputs changed.")).toBeInTheDocument();
  await user.click(retry);
  await waitFor(() => expect(secondRun.sent).toHaveLength(1));
  expect(secondRun.sent[0]).toEqual(original);
  expect(await screen.findByRole("link", { name: "Open resumed eval" })).toHaveAttribute("href", `/tasks/evals/${CHILD}`);
});

it("recovers an in-flight submission persisted before reload when resume_form becomes refused", async () => {
  const user = userEvent.setup();
  const inFlight = { id: "12345678-1234-4234-8234-123456789abc", roles: { builder: CRED_B } };
  window.sessionStorage.setItem(
    `ge.eval-resume.v1:${USER}:${EVAL}`,
    JSON.stringify({ id: inFlight.id, values: {}, picks: { builder: CRED_B }, submitted: inFlight, startedId: null }),
  );
  const { sent } = setup({
    resumeBody: resumePayload({ refused: { code: "map_changed", summary: "Inputs changed." } }),
  });
  const retry = await screen.findByRole("button", { name: "Retry resume" });
  await user.click(retry);
  await waitFor(() => expect(sent).toHaveLength(1));
  expect(sent[0]).toEqual(inFlight);
  expect(await screen.findByRole("link", { name: "Open resumed eval" })).toHaveAttribute("href", `/tasks/evals/${CHILD}`);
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

it.each([
  ["a failed single-agent eval", { type: "single", status: "failed" }],
  ["a running team eval", { type: "mac", status: "running" }],
])("does not request resume-form for %s", async (_name, evalOverrides) => {
  setup({ evalOverrides });
  await screen.findByRole("heading", { name: "Ticket triage" });
  expect(screen.queryByText(/Resume/)).not.toBeInTheDocument();
  expect(vi.mocked(fetch).mock.calls.filter(([url]) => String(url).endsWith("/resume-form"))).toEqual([]);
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
  await user.click(await screen.findByRole("button", { name: "Resume mapping" }));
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

  const picker = await screen.findByLabelText("Builder sign-in or key");
  await user.selectOptions(picker, CRED_B);
  await user.click(screen.getByRole("button", { name: "Resume mapping" }));
  await waitFor(() => expect(sent).toHaveLength(1));
  expect(sent[0].roles).toEqual({ builder: CRED_B });
  expect(screen.queryByLabelText("Builder sign-in or key")).not.toBeInTheDocument();

  // Start over mints a new UUID so clearing the pick cannot overwrite the earlier request.
  await user.click(screen.getByRole("button", { name: "Start over" }));
  const reopened = await screen.findByLabelText("Builder sign-in or key");
  await user.selectOptions(reopened, "");
  await user.click(screen.getByRole("button", { name: "Resume mapping" }));
  await waitFor(() => expect(sent).toHaveLength(2));
  expect(sent[1].id).not.toBe(sent[0].id);
  expect(sent[1].roles).toEqual({ builder: null });
});

it("clears the submitted snapshot and unlocks the form after a definite 409 refusal", async () => {
  const user = userEvent.setup();
  setup({
    resumeBody: resumePayload({ mapOnly: true }),
    onResume: () => new Response(JSON.stringify({ detail: "The lane is being deleted." }), { status: 409 }),
  });

  await user.click(await screen.findByRole("button", { name: "Resume mapping" }));
  expect(await screen.findByText("The lane is being deleted.")).toBeInTheDocument();
  expect(screen.getByLabelText("Builder sign-in or key")).toBeInTheDocument();
  const stored = JSON.parse(window.sessionStorage.getItem(`ge.eval-resume.v1:${USER}:${EVAL}`) ?? "{}");
  expect(stored.submitted).toBeNull();
});

it("preserves in-memory picks and limits on submit when sessionStorage is unavailable", async () => {
  const user = userEvent.setup();
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new DOMException("blocked", "SecurityError");
  });
  setup({
    resumeBody: resumePayload({ mapOnly: true }),
    onResume: () => new Response(JSON.stringify({ detail: "The lane is being deleted." }), { status: 409 }),
  });

  const picker = await screen.findByLabelText("Builder sign-in or key");
  await user.selectOptions(picker, CRED_B);
  const mapLimit = screen.getByLabelText("Map workflow");
  await user.clear(mapLimit);
  await user.type(mapLimit, "25");
  await user.click(screen.getByRole("button", { name: "Resume mapping" }));

  expect(await screen.findByText("The lane is being deleted.")).toBeInTheDocument();
  expect(screen.getByLabelText("Builder sign-in or key")).toHaveValue(CRED_B);
  expect(screen.getByLabelText("Map workflow")).toHaveValue(25);
});

it("stores the exact request before the click returns, so a reload at any later moment can replay it", async () => {
  const { sent } = setup({ resumeBody: resumePayload({ mapOnly: true }), onResume: () => new Promise<Response>(() => {}) });
  const button = await screen.findByRole("button", { name: "Resume mapping" });
  await screen.findByLabelText("Builder sign-in or key");
  let stored: { submitted?: unknown } = {};
  await act(async () => {
    // A native click, read back at once: React has not rendered or run effects yet.
    button.click();
    stored = JSON.parse(window.sessionStorage.getItem(`ge.eval-resume.v1:${USER}:${EVAL}`) ?? "{}");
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
  await user.click(await screen.findByRole("button", { name: "Resume mapping" }));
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
  await user.click(await screen.findByRole("button", { name: "Resume mapping" }));
  await waitFor(() => expect(first.sent).toHaveLength(1));

  cleanup();
  setup({ resumeBody: resumePayload({ mapOnly: true }) });
  await user.click(await screen.findByRole("button", { name: "Start over" }));
  await user.selectOptions(await screen.findByLabelText("Builder sign-in or key"), CRED_B);
  const slot = `ge.eval-resume.v1:${USER}:${EVAL}`;
  const draft = window.sessionStorage.getItem(slot);
  expect(JSON.parse(draft ?? "{}")).toMatchObject({ picks: { builder: CRED_B }, startedId: null });

  answer(new Response(JSON.stringify({ format: 1, evals: [{ id: CHILD }], tasks: [], gates: [] }), { status: 200 }));
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(window.sessionStorage.getItem(slot)).toBe(draft);
});

it("blocks submit when credential loading fails before data arrives", async () => {
  const user = userEvent.setup();
  const { sent } = setup({ resumeBody: resumePayload({ mapOnly: true }), credentialsStatus: 503 });

  expect(await screen.findByText("Could not load sign-ins or keys.")).toBeInTheDocument();
  const button = screen.getByRole("button", { name: "Resume mapping" });
  expect(button).toBeDisabled();
  await user.click(button);
  expect(sent).toHaveLength(0);
});

it("disables resume after a child eval has started so a second click cannot start another", async () => {
  const user = userEvent.setup();
  const { sent } = setup({ resumeBody: resumePayload({ mapOnly: true }) });

  const button = await screen.findByRole("button", { name: "Resume mapping" });
  await user.click(button);
  await screen.findByRole("link", { name: "Open resumed eval" });
  expect(sent).toHaveLength(1);
  const after = screen.getByRole("button", { name: "Resume mapping" });
  expect(after).toBeDisabled();
  await user.click(after);
  expect(sent).toHaveLength(1);
});
