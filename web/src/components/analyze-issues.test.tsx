import { QueryClient } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { customBenchmarkSource } from "@/data/run-groups-client";


import { emitChange, installFakeEventSource, LiveQueryProvider, streamSubjects } from "@/lib/live-events.test-support";

import { AnalyzeIssues } from "./analyze-issues";

const zero = vi.hoisted(() => ({ rows: undefined as unknown, asked: [] as string[][] }));
const navigation = vi.hoisted(() => ({ replace: vi.fn(), isAdmin: true }));
vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: "me" }, capabilities: { isAdmin: navigation.isAdmin } }) }));
vi.mock("@/data/chat-access", () => ({ useChatAccess: () => ({ known: true, shown: navigation.isAdmin, needsPick: false }) }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: navigation.replace }) }));
vi.mock("@/lib/zero-reads", () => ({
  useZeroImprovementIssues: (ids: string[]) => { zero.asked.push(ids); return zero.rows; },
}));

const BENCHMARK = "11111111-1111-4111-8111-111111111111";
const GROUP = "22222222-2222-4222-8222-222222222222";

/** An issue as `GET /improvement-issues` returns it. */
function wire(overrides: Record<string, unknown> = {}) {
  return {
    issue_id: "i1",
    state: "open",
    tasks: ["reviewer/ge-x540"],
    where: "agent_setup",
    change: "Test the failing edge before reporting",
    expect: "Fewer missed cases",
    configuration: null,
    origin_analysis_id: "a1",
    group_id: GROUP,
    first_seen_at: "2026-10-27T12:00:00Z",
    last_seen_at: "2026-10-28T12:00:00Z",
    dismissed_reason: null,
    dismissed_at: null,
    may_dismiss: true,
    verdicts: [],
    ...overrides,
  };
}

/** Answer the list with *issues*, and record what a dismissal posts. */
function serve(...issues: unknown[]) {
  const posted: { url: string; body: string }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      posted.push({ url, body: String(init.body) });
      return Response.json(wire({ state: "dismissed" }));
    }
    return Response.json(issues);
  }));
  return posted;
}

/** The panel inside a query client, fresh unless a rerender passes the same one. */
function panel(client = new QueryClient({ defaultOptions: { queries: { retry: false } } })): ReactNode {
  return <LiveQueryProvider client={client}><AnalyzeIssues source={customBenchmarkSource(BENCHMARK)} reports={[{ analysisId: "a1", status: "ready" }]} /></LiveQueryProvider>;
}

beforeEach(() => { installFakeEventSource(); zero.rows = undefined; zero.asked = []; navigation.isAdmin = true; navigation.replace.mockClear(); });
afterEach(() => { vi.unstubAllGlobals(); });

it("shows what was measured on an issue", async () => {
  serve(wire({ measured: [{
    comparison_id: "c1", group_id: "g2", baseline_group_id: "g1", measure: "reward", label: "Mean reward", verdict: "improved",
    tasks: 12, delta: 0.125, ci_low: 0.03, ci_high: 0.21, mde: 0.06, wins: 9, losses: 2,
  }] }));
  render(panel());
  expect(await screen.findByText("Mean reward: Improved")).toBeInTheDocument();
  expect(screen.getByText(/\+0\.125 \(\+0\.030 to \+0\.210\) · 12 tasks · 9 up, 2 down/)).toBeInTheDocument();
});

it("reads the list again when a verdict moves an issue, so its numbers arrive with the state", async () => {
  serve(wire());
  zero.rows = [{ issueId: "i1", state: "open", dismissedReason: null }];
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(panel(client));
  await screen.findByText(/1 open/);
  const reads = vi.mocked(fetch).mock.calls.length;

  zero.rows = [{ issueId: "i1", state: "resolved", dismissedReason: null }];
  view.rerender(panel(client));

  await waitFor(() => expect(vi.mocked(fetch).mock.calls.length).toBe(reads + 1));
});

it("reads the list again when Zero's first rows are already ahead of it", async () => {
  serve(wire());
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(panel(client));
  await screen.findByText(/1 open/);
  const reads = vi.mocked(fetch).mock.calls.length;

  zero.rows = [{ issueId: "i1", state: "resolved", dismissedReason: null }];
  view.rerender(panel(client));

  await waitFor(() => expect(vi.mocked(fetch).mock.calls.length).toBe(reads + 1));
});

it("opens Task QA on an agent setup issue", async () => {
  serve(wire());
  render(panel());
  await userEvent.click(await screen.findByRole("button", { name: "Refine in Task QA" }));
  const target = new URL(window.location.href);
  expect(target.searchParams.get("issue")).toBe("i1");
  expect(target.searchParams.get("view")).toBe("qa");
  // A router navigation would reload the page when the server answers from another build.
  expect(navigation.replace).not.toHaveBeenCalled();
});

it("offers no refinement of a task's own files, or to a reader without Task QA", async () => {
  serve(wire({ where: "grader" }));
  const { unmount } = render(panel());
  await screen.findByText("Test the failing edge before reporting");
  expect(screen.queryByRole("button", { name: "Refine in Task QA" })).toBeNull();
  unmount();
  navigation.isAdmin = false;
  serve(wire());
  render(panel());
  await screen.findByText("Test the failing edge before reporting");
  expect(screen.queryByRole("button", { name: "Refine in Task QA" })).toBeNull();
});

it("shows nothing on a benchmark with no issues", async () => {
  serve();
  const { container } = render(panel());
  await waitFor(() => expect(vi.mocked(fetch)).toHaveBeenCalled());
  expect(container).toBeEmptyDOMElement();
});

