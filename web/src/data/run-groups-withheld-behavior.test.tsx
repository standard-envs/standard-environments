import { QueryClient } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { RunGroupsTable } from "@/app/(app)/runs/run-groups-table";
import { GROUP_ID, groupWire, pageOf, renderTable } from "@/app/(app)/runs/run-groups.test-support";
import { IdentityProvider } from "@/lib/identity";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
import * as zeroReads from "@/lib/zero-reads";

import { customBenchmarkKeys, useMembersRefreshOnSettle } from "./custom-benchmarks-hooks";
import { useRunGroups } from "./run-groups-hooks";
import { apiUrl } from "./test-support";

const VIEWER = "dev-contributor";
const OTHER = "someone-else";
const SOURCE = { kind: "custom", id: "5d0c1e2f-0000-4000-8000-00000000c0de" } as const;
const SUBJECT = `run_group:${GROUP_ID}`;

/** One lineage page fixture matching `RunGroupLineagePage`. */
function lineagePage(overrides: Readonly<Record<string, unknown>> = {}) {
  return {
    items: [
      {
        slot_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
        task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
        task_ordinal: 0,
        target_ordinal: 0,
        sample_ordinal: 0,
        attempt_number: 1,
        job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
        job_task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
        predecessor_job_id: null,
        status: "failed",
        reason_code: "provider_error",
        failure_reason: null,
        operator_retry_reason: "provider_error",
        next_attempt_at: null,
        automatic_retry_decision: null,
        automatic_retry_state: null,
        automatic_retry_error: null,
        automatic_retry_evaluated_at: null,
        is_current: true,
        job_outcomes: { scored: 0, void: 0, unscored: 0 },
        void_trials: [],
        job_slot_count: 1,
      },
    ],
    total: 1,
    limit: 50,
    next_cursor: null,
    trial_data_visible: true,
    ...overrides,
  };
}

/** One retry-state fixture matching `RunGroupOperatorRetryState`. */
function retryStateWire(overrides: Readonly<Record<string, unknown>> = {}) {
  return {
    can_run_again: false,
    active_count: 0,
    pending_count: 0,
    retryable_count: 0,
    unavailable_count: 0,
    recoverable_count: 0,
    retryable_estimated_usd: "0.00",
    regradable_count: 0,
    regrade_skipped_details: {},
    void_rerun_count: 0,
    newer_version_task_ids: [],
    ...overrides,
  };
}

/** One Zero summary row for *overrides*, carrying collapsed summary facts like the replica. */
function zeroSummary(overrides: Readonly<Record<string, unknown>> = {}) {
  return {
    groupId: GROUP_ID,
    summary: {
      ...groupWire({ dataset_id: null, custom_benchmark_id: SOURCE.id, ...overrides }),
      stockout: null,
      has_nonterminal_child: false,
      has_analyzable_slots: false,
    },
  };
}

/** One withheld row replicated by Zero for every reader. */
function withheldSummary() {
  return zeroSummary({ trial_data_visible: false });
}

