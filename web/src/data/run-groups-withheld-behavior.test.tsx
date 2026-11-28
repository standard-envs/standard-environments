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
const SOURCE = { kind: "custom", id: "5d0c1e2f-0000-4000-8000-00000000c0de" } as const;
const SUBJECT = `run_group:${GROUP_ID}`;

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

it("refreshes benchmark queries only after a temporarily withheld group visibly settles", async () => {
  vi.useFakeTimers();
  installFakeEventSource();
  vi.spyOn(zeroReads, "useZeroRunGroupList").mockReturnValue([withheldSummary()]);
  const active = groupWire({ dataset_id: null, custom_benchmark_id: SOURCE.id });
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
  expect(keys.every((key) => !client.getQueryState(key)?.isInvalidated)).toBe(true);

  group = { ...active, children: [],
    progress: { ...active.progress, queued_count: 0, running_count: 0, terminal_count: 3, succeeded_count: 3 },
  };
  await act(async () => { emitChange([`user_runs:${VIEWER}`]); await vi.advanceTimersByTimeAsync(1); });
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

it("drops stale detail for a non-controller when the Zero list row flips to withheld with no refetch", async () => {
  installFakeEventSource();
  let currentRows = [zeroSummary({ submitted_by: "someone-else" })];
  vi.spyOn(zeroReads, "useZeroRunGroupList").mockImplementation(() => currentRows);
  const fetch = vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url === apiUrl(`/run-groups/${GROUP_ID}`)) {
      return Promise.resolve(json(groupWire({ dataset_id: null, custom_benchmark_id: SOURCE.id, submitted_by: "someone-else" })));
    }
    return Promise.resolve(json({}));
  });
  vi.stubGlobal("fetch", fetch);
  const { Wrapper } = liveWrapper();
  const rendered = render(<Wrapper><RunGroupsTable devUserId={VIEWER} source={SOURCE} initialGroupId={GROUP_ID} /></Wrapper>);
  expect(await screen.findByText("acme/fix-login")).toBeVisible();
  const detailCallsBeforeFlip = fetch.mock.calls.filter(([input]) => String(input) === apiUrl(`/run-groups/${GROUP_ID}`)).length;
  expect(detailCallsBeforeFlip).toBe(1);

  currentRows = [zeroSummary({ submitted_by: "someone-else", trial_data_visible: false })];
  await act(async () => {
    rendered.rerender(<Wrapper><RunGroupsTable devUserId={VIEWER} source={SOURCE} initialGroupId={GROUP_ID} /></Wrapper>);
  });

  expect(screen.queryByText("acme/fix-login")).toBeNull();
  expect(screen.queryByText("4 of 24 attempts complete")).toBeNull();
  expect(screen.getByLabelText("Run group details withheld")).toBeInTheDocument();
  expect(fetch.mock.calls.filter(([input]) => String(input) === apiUrl(`/run-groups/${GROUP_ID}`))).toHaveLength(1);
});
