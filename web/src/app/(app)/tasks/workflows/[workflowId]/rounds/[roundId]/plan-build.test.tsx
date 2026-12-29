import { focusManager } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as tracesApi from "@/data/traces-client";
import { saveBlob } from "@/lib/download";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { PlanPageView } from "./plan-page";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock("@/lib/download", () => ({ saveBlob: vi.fn() }));

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";
const ROUND = "shop-web-1";
const AT = "2026-12-23T10:00:00Z";
const NOTICE = `refinement:${WF}:${ROUND}`;
const LINK = "https://github.com/made-up/shop/pull/12";
const PATCH = "diff --git a/checkout.py b/checkout.py\n";

interface Shape {
  status?: string;
  /** How the plan, the build and the pull request stand. */
  steps?: readonly [string, string, string];
  failure?: string | { code?: string; summary: string } | null;
  actions?: unknown[];
  pull?: { state: "opened" | "failed" | "not_published"; url: string | null; files?: string[] } | null;
  kept?: { branch: boolean; patch: boolean };
}

/** An approved round's document in the service's record format. */
function roundDoc({ status = "pr_opened", steps = ["done", "done", "done"], failure = null, actions = [], pull = { state: "opened", url: LINK }, kept }: Shape = {}) {
  const reason = typeof failure === "string" ? { code: "made_up", summary: failure } : failure;
  return {
    format: 1,
    rounds: [{
      id: ROUND, kind: "lane", group: null, sources: [], workflow: WF, lane: "web", run: "run-0412", status,
      stages:["plan", "build", "pull_request"].map((label, position) => (
        { label, position, status: steps[position], started_at: steps[position] === "waiting" ? null : AT, ended_at: steps[position] === "done" ? AT : null }
      )),
      failure: reason,
      actions,
      ...(kept ? { kept: { notes: false, log: false, ...kept } } : {}),
    }],
    plans: [{ round: ROUND, versions: [{ version: 1, source: "approved", at: AT, withheld: null }], approved: 1, problem: null, actions: [] }],
    plan_texts: [{ round: ROUND, version: 1, text: "# Plan\nDo it.", points: [] }],
    comments: [],
    comment_texts: [],
    pull_requests: pull ? [{ round: ROUND, failure: pull.state === "failed" ? reason : null, at: AT, ...pull }] : [],
  };
}

/** A button as the service offers it. */
function offer(id: string, label: string, more: object = {}) {
  return { id, label, enabled: true, why_not: null, input: [], ...more };
}

/** The service's eval form for the round; the card reads only whether it offers a start. */
function evalForm(offered: boolean) {
  return {
    form: {
      source: { repository: "made-up/shop", commit: "a".repeat(40) },
      folders: ["skills/checkout"],
      cut: false,
      rubric: { available: false, default: false },
      counts: { findings: 0, causes: 0, worked: 0, sessions: 1 },
      fields: [],
      roles: [],
      runs: [{ needs_time_limit: false }],
      running: [],
      newer_round: null,
      refused: offered ? null : { summary: "The refinement is being revised." },
      actions: offered ? [offer("start", "Start eval")] : [],
    },
  };
}

/** Stand in for the app's round, pull request, patch, retry and eval form routes. */
function app(first: Shape = {}) {
  const made = { patch: async () => new Response(PATCH), doc: roundDoc(first), reads: 0, asked: 0, standing: { status: 200, state: "open" }, pressed: [] as string[], offered: false, offers: 0 };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const { pathname } = new URL(String(input), "http://localhost");
    const [, tail] = pathname.split(`/refinement/workflows/${WF}/rounds/${ROUND}`);
    const asked = `${init?.method ?? "GET"} ${tail ?? pathname}`;
    if (asked === "GET ") {
      made.reads += 1;
      return new Response(JSON.stringify(made.doc));
    }
    if (asked === "GET /pull-request") {
      made.asked += 1;
      return new Response(JSON.stringify({ state: made.standing.state }), { status: made.standing.status });
    }
    if (asked === "GET /patch") return made.patch();
    if (asked === "GET /eval-form") {
      made.offers += 1;
      return new Response(JSON.stringify(evalForm(made.offered)));
    }
    if (asked === "POST /build/retry" || asked === "POST /pull-request/retry") {
      made.pressed.push(tail);
      return new Response(JSON.stringify(made.doc));
    }
    throw new Error(`unexpected fetch ${asked}`);
  }));
  return made;
}