/** Encode a REST fixture with the same content type as the API. */
function json(body: unknown) {
  return Response.json(body);
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("refreshes benchmark queries only after a foreign withheld group visibly settles via its run_group subject", async () => {
  vi.useFakeTimers();
  installFakeEventSource();
  // REST mode (`useZeroRunGroupList` pending/unavailable): foreign groups stay subscribed on `run_group:<id>`.
  vi.spyOn(zeroReads, "useZeroRunGroupList").mockReturnValue(undefined);
  const active = groupWire({
    dataset_id: null,
    custom_benchmark_id: SOURCE.id,
    submitted_by: OTHER,
  });
  let group = active;
  const fetch = vi.fn(() => Promise.resolve(pageOf([group])));
  vi.stubGlobal("fetch", fetch);
  const { client, Wrapper } = liveWrapper();
  const keys = [
    customBenchmarkKeys.members(VIEWER, SOURCE.id),
    customBenchmarkKeys.leaderboard(VIEWER, SOURCE.id),
    customBenchmarkKeys.rounds(VIEWER, SOURCE.id),
  ];
  for (const key of keys) client.setQueryData(key, []);
  renderHook(() => useMembersRefreshOnSettle(VIEWER, SOURCE, SOURCE.id), { wrapper: Wrapper });
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(streamSubjects()).toContain(SUBJECT);
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(keys.every((key) => !client.getQueryState(key)?.isInvalidated)).toBe(true);

  await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
  expect(fetch).toHaveBeenCalledTimes(1);
  group = groupWire({ ...active, trial_data_visible: false, children: [],
    progress: { queued_count: null, running_count: null, terminal_count: null, succeeded_count: null, failed_count: null, cancelled_count: null },
  });
  await act(async () => { emitChange([SUBJECT]); await vi.advanceTimersByTimeAsync(1); });
  expect(fetch).toHaveBeenCalledTimes(2);
  // Stays subscribed to run_group:<id> even after flipping to withheld on page 1.
  expect(streamSubjects()).toContain(SUBJECT);
  expect(keys.every((key) => !client.getQueryState(key)?.isInvalidated)).toBe(true);

  group = { ...active, children: [],
    progress: { ...active.progress, queued_count: 0, running_count: 0, terminal_count: 3, succeeded_count: 3 },
  };
  await act(async () => { emitChange([SUBJECT]); await vi.advanceTimersByTimeAsync(1); });
  expect(fetch).toHaveBeenCalledTimes(3);
  await act(async () => { await vi.advanceTimersByTimeAsync(10); });
  expect(keys.map((key) => client.getQueryState(key)?.isInvalidated)).toEqual([true, true, true]);
});

it.each([[VIEWER, "contributor"], ["dev-admin", "admin"]] as const)("uses the readable REST result for controller %s", async (userId, role) => {
  installFakeEventSource();
  vi.spyOn(zeroReads, "useZeroRunGroupList").mockReturnValue([withheldSummary()]);
  const fetch = vi.fn(() => Promise.resolve(pageOf([groupWire()])));
  vi.stubGlobal("fetch", fetch);
  const { Wrapper } = liveWrapper();
  /** Run the hook with the verified controller identity. */
  const signedIn = ({ children }: { children: ReactNode }) => <IdentityProvider initialIdentity={{
    userId, role, displayName: userId, canReview: false,
  }}><Wrapper>{children}</Wrapper></IdentityProvider>;
  const view = renderHook(() => useRunGroups(userId, SOURCE, { limit: 50, offset: 0 }), { wrapper: signedIn });
  expect(view.result.current.data?.items[0].trialDataVisible).toBe(false);
  await waitFor(() => expect(view.result.current.data?.items[0].trialDataVisible).toBe(true));
  expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/run-groups?"), expect.anything());
});

it("keeps the shared reader on the withheld Zero page", async () => {
  const row = withheldSummary();
  vi.spyOn(zeroReads, "useZeroRunGroupList").mockReturnValue([{
    ...row, summary: { ...row.summary, submitted_by: "someone-else" },
  }]);
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const { Wrapper } = liveWrapper();
  const view = renderHook(() => useRunGroups(VIEWER, SOURCE, { limit: 50, offset: 0 }), { wrapper: Wrapper });
  expect(view.result.current.data?.items[0].trialDataVisible).toBe(false);
  expect(fetch).not.toHaveBeenCalled();
});

it("offers Pause and Cancel after authorized detail confirms a withheld list row is active", async () => {
  let resolveDetail: (response: Response) => void = () => undefined;
  const detail = new Promise<Response>((resolve) => { resolveDetail = resolve; });
  const fetch = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url === apiUrl(`/run-groups/${GROUP_ID}`)) {
      return detail;
    }
    if (url.includes("/run-groups?")) {
      return Promise.resolve(pageOf([groupWire({ trial_data_visible: false })]));
    }
    return Promise.resolve(json({}));
  });
  vi.stubGlobal("fetch", fetch);
  renderTable();
  const details = (await screen.findByText(GROUP_ID.slice(0, 8))).closest("details")!;
  details.open = true;
  fireEvent(details, new Event("toggle"));
  expect(screen.queryByRole("button", { name: "Run again" })).toBeNull();
  await waitFor(() => expect(fetch).toHaveBeenCalledWith(
    apiUrl(`/run-groups/${GROUP_ID}`), expect.anything(),
  ));
  await act(async () => { resolveDetail(json(groupWire())); });
  expect(await screen.findByRole("button", { name: "Pause group" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Cancel group" })).toBeVisible();
  await waitFor(() => expect(screen.queryByRole("button", { name: "Run again" })).toBeNull());
});

it("drops stale detail for a non-controller once the Zero list row becomes withheld", async () => {
  installFakeEventSource();
  let currentRows = [zeroSummary({ submitted_by: "someone-else" })];
  vi.spyOn(zeroReads, "useZeroRunGroupList").mockImplementation(() => currentRows);
  let holdNextDetail = false;
  const fetch = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url === apiUrl(`/run-groups/${GROUP_ID}`)) {
      return holdNextDetail
        ? new Promise<Response>(() => undefined)
        : Promise.resolve(json(groupWire({ dataset_id: null, custom_benchmark_id: SOURCE.id, submitted_by: "someone-else" })));
    }
    return Promise.resolve(json({}));
  });
  vi.stubGlobal("fetch", fetch);
  const { Wrapper } = liveWrapper();
  const rendered = render(<Wrapper><RunGroupsTable devUserId={VIEWER} source={SOURCE} initialGroupId={GROUP_ID} /></Wrapper>);
  expect(await screen.findByText("acme/fix-login")).toBeVisible();

  currentRows = [zeroSummary({ submitted_by: "someone-else", trial_data_visible: false })];
  holdNextDetail = true;
  await act(async () => {
    emitChange([SUBJECT]);
    rendered.rerender(<Wrapper><RunGroupsTable devUserId={VIEWER} source={SOURCE} initialGroupId={GROUP_ID} /></Wrapper>);
    await Promise.resolve();
  });

  await waitFor(() => expect(screen.queryByText("acme/fix-login")).toBeNull());
  expect(screen.queryByText("Loading the group's jobs…")).toBeNull();
  expect(screen.getByLabelText("Run group details withheld")).toBeInTheDocument();
});

