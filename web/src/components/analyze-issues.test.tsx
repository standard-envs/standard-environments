import { QueryClient } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { customBenchmarkSource } from "@/data/run-groups-client";


import { emitChange, installFakeEventSource, LiveQueryProvider, streamSubjects } from "@/lib/live-events.test-support";

import { AnalyzeIssues } from "./analyze-issues";

const navigation = vi.hoisted(() => ({ replace: vi.fn(), isAdmin: true, canRefine: true }));
vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: "me" }, capabilities: { isAdmin: navigation.isAdmin } }) }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: navigation.replace }) }));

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
  return <LiveQueryProvider client={client}><AnalyzeIssues source={customBenchmarkSource(BENCHMARK)} canRefine={navigation.canRefine} reports={[{ analysisId: "a1", status: "ready" }]} /></LiveQueryProvider>;
}

beforeEach(() => { installFakeEventSource(); navigation.isAdmin = true; navigation.canRefine = true; navigation.replace.mockClear(); });
afterEach(() => { vi.unstubAllGlobals(); });

it("keeps issue counts visible when the reader folds the scrolling list", async () => {
  serve(wire(), wire({ issue_id: "i2", state: "resolved", change: "Keep the cache warm" }));
  render(panel());
  const heading = await screen.findByRole("heading", { name: "Issues · 1 open, 1 resolved" });
  const toggle = within(heading).getByRole("button");
  const change = screen.getByText("Keep the cache warm");
  expect(change.closest(".overflow-y-auto")).toHaveClass("max-h-[28rem]");
  await userEvent.click(toggle);
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  expect(heading).toBeVisible();
  expect(change).not.toBeVisible();
  await userEvent.click(toggle);
  expect(change).toBeVisible();
  expect(screen.getAllByRole("button", { name: "Dismiss" })).toHaveLength(2);
});

it("tabs from the Issues heading into the scrolling list without actions or verdicts", async () => {
  navigation.isAdmin = false;
  navigation.canRefine = false;
  serve(wire({ may_dismiss: false }));
  const user = userEvent.setup();
  render(panel());
  const issues = await screen.findByRole("region", { name: "Issues" });
  const toggle = within(issues).getByRole("button");
  toggle.focus();
  await user.tab();
  expect(within(issues).getByRole("list").closest(".overflow-y-auto")).toHaveFocus();
  await user.tab({ shift: true });
  expect(toggle).toHaveFocus();
});

it("shows what was measured on an issue", async () => {
  serve(wire({ measured: [{
    comparison_id: "c1", group_id: "g2", baseline_group_id: "g1", measure: "reward", label: "Mean reward", verdict: "improved",
    tasks: 12, delta: 0.125, ci_low: 0.03, ci_high: 0.21, mde: 0.06, wins: 9, losses: 2,
  }] }));
  render(panel());
  expect(await screen.findByText("Mean reward: Improved")).toBeInTheDocument();
  expect(screen.getByText(/\+0\.125 \(\+0\.030 to \+0\.210\) · 12 tasks · 9 up, 2 down/)).toBeInTheDocument();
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
  navigation.canRefine = false;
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

/** Run *change*, then let React Query's batched notification draw it. */
const drawn = (change: () => Promise<unknown>) => act(async () => { await change(); await new Promise((resolve) => setTimeout(resolve)); });

it.each([401, 403, 404])("keeps refused issues hidden after a %i through an outage and a cache write, until REST answers", async (status) => {
  let answer = () => Response.json([wire()]);
  vi.stubGlobal("fetch", vi.fn(async () => answer()));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(panel(client));
  expect(await screen.findByRole("heading", { name: /Issues/ })).toBeInTheDocument();
  const { queryKey } = client.getQueryCache().getAll().find((query) => query.state.data !== undefined)!;
  const issues = client.getQueryData(queryKey);

  answer = () => Response.json({ detail: "Access refused" }, { status });
  await drawn(() => client.refetchQueries({ queryKey }));
  expect(screen.queryByRole("heading", { name: /Issues/ })).toBeNull();
  answer = () => Response.json({ detail: "Unavailable" }, { status: 503 });
  await drawn(() => client.refetchQueries({ queryKey }));
  await drawn(async () => { client.setQueryData(queryKey, issues); });
  expect(screen.queryByRole("heading", { name: /Issues/ })).toBeNull();

  answer = () => Response.json([wire()]);
  await drawn(() => client.refetchQueries({ queryKey }));
  expect(await screen.findByRole("heading", { name: /Issues/ })).toBeInTheDocument();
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

it("reads the list again when the benchmark's issues change, for issues kept just after a report, and never on a timer", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    serve();
    render(panel());
    await waitFor(() => expect(vi.mocked(fetch)).toHaveBeenCalledTimes(1));

    serve(wire());
    await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
    expect(vi.mocked(fetch)).not.toHaveBeenCalled();
    expect(streamSubjects()).toEqual([`benchmark_analyses:${BENCHMARK}`]);
    await act(async () => { emitChange([`benchmark_analyses:${BENCHMARK}`]); });
    expect(await screen.findByRole("heading", { name: "Issues · 1 open, 0 resolved" })).toBeInTheDocument();

    expect(vi.mocked(fetch)).toHaveBeenCalledTimes(1);
  } finally {
    vi.useRealTimers();
  }
});

it("follows one subject, the benchmark's, however many reports raised its issues, and drops an issue its deleted report took", async () => {
  serve(wire({ origin_analysis_id: "a0" }), wire({ issue_id: "i2", origin_analysis_id: "a9" }));
  render(panel());
  expect(await screen.findByRole("heading", { name: "Issues · 2 open, 0 resolved" })).toBeInTheDocument();
  expect(streamSubjects()).toEqual([`benchmark_analyses:${BENCHMARK}`]);

  // Report a9 was deleted, and its issue with it: no `analysis:a9` event survives that, the benchmark's does.
  serve(wire({ origin_analysis_id: "a0", state: "resolved" }));
  await act(async () => { emitChange([`benchmark_analyses:${BENCHMARK}`]); });

  expect(await screen.findByRole("heading", { name: "Issues · 0 open, 1 resolved" })).toBeInTheDocument();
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