it("counts open and resolved issues and names the whole run when an issue has no tasks", async () => {
  serve(wire(), wire({ issue_id: "i2", state: "resolved", tasks: [], change: "Keep the cache warm", expect: null }));
  render(panel());
  expect(await screen.findByRole("heading", { name: "Issues · 1 open, 1 resolved" })).toBeInTheDocument();
  expect(screen.getByText(/agent setup · reviewer\/ge-x540/)).toBeInTheDocument();
  expect(screen.getByText(/Whole run/)).toBeInTheDocument();
  expect(screen.getByText("Expected: Fewer missed cases", { exact: false })).toBeInTheDocument();
});

it("lists the verdict trail with its evidence and run", async () => {
  serve(wire({ verdicts: [{ analysis_id: "a2", group_id: GROUP, verdict: "no_change", evidence: "The same miss came back", configuration: "codex", at: "2026-10-29T12:00:00Z" }] }));
  render(panel());
  expect(await screen.findByText("Verdicts (1)")).toBeInTheDocument();
  expect(screen.getByText("no change")).toBeInTheDocument();
  expect(screen.getByText("The same miss came back")).toBeInTheDocument();
  expect(screen.getByText(/run 22222222/, { selector: "span" })).toBeInTheDocument();
});

it("needs a reason to dismiss, and posts it", async () => {
  const posted = serve(wire());
  const user = userEvent.setup();
  render(panel());
  await user.click(await screen.findByRole("button", { name: "Dismiss" }));
  const confirm = screen.getByRole("button", { name: "Dismiss issue" });
  expect(confirm).toBeDisabled();
  await user.type(screen.getByLabelText("Reason for dismissing"), "  We tune the skill  ");
  await user.click(confirm);
  await waitFor(() => expect(posted).toHaveLength(1));
  expect(posted[0].url).toContain("/improvement-issues/i1/dismiss");
  expect(JSON.parse(posted[0].body)).toEqual({ reason: "We tune the skill" });
});

it("offers no dismiss to a reader who did not launch the analysis", async () => {
  serve(wire({ may_dismiss: false }));
  render(panel());
  await screen.findByRole("heading", { name: /Issues/ });
  expect(screen.queryByRole("button", { name: "Dismiss" })).not.toBeInTheDocument();
});

it("keeps dismissed issues in a collapsed list with their reasons", async () => {
  serve(wire(), wire({ issue_id: "i2", state: "dismissed", dismissed_reason: "Not our harness", change: "Pin the model" }));
  render(panel());
  const summary = await screen.findByText("Dismissed (1)");
  const list = summary.closest("details") as HTMLDetailsElement;
  expect(list.open).toBe(false);
  expect(within(list).getByText("Dismissed: Not our harness")).toBeInTheDocument();
  expect(screen.getByRole("heading", { name: "Issues · 1 open, 0 resolved" })).toBeInTheDocument();
});

it("lets the replica move a listed issue, and keeps the list while it is revoked", async () => {
  serve(wire());
  zero.rows = [{ issueId: "i1", state: "resolved", lastSeenAt: 0, dismissedReason: null, dismissedAt: null }];
  const { unmount } = render(panel());
  expect(await screen.findByRole("heading", { name: "Issues · 0 open, 1 resolved" })).toBeInTheDocument();
  expect(zero.asked.at(-1)).toEqual(["i1"]);
  unmount();
  zero.rows = { zeroReadRevokedAt: 1 };
  render(panel());
  expect(await screen.findByRole("heading", { name: "Issues · 1 open, 0 resolved" })).toBeInTheDocument();
});

it("shows no row of the previous source while another source loads", async () => {
  serve(wire());
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const shown = (benchmark: string) => <LiveQueryProvider client={client}><AnalyzeIssues source={customBenchmarkSource(benchmark)} reports={[{ analysisId: "a1", status: "ready" }]} /></LiveQueryProvider>;
  const view = render(shown(BENCHMARK));
  await screen.findByRole("heading", { name: "Issues · 1 open, 0 resolved" });
  vi.stubGlobal("fetch", vi.fn(() => new Promise(() => undefined)));

  view.rerender(shown("33333333-3333-4333-8333-333333333333"));

  await waitFor(() => expect(screen.queryByRole("heading", { name: /^Issues/ })).not.toBeInTheDocument());
});

it("reads the list again when a report's analysis changes, for issues kept just after it, and never on a timer", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    serve();
    render(panel());
    await waitFor(() => expect(vi.mocked(fetch)).toHaveBeenCalledTimes(1));

    serve(wire());
    await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
    expect(vi.mocked(fetch)).not.toHaveBeenCalled();
    expect(streamSubjects()).toEqual(["analysis:a1"]);
    await act(async () => { emitChange(["analysis:a1"]); });
    expect(await screen.findByRole("heading", { name: "Issues · 1 open, 0 resolved" })).toBeInTheDocument();

    expect(vi.mocked(fetch)).toHaveBeenCalledTimes(1);
  } finally {
    vi.useRealTimers();
  }
});

it("shows the API's reason when a dismissal is refused", async () => {
  serve(wire());
  render(panel());
  await userEvent.click(await screen.findByRole("button", { name: "Dismiss" }));
  await userEvent.type(screen.getByRole("textbox", { name: "Reason for dismissing" }), "Out of scope");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ detail: "only the analysis's launcher or an admin may dismiss its issue" }, { status: 403 })));

  await userEvent.click(screen.getByRole("button", { name: "Dismiss issue" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("only the analysis's launcher or an admin may dismiss its issue");
});
