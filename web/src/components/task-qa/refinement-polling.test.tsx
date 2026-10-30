import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { qaRequest } from "@/data/task-qa-client";
import { Refinement } from "./refinement";
import { mount, preparedRevision, row } from "./refinement-test-helpers";

vi.mock("@/data/task-qa-client", () => ({ qaRequest: vi.fn() }));
vi.mock("@/data/plugin-settings-client", () => ({
  fetchPluginSettings: vi.fn().mockResolvedValue([
    { plugin: "trace-to-skill", agent: "claude-code", model: "sonnet" },
  ]),
}));
vi.mock("@/data/custom-benchmarks-client", () => ({
  fetchCustomBenchmarks: vi.fn().mockResolvedValue([]),
  fetchCustomBenchmarkMembers: vi.fn().mockResolvedValue({ items: [], total: 0 }),
}));
vi.mock("./experiment", () => ({ Experiment: () => <p>Comparison launcher</p> }));

/** Current and default history share one five-second refresh schedule. */
it.each(["latest", "older"])("polls the first page once per interval while default history is open (pending: %s)", async (pending) => {
  vi.useFakeTimers();
  const revision = { ...preparedRevision({ objective: "Pending proposal", editable_paths: ["review/SKILL.md"], prompt_workspace: true }), status: "queued", execution_status: "running" };
  const entries = pending === "latest" ? [revision] : [
    { ...revision, refinement_id: "latest", objective: "Latest complete proposal", status: "proposed", execution_status: "ready" }, revision,
  ];
  vi.mocked(qaRequest).mockImplementation(async (path) => path.endsWith("refinement-targets") ? [] : entries);
  /** How many times the page has refreshed the first history page. */
  const reads = () => vi.mocked(qaRequest).mock.calls.filter(([path]) => path.includes("/refinements/refresh?offset=0&limit=20&active_only=false")).length;
  const { client } = mount();
  try {
    await act(async () => {});
    fireEvent.click(screen.getByText("Refine a skill"));
    await act(async () => {});
    const before = reads();
    await act(async () => { await vi.advanceTimersByTimeAsync(15000); });
    expect(reads() - before).toBe(3);
    expect(screen.getByRole("region", { name: "Current proposal" })).toHaveTextContent(entries[0].objective);
    fireEvent.click(screen.getByText("Refine a skill"));
    await act(async () => {});
    const closed = reads();
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(reads() - closed).toBe(pending === "latest" ? 2 : 0);
  } finally {
    client.clear();
    vi.useRealTimers();
  }
});

/** Inline cards show every revision, so an older launch keeps refreshing with the panel closed. */
it("polls an older inline revision's execution while the panel is closed", async () => {
  vi.useFakeTimers();
  const revision = { ...preparedRevision({ objective: "Older launch", editable_paths: ["review/SKILL.md"], prompt_workspace: true }), status: "queued", execution_status: "running" };
  const entries = [{ ...revision, refinement_id: "latest", objective: "Latest complete proposal", status: "proposed", execution_status: "ready" }, revision];
  vi.mocked(qaRequest).mockImplementation(async (path) => path.endsWith("refinement-targets") ? [] : entries);
  /** How many times the page has refreshed the first history page. */
  const reads = () => vi.mocked(qaRequest).mock.calls.filter(([path]) => path.includes("/refinements/refresh?offset=0&limit=20&active_only=false")).length;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <Refinement row={row} benchmarkId="benchmark" onObjectiveChange={() => {}} revisionSlots={new Map()} />
    </QueryClientProvider>,
  );
  try {
    await act(async () => {});
    const before = reads();
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(reads() - before).toBe(2);
  } finally {
    client.clear();
    vi.useRealTimers();
  }
});

