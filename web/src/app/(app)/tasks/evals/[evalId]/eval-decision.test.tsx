import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { refinementKeys } from "@/data/refinement-client";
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
const SHOWN = { repository: "example-org/notes", visibility: "private", repository_id: 101 };
const TARGET = `${BASE}/target`;
const DECIDE = `${BASE}/tasks/${TASK_ID}/decision`;
const TARGET_KEY = refinementKeys.target(USER, EVAL, TASK_ID);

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
      const reply = made.read[asked];
      return reply instanceof Response ? reply.clone() : new Response(JSON.stringify(made.read[BASE]));
    }
    if (!(asked in made.read)) throw new Error(`unexpected fetch ${asked}`);
    const found = await made.read[asked];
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

it.each([
  ["accept", "Accept (PR)", "Open pull request"],
  ["take", "Take (branch)", "Push branch"],
])("sends the confirmed repository and ID once for %s despite a later eval notice", async (action, start, send) => {
  const { made } = await open({ [BASE]: decidable(), [`${BASE}/target`]: SHOWN });
  await userEvent.click(within(task()).getByRole("button", { name: start }));
  expect(await within(task()).findByText(/(?:Opens a pull request|Pushes this task to a branch) on example-org\/notes \(private\)/)).toBeInTheDocument();

  made.read[`${BASE}/target`] = { repository: "someone-else/notes", visibility: "public", repository_id: 202 };
  await waitFor(() => expect(streamSubjects()).toContain(NOTICE));
  await act(async () => emitChange([NOTICE]));
  expect(within(task()).queryByText(/someone-else/)).not.toBeInTheDocument();

  await userEvent.dblClick(within(task()).getByRole("button", { name: send }));
  expect(made.sent).toEqual([[DECIDE, { action, repository: "example-org/notes", repository_id: 101 }]]);
});

it("keeps the displayed target across a same-name replacement and reads anew after Back", async () => {
  const client = createQueryClient();
  const { made } = await open({ [BASE]: decidable(), [TARGET]: SHOWN }, client);
  await userEvent.click(within(task()).getByRole("button", { name: "Accept (PR)" }));
  await within(task()).findByRole("button", { name: "Open pull request" });
  expect(task()).toHaveTextContent("Repository ID 101");
  made.read[TARGET] = { ...SHOWN, repository_id: 202, visibility: "internal" };
  await act(async () => client.refetchQueries({ queryKey: TARGET_KEY }));
  expect(client.getQueryData(TARGET_KEY)).toMatchObject({ repository_id: 202 });
  expect(task()).toHaveTextContent("example-org/notes (private)");
  expect(task()).toHaveTextContent("Repository ID 101");
  await userEvent.click(within(task()).getByRole("button", { name: "Open pull request" }));
  await within(task()).findByRole("button", { name: "Accept (PR)" });
  expect(made.sent).toEqual([[DECIDE, { action: "accept", repository: "example-org/notes", repository_id: 101 }]]);

  await userEvent.click(within(task()).getByRole("button", { name: "Take (branch)" }));
  await within(task()).findByRole("button", { name: "Push branch" });
  expect(task()).toHaveTextContent("example-org/notes (internal)");
  expect(task()).toHaveTextContent("Repository ID 202");
  await userEvent.click(within(task()).getByRole("button", { name: "Back" }));
  made.read[TARGET] = { ...SHOWN, repository: "example-org/renamed", repository_id: 202 };
  await userEvent.click(within(task()).getByRole("button", { name: "Take (branch)" }));
  await userEvent.click(await within(task()).findByRole("button", { name: "Push branch" }));
  expect(made.sent[1]).toEqual([DECIDE, { action: "take", repository: "example-org/renamed", repository_id: 202 }]);
});

it.each([undefined, null, 0, -1, 1.5, "101", true, 9007199254740992])("offers Retry without publication for ID %s", async (repository_id) => {
  const { made } = await open({ [BASE]: decidable(), [TARGET]: { ...SHOWN, repository_id } });
  await userEvent.click(within(task()).getByRole("button", { name: "Take (branch)" }));
  await waitFor(() => expect(task()).not.toHaveTextContent("Reading the repository"));
  expect(within(task()).queryByRole("button", { name: "Push branch" })).toBeNull();
  expect(made.sent).toEqual([]);
  made.read[TARGET] = SHOWN;
  await userEvent.click(within(task()).getByRole("button", { name: "Retry" }));
  await userEvent.click(await within(task()).findByRole("button", { name: "Push branch" }));
  expect(made.sent).toEqual([[DECIDE, { action: "take", repository: "example-org/notes", repository_id: 101 }]]);
});

