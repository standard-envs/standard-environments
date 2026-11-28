import { act, cleanup, fireEvent, renderHook, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { GROUP_ID, groupWire, pageOf, renderTable } from "@/app/(app)/runs/run-groups.test-support";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
import * as zeroReads from "@/lib/zero-reads";

import { customBenchmarkKeys, useMembersRefreshOnSettle } from "./custom-benchmarks-hooks";
import { useRunGroups } from "./run-groups-hooks";
import { apiUrl } from "./test-support";

const VIEWER = "dev-contributor";
const SOURCE = { kind: "custom", id: "5d0c1e2f-0000-4000-8000-00000000c0de" } as const;
const SUBJECT = `run_group:${GROUP_ID}`;

/** One withheld row replicated by Zero for every reader. */
function withheldSummary() {
  return {
    groupId: GROUP_ID,
    summary: {
      ...groupWire({ trial_data_visible: false }),
      stockout: null,
      has_nonterminal_child: false,
      has_analyzable_slots: false,
    },
  };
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

it("reads the submitter's authorized page and refreshes benchmark queries once when it settles", async () => {
  vi.useFakeTimers();
  installFakeEventSource();
  vi.spyOn(zeroReads, "useZeroRunGroupList").mockReturnValue([withheldSummary()]);
  const active = groupWire({ dataset_id: null, custom_benchmark_id: SOURCE.id });
  let settled = false;
  const fetch = vi.fn(() => Promise.resolve(pageOf([settled ? {
    ...active,
    children: [],
    progress: { ...active.progress, queued_count: 0, running_count: 0, terminal_count: 3, succeeded_count: 3 },
  } : active])));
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
  settled = true;
  await act(async () => { emitChange([SUBJECT]); await vi.advanceTimersByTimeAsync(1); });
  expect(fetch).toHaveBeenCalledTimes(2);
  await act(async () => { await vi.advanceTimersByTimeAsync(10); });
  expect(keys.map((key) => client.getQueryState(key)?.isInvalidated)).toEqual([true, true, true]);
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