/** Both cards poll pending executions and unavailable artifacts; only the current card polls queued preparation. */
it.each(["history", "current"].flatMap((surface) => [
  { execution: "queued", status: "proposed", artifact: false, polls: true },
  { execution: "launched", status: "proposed", artifact: false, polls: true },
  { execution: "running", status: "proposed", artifact: false, polls: true },
  { execution: "ready", status: "proposed", artifact: false, polls: false },
  { execution: "failed", status: "failed", artifact: false, polls: false },
  { execution: "cancelled", status: "cancelled", artifact: false, polls: false },
  { execution: null, status: "prepared", artifact: false, polls: false },
  { execution: "ready", status: "proposed", artifact: true, polls: true },
  { execution: null, status: "queued", artifact: false, polls: surface === "current" },
].map((state) => ({ surface, ...state }))))("refreshes $surface with execution=$execution, status=$status, artifact=$artifact", async ({ surface, execution, status, artifact, polls }) => {
  vi.useFakeTimers();
  const prepared = preparedRevision({ objective: "Follow the launched execution", editable_paths: ["review/SKILL.md"], prompt_workspace: true });
  const refreshed = { ...prepared, status, execution_status: execution, artifact_unavailable: artifact };
  vi.mocked(qaRequest).mockImplementation(async (path) => {
    if (path.endsWith("refinement-targets")) return [{ key: "prompts", prompt_workspace: true, label: "Prompts", paths: ["review/SKILL.md"] }];
    if (path.endsWith("/refinements")) return prepared;
    if (surface === "history") return path.includes("offset=20")
      ? [{ ...refreshed, refinement_id: "older" }]
      : Array.from({ length: 20 }, (_, index) => ({ ...prepared, refinement_id: `recent-${index}` }));
    return [refreshed];
  });
  try {
    mount();
    await act(async () => {
      fireEvent.click(screen.getByText("Refine a skill"));
      await vi.advanceTimersByTimeAsync(10);
    });
    if (surface === "current") {
      fireEvent.change(screen.getByRole("textbox", { name: "What should improve?" }), { target: { value: "Follow the launched execution" } });
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Prepare refinement" }));
        await vi.advanceTimersByTimeAsync(10);
      });
      await act(async () => {
        fireEvent.click(screen.getByText("Refine a skill"));
        await vi.advanceTimersByTimeAsync(10);
      });
    } else {
      await act(async () => {
        fireEvent.click(screen.getByText("Refinement history · newest first"));
        fireEvent.click(screen.getByRole("button", { name: "Older revisions" }));
        await vi.advanceTimersByTimeAsync(10);
      });
    }
    if (execution) expect(screen.getByText(new RegExp(`execution ${execution}`))).toBeVisible();
    const offset = surface === "history" ? "offset=20" : "offset=0";
    const before = vi.mocked(qaRequest).mock.calls.filter(([path]) => path.includes("/refinements/refresh") && path.includes(offset)).length;
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(vi.mocked(qaRequest).mock.calls.filter(([path]) => path.includes("/refinements/refresh") && path.includes(offset)).length).toBe(before + Number(polls));
  } finally { vi.useRealTimers(); }
});

/** Inline cards read the first page whatever history shows, so it refreshes under a filter too. */
it("keeps refreshing an inline revision while history shows a filter", async () => {
  vi.useFakeTimers();
  const revision = { ...preparedRevision({ objective: "Running launch", editable_paths: ["review/SKILL.md"], prompt_workspace: true }), status: "proposed", execution_status: "running" };
  const entries = [{ ...revision, refinement_id: "latest", objective: "Latest complete proposal", execution_status: "ready" }, { ...revision, refinement_id: "older" }];
  vi.mocked(qaRequest).mockImplementation(async (path) => path.endsWith("refinement-targets") || path.includes("active_only=true") ? [] : entries);
  /** How many times the page has refreshed the first history page. */
  const reads = () => vi.mocked(qaRequest).mock.calls.filter(([path]) => path.includes("/refinements/refresh?offset=0&limit=20&active_only=false")).length;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <Refinement row={row} benchmarkId="benchmark" onObjectiveChange={() => {}} revisionSlots={new Map()} />
    </QueryClientProvider>,
  );
  try {
    await act(async () => {
      fireEvent.click(screen.getByText("Refine a skill"));
      await vi.advanceTimersByTimeAsync(10);
    });
    await act(async () => {
      fireEvent.click(screen.getByText("Refinement history · newest first"));
      fireEvent.click(screen.getByRole("checkbox", { name: "Currently active only" }));
      await vi.advanceTimersByTimeAsync(10);
    });
    const before = reads();
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(reads() - before).toBe(2);
  } finally {
    client.clear();
    vi.useRealTimers();
  }
});
