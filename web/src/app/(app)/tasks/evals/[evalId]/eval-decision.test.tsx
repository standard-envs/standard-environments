import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
import { createQueryClient } from "@/lib/query-client";

import {
  AT, EVAL, evalDocument, gateRecord, TASK, taskRecord, trialRecord,
} from "../eval-records.test-support";
import { EvalPageView } from "./eval-page";

const USER = identityStore.PRESETS.contributor.userId;
const NOTICE = `refinement_evals:${USER}`;
const BASE = `/refinement/evals/${EVAL}`;
const TASK_ID = taskRecord().id;
const FILES = `${BASE}/tasks/${TASK_ID}/files`;
const SHOWN = { repository: "example-org/notes", visibility: "private" };

/** The buttons of a task that has a decision to make. */
const BUTTONS = [["accept", "Accept (PR)"], ["take", "Take (branch)"], ["drop", "Drop"]].map(([id, label]) => (
  { id, label, enabled: true, why_not: null, input: [] }
));

/** An eval with its one gated task, and what was decided on it. */
function decidable(decision: Record<string, unknown> | null = null, team: Record<string, unknown> = {}) {
  return evalDocument(
    { status: "done", actions: [] },
    [taskRecord({ status: "held", actions: BUTTONS, decision })],
    [gateRecord(1, "held", null, { trials: [trialRecord("team", { quality: 0.5 }, team)] })],
  );
}

/** Stand in for the app's eval routes; `read` maps a path, with its query, to the body it answers. */
function app(read: Record<string, unknown>) {
  const made = {
    read: { [`${BASE}/reasons`]: { drafts: [], rounds: [] }, ...read } as Record<string, unknown>,
    sent: [] as unknown[],
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const { pathname, search } = new URL(String(input), "http://localhost");
    const asked = pathname.slice(pathname.indexOf("/refinement/")) + search;
    if (init?.method === "POST") {
      made.sent.push([asked, JSON.parse(String(init.body))]);
      return new Response(JSON.stringify(made.read[BASE]));
    }
    if (!(asked in made.read)) throw new Error(`unexpected fetch ${asked}`);
    const found = made.read[asked];
    return found instanceof Response ? found.clone() : new Response(JSON.stringify(found));
  }));
  return made;
}

/** The page once its eval is read. */
async function open(read: Record<string, unknown>, client?: ReturnType<typeof createQueryClient>) {
  const made = app(read);
  const { Wrapper } = liveWrapper(client);
  const page = render(<EvalPageView evalId={EVAL} />, { wrapper: Wrapper });
  await screen.findByRole("region", { name: TASK });
  return { made, page };
}