it("drops stale detail immediately after a refetch fails once before retries exhaust", async () => {
  installFakeEventSource();
  vi.spyOn(zeroReads, "useZeroRunGroupList").mockReturnValue([zeroSummary()]);
  let failDetail = false;
  const fetch = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url === apiUrl(`/run-groups/${GROUP_ID}`)) {
      return failDetail
        ? Promise.resolve(new Response(JSON.stringify({ detail: "forbidden" }), { status: 403, headers: { "content-type": "application/json" } }))
        : Promise.resolve(json(groupWire({ dataset_id: null, custom_benchmark_id: SOURCE.id })));
    }
    if (url.includes("/run-groups?")) {
      return Promise.resolve(pageOf([groupWire({ dataset_id: null, custom_benchmark_id: SOURCE.id })]));
    }
    return Promise.resolve(json({}));
  });
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry: 1, retryDelay: 60_000, gcTime: Infinity } } });
  const { Wrapper } = liveWrapper(client);
  render(<Wrapper><RunGroupsTable devUserId={VIEWER} source={SOURCE} initialGroupId={GROUP_ID} /></Wrapper>);
  expect(await screen.findByText("acme/fix-login")).toBeVisible();

  failDetail = true;
  await act(async () => { emitChange([SUBJECT]); await Promise.resolve(); });
  await waitFor(() => expect(screen.queryByText("acme/fix-login")).toBeNull());
  expect(client.getQueryState(["run-group", VIEWER, GROUP_ID])?.status).toBe("success");
  expect(client.getQueryState(["run-group", VIEWER, GROUP_ID])?.fetchFailureCount).toBe(1);
});