it("never offers a cached target when the new read is pending or refused", async () => {
  const client = createQueryClient();
  const fresh = Promise.withResolvers<Response>();
  const { made } = await open({ [BASE]: decidable(), [TARGET]: fresh.promise }, client);
  client.setQueryData(TARGET_KEY, SHOWN);
  await userEvent.click(within(task()).getByRole("button", { name: "Accept (PR)" }));
  expect(task()).not.toHaveTextContent("example-org/notes");
  expect(within(task()).queryByRole("button", { name: "Open pull request" })).toBeNull();
  const why = "The linked repository can't be reached.";
  fresh.resolve(new Response(JSON.stringify({ detail: why }), { status: 409 }));
  await within(task()).findByText(why);
  expect(within(task()).queryByRole("button", { name: "Open pull request" })).toBeNull();
  expect(made.sent).toEqual([]);
});

it("withdraws confirmation after a refused refresh and requires a new target on Retry", async () => {
  const client = createQueryClient();
  const { made } = await open({ [BASE]: decidable(), [TARGET]: SHOWN }, client);
  await userEvent.click(within(task()).getByRole("button", { name: "Accept (PR)" }));
  await within(task()).findByRole("button", { name: "Open pull request" });
  expect(task()).toHaveTextContent("Repository ID 101");
  const why = "The linked repository can't be reached.";
  made.read[TARGET] = new Response(JSON.stringify({ detail: why }), { status: 409 });
  await act(async () => client.refetchQueries({ queryKey: TARGET_KEY }));
  await waitFor(() => expect(task()).not.toHaveTextContent("Repository ID 101"));
  expect(within(task()).queryByRole("button", { name: "Open pull request" })).toBeNull();
  expect(within(task()).getByRole("alert")).toHaveTextContent(why);
  made.read[TARGET] = { ...SHOWN, repository_id: 202 };
  await userEvent.click(within(task()).getByRole("button", { name: "Retry" }));
  await within(task()).findByRole("button", { name: "Open pull request" });
  expect(task()).toHaveTextContent("Repository ID 202");
  expect(made.sent).toEqual([]);
});

it("discards a late target after switching viewers", async () => {
  const late = Promise.withResolvers<typeof SHOWN>();
  const { made } = await open({ [BASE]: decidable(), [TARGET]: late.promise });
  await userEvent.click(within(task()).getByRole("button", { name: "Accept (PR)" }));
  await within(task()).findByText("Reading the repository…");
  act(() => identityStore.setIdentity(identityStore.PRESETS.lab));
  await screen.findByRole("region", { name: TASK });
  made.read[TARGET] = { ...SHOWN, repository_id: 202 };
  await userEvent.click(within(task()).getByRole("button", { name: "Take (branch)" }));
  await within(task()).findByRole("button", { name: "Push branch" });
  await act(async () => late.resolve(SHOWN));
  expect(task()).toHaveTextContent("Repository ID 202");
  expect(task()).not.toHaveTextContent("Repository ID 101");
  await userEvent.click(within(task()).getByRole("button", { name: "Push branch" }));
  expect(made.sent).toEqual([[DECIDE, { action: "take", repository: "example-org/notes", repository_id: 202 }]]);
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
  expect(within(task()).getByRole("link", { name: "Earlier pull request" })).toHaveAttribute("href", "https://github.com/example-org/notes/pull/7");
  expect(within(task()).queryByText("Accepted")).not.toBeInTheDocument();
});

const OLD = "https://github.com/example-org/notes/pull/7";
const NEW = "https://github.com/example-org/notes/pull/8";

/** A publication receipt can outlive the decision that opened its pull request. */
function pushed(link: string | null) {
  return { repository: "example-org/notes", branch: "eval", commit: "0123abc", unconfirmed: false, pull_request: link };
}

it.each([
  ["accept", "started", null, "Opening the pull request…"],
  ["accept", "started", OLD, "Opening the pull request…"],
  ["accept", "unconfirmed", null, "It may not have gone through."],
  ["take", "made", null, "Branch eval on example-org/notes"],
  ["take", "made", OLD, "Branch eval on example-org/notes"],
  ["accept", "made", null, "Accepted"],
  ["accept", "made", "javascript:alert(1)", "Accepted"],
])("separates history for %s %s with direct link %s", async (action, state, pull_request, status) => {
  await open({
    [BASE]: decidable({
      action, at: AT, state, error: null, pull_request, repository: "example-org/notes", branch: "eval",
      shared: [pushed(OLD), pushed("http://example.com"), pushed("https://name@example.com"), pushed(null)],
    }),
  });
  expect(task()).toHaveTextContent(status!);
  expect(within(task()).getAllByRole("link").map((link) => [link.textContent, link.getAttribute("href")]))
    .toEqual([["Earlier pull request", OLD]]);
});