/** The app's own read of the workflow's folder. */
function folder(owner: string = USER) {
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
    folder_id: WF, owner_id: owner, name: "shop", created_at: AT, groups: [], refinement: { repository: null },
  });
}

/** Mount the page inside the tab's live stream, and give its Build card. */
async function card() {
  const { Wrapper } = liveWrapper();
  render(<PlanPageView workflowId={WF} roundId={ROUND} />, { wrapper: Wrapper });
  return screen.findByRole("region", { name: "Build" });
}

/** Tell the page that the round changed, and wait until it has read it again. */
async function notice(made: ReturnType<typeof app>) {
  await waitFor(() => expect(streamSubjects()).toContain(NOTICE));
  const before = made.reads;
  act(() => emitChange([NOTICE]));
  await waitFor(() => expect(made.reads).toBeGreaterThan(before));
}

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  folder();
});

afterEach(() => {
  cleanup();
  focusManager.setFocused(undefined);
  window.localStorage.clear();
  vi.clearAllMocks();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

// Break: no card, or one that keeps its own copy of the round, so a notice never reaches it.
it("shows the build's steps, then the pull request once the round's notice says it is open", async () => {
  const made = app({ status: "building", steps: ["done", "running", "waiting"], pull: null });
  const build = await card();
  expect(within(build).getAllByRole("listitem").map((step) => step.textContent)).toEqual([
    expect.stringMatching(/^Plan done /), expect.stringMatching(/^Build running, started /), "Pull request waiting",
  ]);
  expect(within(build).queryByRole("link")).toBeNull();
  expect(made.asked).toBe(0);

  made.doc = roundDoc();
  await notice(made);

  expect(await within(build).findByRole("link", { name: "Pull request #12" })).toHaveAttribute("href", LINK);
  expect(await within(build).findByText("Open")).toBeInTheDocument();
});

// Break: any stored string made a link, or asked about.
it.each(["https://github.com.example.org/made-up/shop/pull/12", "javascript:alert(1)", "https://github.com/made-up/shop/issues/12", "https://github.com/made-up/shop/pull/0"])(
  "links no address that is not a GitHub pull request: %s",
  async (url) => {
    const made = app({ pull: { state: "opened", url } });
    const build = await card();
    expect(within(build).queryByRole("link")).toBeNull();
    expect(made.asked).toBe(0);
  },
);

// Break: a merged pull request asked about again, an open one not asked on focus, or a failed ask shown as a state.
it("asks how the pull request stands on focus until it is merged, and says when it isn't known", async () => {
  const made = app();
  const build = await card();
  await within(build).findByText("Open");

  made.standing = { status: 503, state: "open" };
  act(() => focusManager.setFocused(false));
  act(() => focusManager.setFocused(true));
  expect(await within(build).findByText("State not known")).toBeInTheDocument();
  expect(within(build).getByRole("link", { name: "Pull request #12" })).toBeInTheDocument();

  made.standing = { status: 200, state: "merged" };
  act(() => focusManager.setFocused(false));
  act(() => focusManager.setFocused(true));
  await within(build).findByText("Merged");
  const asked = made.asked;
  await notice(made);
  act(() => focusManager.setFocused(false));
  act(() => focusManager.setFocused(true));
  expect(made.asked).toBe(asked);
});

// Break: a button drawn from the status, no word of what it costs, or a press that leaves the round unread.
it("draws Retry the build from its offer, with what it costs, and reads the round again after it", async () => {
  const again = "The approved plan is built again from the start.";
  const made = app({
    status: "build_failed", steps: ["done", "failed", "waiting"], failure: "Its machine stopped answering.", pull: null,
    actions: [offer("retry_build", "Retry the build", { note: { code: "builds_again", summary: again } })],
  });
  const build = await card();
  expect(within(build).getByText("Its machine stopped answering.")).toBeInTheDocument();
  expect(within(build).getByText(again)).toBeInTheDocument();
  expect(within(build).getByText(again)).toHaveClass("text-warn");
  expect(within(build).getByText(/^Building runs on a new machine\..*the model runs on your saved/)).toBeInTheDocument();
  expect(within(build).queryByRole("button", { name: /pull request/i })).toBeNull();

  const before = made.reads;
  await userEvent.click(within(build).getByRole("button", { name: "Retry the build" }));
  await waitFor(() => expect(made.reads).toBeGreaterThan(before));
  expect(made.pressed).toEqual(["/build/retry"]);
});

// Break: the second button missing, the build's cost line under it, or a kept branch left unsaid.
it("opens the pull request again without saying that a model runs", async () => {
  const made = app({
    status: "pr_failed", steps: ["done", "done", "failed"],
    failure: { code: "pr_refused", summary: "GitHub refused the pull request." },
    pull: { state: "failed", url: null }, kept: { branch: true, patch: false },
    actions: [offer("retry_pull_request", "Retry the pull request")],
  });
  const build = await card();
  expect(within(build).getByText("GitHub refused the pull request.")).toBeInTheDocument();
  expect(within(build).queryByRole("link", { name: "Settings → Repositories" })).toBeNull();
  expect(within(build).getByText("The build's branch is kept.")).toBeInTheDocument();
  expect(within(build).getByText("The build's branch is kept.")).toHaveClass("text-ok");
  expect(within(build).getByText("Opening the pull request runs on a new machine. Its time is charged to your balance. No model runs.")).toBeInTheDocument();
  expect(within(build).queryByRole("button", { name: "Retry the build" })).toBeNull();

  await userEvent.click(within(build).getByRole("button", { name: "Retry the pull request" }));
  await waitFor(() => expect(made.pressed).toEqual(["/pull-request/retry"]));
});

it.each([USER, "other"])("shows a failed lane pull request without a saved pin (owner %s)", async (owner) => {
  folder(owner);
  const summary = "The linked repository can't be reached.";
  const made = app({
    status: "pr_failed", steps: ["done", "done", "failed"], failure: { code: "repository", summary },
    pull: { state: "failed", url: null },
  });
  const build = within(await card());
  expect(build.getByText(summary)).toBeInTheDocument();
  const settings = build.queryByRole("link", { name: "Settings → Repositories" });
  if (owner === USER) expect(settings).toHaveAttribute("href", "/settings?section=repositories");
  else expect(settings).toBeNull();
  expect(build.queryByRole("link", { name: "The workflow's repository" })).toBeNull();
  expect(screen.queryByText("Saved repository")).toBeNull();
  expect(made.asked).toBe(0);
  expect(made.pressed).toEqual([]);
});

it.each([USER, "other"])("shows GitHub App permission failure on a master build (owner %s)", async (owner) => {
  folder(owner);
  const summary = "The GitHub App may not push to this repository yet.";
  const made = app({
    status: "build_failed", steps: ["done", "failed", "waiting"], failure: { code: "app_permission", summary }, pull: null,
  });
  Object.assign(made.doc.rounds[0], { kind: "master", lane: null, run: null, group: 2 });
  const build = within(await card());
  expect(screen.getByRole("heading", { name: "Master plan of group 2" })).toBeInTheDocument();
  expect(build.getByText(summary)).toBeInTheDocument();
  const settings = build.queryByRole("link", { name: "Settings → Repositories" });
  if (owner === USER) expect(settings).toHaveAttribute("href", "/settings?section=repositories");
  else expect(settings).toBeNull();
});

// Break: an unpublished build shown as a raw word with no reason, or a download where nothing is kept.
it("says why a build was not published, and offers its patch only where one is kept", async () => {
  const made = app({ status: "not_published", steps: ["done", "done", "skipped"], pull: { state: "not_published", url: null, files: [".github/workflows/ci.yml"] } });
  const build = await card();
  expect(screen.getByText("Not published")).toBeInTheDocument();
  expect(within(build).getByText("It changes workflow files, which the app may not push. The final build was not pushed.")).toBeInTheDocument();
  expect(within(build).getByText(".github/workflows/ci.yml")).toBeInTheDocument();
  expect(within(build).queryByRole("button", { name: "Download the change" })).toBeNull();

  made.doc = roundDoc({ status: "not_published", steps: ["done", "done", "skipped"], pull: { state: "not_published", url: null, files: [] }, kept: { branch: true, patch: true } });
  await notice(made);
  expect(await within(build).findByText("Workflow files changed in the repository since the build, and the app may not push them. The final build was not pushed.")).toBeInTheDocument();

  await userEvent.click(within(build).getByRole("button", { name: "Download the change" }));
  await waitFor(() => expect(saveBlob).toHaveBeenCalledWith(`${ROUND}.patch`, expect.anything()));
  const [, saved] = vi.mocked(saveBlob).mock.calls[0];
  await expect(saved.text()).resolves.toBe(PATCH);
});

it("retries the kept patch after 404 and 503 and saves only the successful download", async () => {
  const user = userEvent.setup();
  const made = app({ status: "pr_failed", steps: ["done", "done", "failed"], pull: { state: "failed", url: null }, kept: { branch: true, patch: true } });
  const build = within(await card());
  const download = build.getByRole("button", { name: "Download the change" });
  for (const status of [404, 503]) {
    const reply = Promise.withResolvers<Response>();
    made.patch = () => reply.promise;
    await user.click(download);
    expect(await build.findByRole("button", { name: "Downloading…" })).toBeDisabled();
    expect(build.queryByRole("alert")).toBeNull();
    reply.resolve(Response.json({ detail: status === 404 ? "Patch not found" : "Refinement is unavailable. Try again later." }, { status }));
    expect(await build.findByRole("alert")).toHaveTextContent("Could not download the change. Try again.");
    expect(download).toBeEnabled();
    expect(saveBlob).not.toHaveBeenCalled();
  }
  made.patch = async () => new Response(PATCH);
  await user.click(download);
  await waitFor(() => expect(saveBlob).toHaveBeenCalledTimes(1));
  expect(build.queryByRole("alert")).toBeNull();
  const [name, file] = vi.mocked(saveBlob).mock.calls[0];
  expect(name).toBe(`${ROUND}.patch`);
  await expect(file.text()).resolves.toBe(PATCH);
  expect(vi.mocked(fetch).mock.calls.filter(([url]) => String(url).endsWith("/patch"))).toEqual(
    Array(3).fill([`/api/ge/refinement/workflows/${WF}/rounds/${ROUND}/patch`, { cache: "no-store" }]),
  );
});

// Break: no way from a build to its eval form, or a link that stays once the service stops offering an eval.
it("gives the owner Make an eval for as long as the service offers one", async () => {
  const made = app();
  made.offered = true;
  const build = await card();
  expect(await within(build).findByRole("link", { name: "Make an eval" })).toHaveAttribute("href", `/tasks/workflows/${WF}/rounds/${ROUND}/eval`);

  made.offered = false;
  await notice(made);
  await waitFor(() => expect(within(build).queryByRole("link", { name: "Make an eval" })).toBeNull());
});

// Break: an owner's button or the patch shown to someone who only reads.
it("gives someone who only reads the card and no button", async () => {
  vi.restoreAllMocks();
  folder("someone-else");
  const made = app({ status: "pr_failed", steps: ["done", "done", "failed"], pull: { state: "failed", url: null }, kept: { branch: true, patch: true }, actions: [offer("retry_pull_request", "Retry the pull request")] });
  const build = await card();
  expect(within(build).getByText("The build's branch and patch are kept.")).toBeInTheDocument();
  expect(within(build).queryByRole("button")).toBeNull();
  expect(made.offers).toBe(0);
});

// Break: Pull request running implies an active GitHub operation when no PR result is recorded.
it("labels a running pull request step unconfirmed on Build", async () => {
  const made = app({ status: "pr_opening", steps: ["done", "done", "running"], pull: null });
  made.doc.rounds[0].stages[2].started_at = null;
  const build = await card();
  expect(within(build).getByText("Pull request status unconfirmed")).toHaveClass("text-accent");
  expect(build).not.toHaveTextContent(/Opening the PR|Pull request running/);
});

it("shows one shared cost line when both retry buttons are offered", async () => {
  app({
    status: "pr_failed",
    steps: ["done", "done", "failed"],
    failure: { code: "pr_refused", summary: "GitHub refused the pull request." },
    pull: { state: "failed", url: null },
    actions: [offer("retry_build", "Retry the build"), offer("retry_pull_request", "Retry the pull request")],
  });
  const build = await card();
  expect(within(build).getByRole("button", { name: "Retry the build" })).toBeEnabled();
  expect(within(build).getByRole("button", { name: "Retry the pull request" })).toBeEnabled();
  const costLines = within(build).getAllByText(/runs on a new machine/i);
  expect(costLines).toHaveLength(1);
  expect(costLines[0]).toHaveTextContent(/only building runs a model/i);
  const credentials = within(costLines[0]).getByRole("link", { name: "key or sign-in" });
  expect(credentials).toHaveClass("text-accent");
  expect(credentials).toHaveAttribute("href", "/settings");
});