it("keeps a controller's visible detail on screen during a plain live refetch", async () => {
  installFakeEventSource();
  vi.spyOn(zeroReads, "useZeroRunGroupList").mockReturnValue([withheldSummary()]);
  let holdDetail = false;
  const fetch = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url === apiUrl(`/run-groups/${GROUP_ID}`)) {
      return holdDetail
        ? new Promise<Response>(() => undefined)
        : Promise.resolve(json(groupWire({ dataset_id: null, custom_benchmark_id: SOURCE.id })));
    }
    if (url.includes("/run-groups?")) {
      return Promise.resolve(pageOf([groupWire({ dataset_id: null, custom_benchmark_id: SOURCE.id })]));
    }
    return Promise.resolve(json({}));
  });
  vi.stubGlobal("fetch", fetch);
  const { Wrapper } = liveWrapper();
  render(<Wrapper><RunGroupsTable devUserId={VIEWER} source={SOURCE} initialGroupId={GROUP_ID} /></Wrapper>);
  expect(await screen.findByText("acme/fix-login")).toBeVisible();
  expect(screen.getByRole("button", { name: "Pause group" })).toBeVisible();

  holdDetail = true;
  await act(async () => { emitChange([SUBJECT]); await Promise.resolve(); });
  expect(screen.getByText("acme/fix-login")).toBeVisible();
  expect(screen.getByRole("button", { name: "Pause group" })).toBeVisible();
});

it("drops cached pre-flip detail and starts a fresh fetch even with no live change event", async () => {
  installFakeEventSource();
  let currentRows = [zeroSummary({ submitted_by: OTHER })];
  vi.spyOn(zeroReads, "useZeroRunGroupList").mockImplementation(() => currentRows);
  let resolveSecondFetch: ((r: Response) => void) | undefined;
  let fetchCount = 0;
  const fetch = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url === apiUrl(`/run-groups/${GROUP_ID}`)) {
      fetchCount += 1;
      if (fetchCount === 1) {
        return Promise.resolve(json(groupWire({ dataset_id: null, custom_benchmark_id: SOURCE.id, submitted_by: OTHER })));
      }
      return new Promise<Response>((resolve) => { resolveSecondFetch = resolve; });
    }
    return Promise.resolve(json({}));
  });
  vi.stubGlobal("fetch", fetch);
  const { Wrapper } = liveWrapper();
  const rendered = render(<Wrapper><RunGroupsTable devUserId={VIEWER} source={SOURCE} initialGroupId={GROUP_ID} /></Wrapper>);
  expect(await screen.findByText("acme/fix-login")).toBeVisible();
  expect(fetch.mock.calls.filter(([input]) => String(input) === apiUrl(`/run-groups/${GROUP_ID}`))).toHaveLength(1);

  currentRows = [zeroSummary({ submitted_by: OTHER, trial_data_visible: false })];
  await act(async () => {
    rendered.rerender(<Wrapper><RunGroupsTable devUserId={VIEWER} source={SOURCE} initialGroupId={GROUP_ID} /></Wrapper>);
  });

  // Cached pre-flip detail disappears immediately and a fresh fetch starts with no SSE event.
  expect(screen.queryByText("acme/fix-login")).toBeNull();
  expect(screen.queryByText("4 of 24 attempts complete")).toBeNull();
  expect(screen.getByLabelText("Run group details withheld")).toBeInTheDocument();
  await waitFor(() => expect(fetch.mock.calls.filter(([input]) => String(input) === apiUrl(`/run-groups/${GROUP_ID}`))).toHaveLength(2));
  expect(resolveSecondFetch).toBeTypeOf("function");
});