it("shows the completed Accept's direct link once, apart from older receipts", async () => {
  await open({
    [BASE]: decidable({
      action: "accept", at: AT, state: "made", error: null, pull_request: NEW, repository: "example-org/notes", branch: "eval",
      shared: [pushed(OLD), pushed(NEW), pushed(OLD)],
    }),
  });
  expect(within(task()).getByRole("link", { name: "Pull request" })).toHaveAttribute("href", NEW);
  expect(within(task()).getByRole("link", { name: "Earlier pull request" })).toHaveAttribute("href", OLD);
});

it("keeps earlier links newest first through Drop and a refused publication", async () => {
  const why = "The eval's files are no longer kept.";
  const { made } = await open({
    [BASE]: decidable({
      action: "drop", at: AT, state: "made", error: null, pull_request: null, repository: null, branch: null,
      shared: [pushed(OLD), pushed(NEW), pushed(null)],
    }),
    [TARGET]: SHOWN,
  });
  expect(within(task()).getByText("Dropped")).toBeInTheDocument();
  expect(within(task()).getAllByRole("link", { name: "Earlier pull request" }).map((a) => a.getAttribute("href"))).toEqual([NEW, OLD]);
  await userEvent.click(within(task()).getByRole("button", { name: "Drop" }));
  expect(within(task()).getByText(/The pull request stays open\./)).toBeInTheDocument();
  await userEvent.click(within(task()).getByRole("button", { name: "Drop task" }));
  await within(task()).findByRole("button", { name: "Accept (PR)" });
  expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).endsWith("/target"))).toBe(false);
  expect(made.sent).toEqual([[DECIDE, { action: "drop" }]]);
  made.read[DECIDE] = new Response(JSON.stringify({ detail: why }), { status: 409 });
  await userEvent.click(within(task()).getByRole("button", { name: "Accept (PR)" }));
  await userEvent.click(await within(task()).findByRole("button", { name: "Open pull request" }));
  expect(await within(task()).findByRole("alert")).toHaveTextContent(why);
  expect(within(task()).getAllByRole("link", { name: "Earlier pull request" }).map((a) => a.getAttribute("href"))).toEqual([NEW, OLD]);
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

/** A setup draft task offered by a finished team eval. */
function setupEval(decision: Record<string, unknown> | null = null, actionOver: Record<string, unknown> = {}) {
  const label = decision?.branch ? "Retry setup PR" : "Push setup PR";
  return evalDocument(
    { status: "done", actions: [] },
    [
      taskRecord({
        status: "setup_draft",
        setup: { missing: 2, next: 1 },
        actions: [{ id: "setup", label, enabled: true, why_not: null, input: [], ...actionOver }],
        decision,
      }),
    ],
  );
}

it("confirms repository and ID with unscored wording before sending a setup PR once", async () => {
  const { made } = await open({ [BASE]: setupEval(), [TARGET]: SHOWN });
  await userEvent.click(within(task()).getByRole("button", { name: "Push setup PR" }));
  expect(
    await within(task()).findByText(
      /Opens an unscored setup pull request on example-org\/notes \(private\) for this team setup draft\. It is not a passing eval\./,
    ),
  ).toBeInTheDocument();
  expect(task()).toHaveTextContent("Repository ID 101");
  expect(task()).toHaveTextContent(/Unscored setup scaffold only/);
  expect(within(task()).queryByText(/Accepted/)).not.toBeInTheDocument();

  made.read[TARGET] = { repository: "someone-else/notes", visibility: "public", repository_id: 202 };
  await waitFor(() => expect(streamSubjects()).toContain(NOTICE));
  await act(async () => emitChange([NOTICE]));
  expect(within(task()).queryByText(/someone-else/)).not.toBeInTheDocument();

  await userEvent.dblClick(within(task()).getByRole("button", { name: "Open setup pull request" }));
  expect(made.sent).toEqual([[DECIDE, { action: "setup", repository: "example-org/notes", repository_id: 101 }]]);
});

