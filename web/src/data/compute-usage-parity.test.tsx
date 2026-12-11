import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeAll, expect, it, type MockInstance, vi } from "vitest";

import * as api from "./compute-usage-client";
import { useCloudRunDays, useUsageAccuracy, useUsageMonth, useUsageMonths, useUsageUsers } from "./compute-usage-hooks";
// Captured from a seeded `ge_test*` database after the worker stored its views: the rows Zero
// sends, and REST answers either side of the bill month's change and a markup's start;
// markup snapshot keys were shifted to Pacific midnight when the billing day changed.
import fixture from "./__fixtures__/compute-usage-parity.json";

vi.mock("@/lib/zero-reads", async () => {
  const { default: captured } = await import("./__fixtures__/compute-usage-parity.json");
  return {
    useZeroComputeUsageIndex: () => [captured.stored.state],
    useZeroComputeUsageMarkups: () => captured.stored.markups,
    useZeroComputeUsageMonth: (month: string | null) => captured.stored.months.filter((row) => row.month === month),
    useZeroComputeUsagePendingMonths: () => [],
    useZeroComputeUsagePendingViews: () => [],
    isZeroRevoked: () => false,
  };
});

type Books = { month: api.UsageMonth; users: api.UsageUser[]; accuracy: api.UsageAccuracy[]; days: api.CloudRunDay[] };

const restMonths = new Map<string, api.UsageMonths>();
const restBooks = new Map<string, Books>();

/** One REST body for the next fetch. */
function answer(fetch: MockInstance<typeof globalThis.fetch>, body: unknown) {
  fetch.mockResolvedValueOnce(new Response(JSON.stringify(body), { status: 200 }));
}

beforeAll(async () => {
  // The REST answers as the page reads them, through the same client a REST read uses.
  const fetch = vi.spyOn(globalThis, "fetch");
  for (const [at, body] of Object.entries(fixture.rest.months)) {
    answer(fetch, body);
    restMonths.set(at, await api.fetchUsageMonths());
  }
  for (const [at, months] of Object.entries(fixture.rest.books)) {
    for (const [month, books] of Object.entries(months)) {
      answer(fetch, books.month);
      answer(fetch, books.users);
      answer(fetch, books.accuracy);
      answer(fetch, books.days);
      restBooks.set(`${at} ${month}`, {
        month: await api.fetchUsageMonth(month), users: await api.fetchUsageUsers(month),
        accuracy: await api.fetchUsageAccuracy(month), days: await api.fetchCloudRunDays(month),
      });
    }
  }
  fetch.mockRestore();
});

afterEach(() => { cleanup(); vi.useRealTimers(); vi.restoreAllMocks(); });

/** A fresh query client around the hooks. */
function wrapper() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The client's provider around the hooks. */
  return function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  };
}

/** The four month reads for *month*. */
function renderBooks(month: string) {
  return renderHook(() => ({
    month: useUsageMonth(month).data, users: useUsageUsers(month).data,
    accuracy: useUsageAccuracy(month).data, days: useCloudRunDays(month).data,
  }), { wrapper: wrapper() });
}

const BOOKS = Object.entries(fixture.rest.books).flatMap(([at, months]) => Object.keys(months).map((month) => [at, month]));

// Review finding (#3311, test callbacks need docstrings) does not hold: a test's name describes its case, as in most of the repo's tests.
it.each(BOOKS)("at %s the stored books of %s read as REST answers them, with no GET", (at, month) => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date(at) });
  const fetch = vi.spyOn(globalThis, "fetch");
  const hook = renderBooks(month);
  const rest = restBooks.get(`${at} ${month}`)!;
  expect(hook.result.current).toEqual(rest);
  expect(Object.keys(hook.result.current.month!.alwaysOnByService)).toEqual(Object.keys(rest.month.alwaysOnByService));
  expect(fetch).not.toHaveBeenCalled();
});

it.each(Object.keys(fixture.rest.months))("at %s the stored index reads as GET /months answers it", (at) => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date(at) });
  const fetch = vi.spyOn(globalThis, "fetch");
  const hook = renderHook(() => useUsageMonths().data, { wrapper: wrapper() });
  expect(hook.result.current).toEqual(restMonths.get(at));
  expect(fetch).not.toHaveBeenCalled();
});

it("ends a month and starts a markup at Pacific midnight, with no read", () => {
  vi.useFakeTimers({ now: new Date("2026-12-01T07:59:59.000Z") });
  const fetch = vi.spyOn(globalThis, "fetch");
  const months = renderHook(() => useUsageMonths().data, { wrapper: wrapper() });
  expect(months.result.current).toEqual(restMonths.get("2026-12-01T07:59:59.000Z"));
  act(() => vi.advanceTimersByTime(1000));
  expect(months.result.current).toEqual(restMonths.get("2026-12-01T08:00:00.000Z"));
  months.unmount();

  vi.setSystemTime(new Date("2026-12-04T07:59:59.999Z"));
  const books = renderBooks("2026-11");
  const index = renderHook(() => useUsageMonths().data, { wrapper: wrapper() });
  expect(books.result.current).toEqual(restBooks.get("2026-12-01T07:59:59.000Z 2026-11"));
  expect(index.result.current).toEqual(restMonths.get("2026-12-04T07:59:59.999Z"));
  act(() => vi.advanceTimersByTime(1));
  expect(books.result.current).toEqual(restBooks.get("2026-12-04T08:00:00.000Z 2026-11"));
  expect(index.result.current).toEqual(restMonths.get("2026-12-04T08:00:00.000Z"));
  expect(fetch).not.toHaveBeenCalled();
});