it("private-trial owner reader sees detail once post-flip fetch returns visible", async () => {
  installFakeEventSource();
  let currentRows = [zeroSummary({ submitted_by: OTHER })];
  vi.spyOn(zeroReads, "useZeroRunGroupList").mockImplementation(() => currentRows);
  let call = 0;
  const fetch = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url === apiUrl(`/run-groups/${GROUP_ID}`)) {
      call += 1;
      if (call === 1) {
        return Promise.resolve(json(groupWire({
          dataset_id: null, custom_benchmark_id: SOURCE.id, submitted_by: OTHER,
        })));
      }
      return Promise.resolve(json(groupWire({
        dataset_id: null,
        custom_benchmark_id: SOURCE.id,
        submitted_by: OTHER,
        children: [{
          task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
          task_name: "acme/owner-private-trial",
          job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
          current_job_id: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
          status: "succeeded",
          error: null,
        }],
      })));
    }
    if (url.includes("/lineage?")) return Promise.resolve(json(lineagePage()));
    return Promise.resolve(json({}));
  });
  vi.stubGlobal("fetch", fetch);
  const { Wrapper } = liveWrapper();
  const rendered = render(<Wrapper><RunGroupsTable devUserId={VIEWER} source={SOURCE} initialGroupId={GROUP_ID} /></Wrapper>);
  expect(await screen.findByText("acme/fix-login")).toBeVisible();

  currentRows = [zeroSummary({ submitted_by: OTHER, trial_data_visible: false })];
  await act(async () => {
    rendered.rerender(<Wrapper><RunGroupsTable devUserId={VIEWER} source={SOURCE} initialGroupId={GROUP_ID} /></Wrapper>);
  });

  expect(await screen.findByText("acme/owner-private-trial")).toBeVisible();
  expect(await screen.findByText("execution lineage")).toBeVisible();
});

it("refused non-controller reader sees nothing when post-flip fetch is withheld, and ignores late pre-flip response", async () => {
  installFakeEventSource();
  let currentRows = [zeroSummary({ submitted_by: OTHER })];
  vi.spyOn(zeroReads, "useZeroRunGroupList").mockImplementation(() => currentRows);
  let resolvePreFlip: ((r: Response) => void) | undefined;
  let call = 0;
  const fetch = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url === apiUrl(`/run-groups/${GROUP_ID}`)) {
      call += 1;
      if (call === 1) {
        return new Promise<Response>((resolve) => { resolvePreFlip = resolve; });
      }
      return Promise.resolve(json(groupWire({
        dataset_id: null,
        custom_benchmark_id: SOURCE.id,
        submitted_by: OTHER,
        trial_data_visible: false,
        children: [],
        progress: { queued_count: null, running_count: null, terminal_count: null, succeeded_count: null, failed_count: null, cancelled_count: null },
        attempts: { complete_count: null, scored_count: null, void_count: null, unscored_count: null, total_count: 24 },
      })));
    }
    return Promise.resolve(json({}));
  });
  vi.stubGlobal("fetch", fetch);
  const { Wrapper } = liveWrapper();
  const rendered = render(<Wrapper><RunGroupsTable devUserId={VIEWER} source={SOURCE} initialGroupId={GROUP_ID} /></Wrapper>);
  await waitFor(() => expect(call).toBe(1));

  // Flip to withheld BEFORE pre-flip request resolves, then let pre-flip settle late.
  currentRows = [zeroSummary({ submitted_by: OTHER, trial_data_visible: false })];
  await act(async () => {
    rendered.rerender(<Wrapper><RunGroupsTable devUserId={VIEWER} source={SOURCE} initialGroupId={GROUP_ID} /></Wrapper>);
  });
  await waitFor(() => expect(call).toBe(2));
  await act(async () => {
    resolvePreFlip?.(json(groupWire({ dataset_id: null, custom_benchmark_id: SOURCE.id, submitted_by: OTHER })));
    await Promise.resolve();
  });

  expect(screen.queryByText("acme/fix-login")).toBeNull();
  expect(screen.getByLabelText("Run group details withheld")).toBeInTheDocument();
  expect(fetch.mock.calls.filter(([input]) => String(input).includes("/retry-state") || String(input).includes("/lineage"))).toHaveLength(0);
});