it("shows started, branch_taken retry, unconfirmed resume, files_lost refusal, and unscored made setup PR states", async () => {
  const branchTaken =
    "The branch has different commits. Review them on GitHub and rename the branch to keep the work before retrying.";
  const first = await open({
    [BASE]: setupEval({
      action: "setup",
      at: AT,
      state: "failed",
      error: { code: "branch_taken", summary: branchTaken },
      pull_request: null,
      repository: "example-org/notes",
      branch: "eval-setup",
      shared: [pushed(OLD)],
    }),
    [TARGET]: SHOWN,
  });
  expect(within(task()).getByText(branchTaken)).toBeInTheDocument();
  expect(within(task()).getByRole("link", { name: "Earlier pull request" })).toHaveAttribute("href", OLD);
  const filesLost = "The eval's files are no longer kept.";
  first.made.read[DECIDE] = new Response(JSON.stringify({ detail: filesLost }), { status: 409 });
  await userEvent.click(within(task()).getByRole("button", { name: "Retry setup PR" }));
  await userEvent.click(await within(task()).findByRole("button", { name: "Open setup pull request" }));
  expect(await within(task()).findByRole("alert")).toHaveTextContent(filesLost);
  expect(within(task()).getByRole("link", { name: "Earlier pull request" })).toHaveAttribute("href", OLD);
  cleanup();

  await open({
    [BASE]: setupEval({
      action: "setup",
      at: AT,
      state: "started",
      error: null,
      pull_request: null,
      repository: "example-org/notes",
      branch: "eval-setup",
      shared: [],
    }),
  });
  expect(within(task()).getByRole("status")).toHaveTextContent("Opening the setup pull request…");
  cleanup();

  await open({
    [BASE]: setupEval({
      action: "setup",
      at: AT,
      state: "unconfirmed",
      error: null,
      pull_request: null,
      repository: "example-org/notes",
      branch: "eval-setup",
      shared: [pushed(OLD)],
    }),
  });
  expect(within(task()).getByRole("status")).toHaveTextContent("It may not have gone through.");
  expect(within(task()).getByRole("button", { name: "Retry setup PR" })).toBeEnabled();
  cleanup();

  await open({
    [BASE]: evalDocument(
      { status: "done", actions: [] },
      [
        taskRecord({
          status: "setup_draft",
          setup: { missing: 2, next: 1 },
          actions: [],
          decision: {
            action: "setup",
            at: AT,
            state: "made",
            error: null,
            pull_request: NEW,
            repository: "example-org/notes",
            branch: "eval-setup",
            shared: [pushed(OLD), pushed(NEW)],
          },
        }),
      ],
    ),
  });
  const status = within(task()).getByRole("status");
  expect(status).toHaveTextContent("Setup PR (unscored)");
  expect(status).not.toHaveTextContent("Accepted");
  expect(status.className).toContain("text-warn");
  expect(status.className).not.toContain("text-ok");
  expect(within(task()).getByRole("link", { name: "Setup pull request" })).toHaveAttribute("href", NEW);
  expect(within(task()).getByRole("link", { name: "Earlier pull request" })).toHaveAttribute("href", OLD);
});

it("shows disabled why_not text for a setup button that cannot run", async () => {
  const why = "A cancelled eval cannot open a setup PR.";
  await open({ [BASE]: setupEval(null, { enabled: false, why_not: why }) });
  expect(within(task()).getByRole("button", { name: "Push setup PR" })).toBeDisabled();
  expect(within(task()).getByText(why)).toBeInTheDocument();
});

it("filters test files and hides Copy and Download for withheld task file text", async () => {
  const at = (path: string) => `${FILES}?${new URLSearchParams({ path })}`;
  const { page } = await open({
    [BASE]: decidable(),
    [FILES]: {
      files: ["instruction.md", "tests/test_outputs.py", "withheld.txt"].map((path) => ({ path, size: 40 })),
      missing: null,
    },
    [at("instruction.md")]: file({ text: "# Guide" }),
    [at("tests/test_outputs.py")]: file({ text: "assert 1 == 1" }),
    [at("withheld.txt")]: file({ binary: false, truncated: false, text: null }),
  });
  await userEvent.click(within(task()).getByRole("button", { name: "Files" }));
  await waitFor(() => expect(page.container.querySelector("pre code")?.textContent).toBe("# Guide"));

  await userEvent.click(within(task()).getByRole("button", { name: "Tests (1)" }));
  await waitFor(() => expect(page.container.querySelector("pre code")?.textContent).toBe("assert 1 == 1"));
  expect(within(task()).queryByRole("button", { name: /instruction\.md/ })).toBeNull();

  await userEvent.click(within(task()).getByRole("button", { name: "All files (3)" }));
  await userEvent.click(within(task()).getByRole("button", { name: /withheld\.txt/ }));
  expect(
    await within(task()).findByText("This file's text is withheld and cannot be shown or downloaded."),
  ).toBeInTheDocument();
  expect(within(task()).queryByRole("button", { name: "Copy" })).toBeNull();
  expect(within(task()).queryByRole("button", { name: "Raw / download" })).toBeNull();
});