/** The part of the page that shows the task. */
function task() {
  return screen.getByRole("region", { name: TASK });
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

it("sends the repository the confirm step showed, once, also when it changed since", async () => {
  const { made } = await open({ [BASE]: decidable(), [`${BASE}/target`]: SHOWN });
  await userEvent.click(within(task()).getByRole("button", { name: "Accept (PR)" }));
  expect(await within(task()).findByText(/Opens a pull request on example-org\/notes \(private\)/)).toBeInTheDocument();

  made.read[`${BASE}/target`] = { repository: "someone-else/notes", visibility: "public" };
  await waitFor(() => expect(streamSubjects()).toContain(NOTICE));
  await act(async () => emitChange([NOTICE]));
  expect(within(task()).queryByText(/someone-else/)).not.toBeInTheDocument();

  await userEvent.dblClick(within(task()).getByRole("button", { name: "Open pull request" }));
  expect(made.sent).toEqual([[`${BASE}/tasks/${TASK_ID}/decision`, { action: "accept", repository: "example-org/notes" }]]);
});

it("asks once for a repository that is refused, on the app's own query client", async () => {
  const why = "The linked repository can't be reached.";
  const refused = new Response(JSON.stringify({ detail: why }), { status: 409 });
  await open({ [BASE]: decidable(), [`${BASE}/target`]: refused }, createQueryClient());
  await userEvent.click(within(task()).getByRole("button", { name: "Accept (PR)" }));
  expect(await within(task()).findByText(why, {}, { timeout: 5000 })).toBeInTheDocument();
  expect(vi.mocked(fetch).mock.calls.filter(([url]) => String(url).endsWith("/target"))).toHaveLength(1);
});

it.each([
  ["stopped before it had a score", { status: "exception", scores: [] }, 1],
  ["has a score", {}, 0],
])("warns before accepting a team task whose run %s", async (_name, team, warnings) => {
  await open({ [BASE]: decidable(null, team), [`${BASE}/target`]: SHOWN });
  await userEvent.click(within(task()).getByRole("button", { name: "Accept (PR)" }));
  await within(task()).findByRole("button", { name: "Open pull request" });
  expect(within(task()).queryAllByText("The team run didn't finish and has no score.")).toHaveLength(warnings);
});

it("shows why a decision failed beside the pull request it had before", async () => {
  await open({
    [BASE]: decidable({
      action: "accept", at: AT, state: "failed", error: { code: "balance", summary: "Your balance is too low to start a machine." },
      pull_request: "https://github.com/example-org/notes/pull/7", repository: "example-org/notes", branch: "eval", shared: [],
    }),
  });
  expect(within(task()).getByText(/Your balance is too low to start a machine\./)).toBeInTheDocument();
  expect(within(task()).getByRole("link", { name: "Pull request" })).toHaveAttribute("href", "https://github.com/example-org/notes/pull/7");
  expect(within(task()).queryByText("Accepted")).not.toBeInTheDocument();
});

it("keeps a dropped task's newest pull request, though a branch was pushed since", async () => {
  /** One push, with the pull request it opened or none. */
  const pushed = (number: number | null) => ({
    repository: "example-org/notes", branch: "eval", commit: "0123abc", unconfirmed: false,
    pull_request: number === null ? null : `https://github.com/example-org/notes/pull/${number}`,
  });
  await open({
    [BASE]: decidable({
      action: "drop", at: AT, state: "made", error: null, pull_request: null, repository: null, branch: null,
      shared: [pushed(7), pushed(8), pushed(null)],
    }),
  });
  expect(within(task()).getByText("Dropped")).toBeInTheDocument();
  expect(within(task()).getByRole("link", { name: "Pull request" })).toHaveAttribute("href", "https://github.com/example-org/notes/pull/8");
  await userEvent.click(within(task()).getByRole("button", { name: "Drop" }));
  expect(within(task()).getByText(/The pull request stays open\./)).toBeInTheDocument();
});

const HOSTILE = '<img src=x onerror="alert(1)">';

/** One file's answer: text, read whole unless said otherwise. */
function file(over: Record<string, unknown> = {}) {
  return { binary: false, truncated: false, text: HOSTILE, ...over };
}

it("shows a task file's text as text, and offers a download only of a whole one", async () => {
  const at = (path: string) => `${FILES}?${new URLSearchParams({ path })}`;
  const { page } = await open({
    [BASE]: decidable(),
    [FILES]: { files: ["cut.md", "data.bin", "instruction.md"].map((path) => ({ path, size: 40 })), missing: null },
    [at("instruction.md")]: file(),
    [at("cut.md")]: file({ truncated: true, text: "the first part" }),
    [at("data.bin")]: file({ binary: true, text: null }),
  });
  await userEvent.click(within(task()).getByRole("button", { name: "Files" }));
  const download = () => within(task()).queryByRole("button", { name: "Raw / download" });

  await waitFor(() => expect(page.container.querySelector("pre code")?.textContent).toBe(HOSTILE));
  expect(page.container.querySelector("img")).toBeNull();
  expect(download()).toBeInTheDocument();

  await userEvent.click(within(task()).getByRole("button", { name: /cut\.md/ }));
  expect(await within(task()).findByText("cut at 256 KB; no download of part of a file")).toBeInTheDocument();
  expect(download()).not.toBeInTheDocument();

  await userEvent.click(within(task()).getByRole("button", { name: /data\.bin/ }));
  expect(await within(task()).findByText("A binary file; not shown, so there is no download.")).toBeInTheDocument();
  expect(download()).not.toBeInTheDocument();
});