it("owner with purged failed job and queued job sees Pause, Cancel, loading and error states", async () => {
  let resolveDetail: ((r: Response) => void) | undefined;
  let failDetail = false;
  const fetch = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/run-groups?")) {
      return Promise.resolve(pageOf([groupWire({
        trial_data_visible: false,
        children: [],
        progress: { queued_count: null, running_count: null, terminal_count: null, succeeded_count: null, failed_count: null, cancelled_count: null },
        attempts: { complete_count: null, scored_count: null, void_count: null, unscored_count: null, total_count: 2 },
      })]));
    }
    if (url === apiUrl(`/run-groups/${GROUP_ID}`)) {
      if (failDetail) return Promise.resolve(new Response(JSON.stringify({ detail: "detail down" }), { status: 503 }));
      return new Promise<Response>((resolve) => { resolveDetail = resolve; });
    }
    if (url.endsWith("/retry-state")) return Promise.resolve(json(retryStateWire({ active_count: 1 })));
    if (url.includes("/lineage?")) return Promise.resolve(json(lineagePage()));
    return Promise.resolve(json({}));
  });
  vi.stubGlobal("fetch", fetch);
  renderTable();
  const details = (await screen.findByText(GROUP_ID.slice(0, 8))).closest("details")!;
  details.open = true;
  fireEvent(details, new Event("toggle"));

  // REST-listed withheld controller shows loading while detail pends.
  expect(await screen.findByText("Loading the group's jobs…")).toBeVisible();
  // Pause and Cancel appear from mayControl + active_count even while trial_data_visible is false.
  expect(await screen.findByRole("button", { name: "Pause group" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Cancel group" })).toBeVisible();
  // Lineage and Analyze show when /lineage returns trial_data_visible: true.
  expect(await screen.findByText("execution lineage")).toBeVisible();

  await act(async () => {
    resolveDetail?.(json(groupWire({
      trial_data_visible: false,
      children: [],
      progress: { queued_count: null, running_count: null, terminal_count: null, succeeded_count: null, failed_count: null, cancelled_count: null },
    })));
    await Promise.resolve();
  });
  expect(screen.getByRole("button", { name: "Pause group" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Cancel group" })).toBeVisible();

  // REST-listed controller shows detail error alert on 503.
  failDetail = true;
  cleanup();
  renderTable();
  const details2 = (await screen.findByText(GROUP_ID.slice(0, 8))).closest("details")!;
  details2.open = true;
  fireEvent(details2, new Event("toggle"));
  expect(await screen.findByText(/detail down|HTTP 503/)).toBeVisible();
});

it("controller with withheld detail enables retry-state/lineage, renders refusal as nothing, shows real errors, and keeps run_group live", async () => {
  installFakeEventSource();
  vi.spyOn(zeroReads, "useZeroRunGroupList").mockReturnValue([withheldSummary()]);
  let lineageStatus = 200;
  let retryStatus = 200;
  let lineageVisible = false;
  const fetch = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/run-groups?")) {
      return Promise.resolve(pageOf([groupWire({
        dataset_id: null,
        custom_benchmark_id: SOURCE.id,
        trial_data_visible: false,
        children: [],
        progress: { queued_count: null, running_count: null, terminal_count: null, succeeded_count: null, failed_count: null, cancelled_count: null },
      })]));
    }
    if (url === apiUrl(`/run-groups/${GROUP_ID}`)) {
      return Promise.resolve(json(groupWire({
        dataset_id: null,
        custom_benchmark_id: SOURCE.id,
        trial_data_visible: false,
        children: [],
      })));
    }
    if (url.endsWith("/retry-state")) {
      if (retryStatus !== 200) {
        return Promise.resolve(new Response(JSON.stringify({ detail: "retry boom" }), { status: retryStatus, headers: { "content-type": "application/json" } }));
      }
      return Promise.resolve(json(retryStateWire({ retryable_count: 1, retryable_estimated_usd: "0.25" })));
    }
    if (url.includes("/lineage?")) {
      if (lineageStatus !== 200) {
        return Promise.resolve(new Response(JSON.stringify({ detail: "lineage boom" }), { status: lineageStatus, headers: { "content-type": "application/json" } }));
      }
      return Promise.resolve(json(lineagePage({ items: [], total: 0, trial_data_visible: lineageVisible })));
    }
    if (url === apiUrl("/analyses/launch-options")) {
      return Promise.resolve(json({ plugin: "run-analysis", version: "0.1.0", targets: ["run_group"], refusal: null }));
    }
    if (url.startsWith(apiUrl("/analyses?"))) {
      return Promise.resolve(json([]));
    }
    return Promise.resolve(json({}));
  });
  vi.stubGlobal("fetch", fetch);
  const { Wrapper } = liveWrapper();
  render(<Wrapper><RunGroupsTable devUserId={VIEWER} source={SOURCE} initialGroupId={GROUP_ID} /></Wrapper>);

  // Withheld REST row stays subscribed on run_group:<id>.
  await waitFor(() => expect(streamSubjects()).toContain(SUBJECT));
  // Retry actions still render from retry-state even though group is withheld.
  expect(await screen.findByRole("button", { name: "Retry failed" })).toBeVisible();
  // Documented refusal (trial_data_visible: false on /lineage) renders nothing for execution lineage and hides SE analyze.
  await waitFor(() => expect(fetch.mock.calls.some(([u]) => String(u).includes("/lineage?"))).toBe(true));
  expect(screen.queryByText("execution lineage")).toBeNull();
  expect(screen.queryByText("No retained execution lineage.")).toBeNull();
  expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();

  // When lineage reports trial_data_visible: true on a withheld controller row, SE analyze becomes enabled.
  lineageVisible = true;
  cleanup();
  render(<Wrapper><RunGroupsTable devUserId={VIEWER} source={SOURCE} initialGroupId={GROUP_ID} /></Wrapper>);
  expect(await screen.findByText("execution lineage")).toBeVisible();
  expect(await screen.findByRole("button", { name: "SE analyze" })).toBeEnabled();

  // Unexpected HTTP 500 errors on /lineage and /retry-state display rather than being swallowed.
  lineageStatus = 500;
  retryStatus = 500;
  cleanup();
  render(<Wrapper><RunGroupsTable devUserId={VIEWER} source={SOURCE} initialGroupId={GROUP_ID} /></Wrapper>);
  expect(await screen.findByText(/Run-group lineage request failed with HTTP 500/)).toBeVisible();
  expect(await screen.findByText(/Run-group retry state request failed with HTTP 500/)).toBeVisible();
});

it("suppresses the retry-state error banner when controller retry-state returns 404", async () => {
  /** Render the expanded controller row with a 404 retry-state refusal. */
  installFakeEventSource();
  const fetch = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/run-groups?")) {
      return Promise.resolve(pageOf([groupWire({
        dataset_id: null,
        custom_benchmark_id: SOURCE.id,
        trial_data_visible: false,
        children: [],
        progress: { queued_count: null, running_count: null, terminal_count: null, succeeded_count: null, failed_count: null, cancelled_count: null },
      })]));
    }
    if (url === apiUrl(`/run-groups/${GROUP_ID}`)) {
      return Promise.resolve(json(groupWire({
        dataset_id: null,
        custom_benchmark_id: SOURCE.id,
        trial_data_visible: false,
        children: [],
        progress: { queued_count: null, running_count: null, terminal_count: null, succeeded_count: null, failed_count: null, cancelled_count: null },
      })));
    }
    if (url.endsWith("/retry-state")) {
      return Promise.resolve(new Response(JSON.stringify({ detail: "no run group" }), {
        status: 404,
        headers: { "content-type": "application/json" },
      }));
    }
    if (url.includes("/lineage?")) {
      return Promise.resolve(json(lineagePage({ items: [], total: 0, trial_data_visible: false })));
    }
    return Promise.resolve(json({}));
  });
  vi.stubGlobal("fetch", fetch);
  vi.spyOn(zeroReads, "useZeroRunGroupList").mockReturnValue([withheldSummary()]);
  const { Wrapper } = liveWrapper();
  render(<Wrapper><RunGroupsTable devUserId={VIEWER} source={SOURCE} initialGroupId={GROUP_ID} /></Wrapper>);

  expect(await screen.findByText(GROUP_ID.slice(0, 8))).toBeVisible();
  await waitFor(() => expect(fetch.mock.calls.some(([u]) => String(u).endsWith("/retry-state"))).toBe(true));
  expect(screen.queryByText(/Run-group retry state request failed/)).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("subscribes stored withheld rows to run_group live events while REST is pending", async () => {
  installFakeEventSource();
  vi.spyOn(zeroReads, "useZeroRunGroupList").mockReturnValue([withheldSummary()]);
  const fetch = vi.fn(() => new Promise<Response>(() => {}));
  vi.stubGlobal("fetch", fetch);
  const { Wrapper } = liveWrapper();
  const view = renderHook(() => useRunGroups(VIEWER, SOURCE, { limit: 50, offset: 0 }), { wrapper: Wrapper });
  await waitFor(() => expect(view.result.current.data?.items[0]?.groupId).toBe(GROUP_ID));
  expect(streamSubjects()).toContain(SUBJECT);
  view.unmount();
});

it("offers no Analyze on a withheld controller row when every job is purged", async () => {
  installFakeEventSource();
  const fetch = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/run-groups?")) {
      return Promise.resolve(pageOf([groupWire({
        dataset_id: null,
        custom_benchmark_id: SOURCE.id,
        trial_data_visible: false,
        children: [],
        progress: { queued_count: null, running_count: null, terminal_count: null, succeeded_count: null, failed_count: null, cancelled_count: null },
      })]));
    }
    if (url === apiUrl(`/run-groups/${GROUP_ID}`)) {
      return Promise.resolve(json(groupWire({
        dataset_id: null,
        custom_benchmark_id: SOURCE.id,
        trial_data_visible: false,
        children: [],
        progress: { queued_count: null, running_count: null, terminal_count: null, succeeded_count: null, failed_count: null, cancelled_count: null },
      })));
    }
    if (url.endsWith("/retry-state")) {
      return Promise.resolve(json(retryStateWire({ retryable_count: 1, retryable_estimated_usd: "0.25" })));
    }
    if (url.includes("/lineage?")) {
      return Promise.resolve(json(lineagePage({ items: [], total: 1, trial_data_visible: true, has_analyzable_inputs: false })));
    }
    if (url === apiUrl("/analyses/launch-options")) {
      return Promise.resolve(json({ plugin: "run-analysis", version: "0.1.0", targets: ["run_group"], refusal: null }));
    }
    if (url.startsWith(apiUrl("/analyses?"))) {
      return Promise.resolve(json([]));
    }
    return Promise.resolve(json({}));
  });
  vi.stubGlobal("fetch", fetch);
  const { Wrapper } = liveWrapper();
  render(<Wrapper><RunGroupsTable devUserId={VIEWER} source={SOURCE} initialGroupId={GROUP_ID} /></Wrapper>);

  expect(await screen.findByText("No retained execution lineage.")).toBeVisible();
  expect(await screen.findByRole("button", { name: "Retry failed" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();
});
