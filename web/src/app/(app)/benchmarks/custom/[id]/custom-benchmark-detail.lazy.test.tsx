import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import * as benchmarks from "@/data/custom-benchmarks-client";
import * as identity from "@/lib/identity-store";
import { visitFresh } from "@/test/beacons";

import { member, renderDetail, rowNames, serve } from "./custom-benchmark-detail.test-support";

/** The tabs whose module has been evaluated, in order. */
const asked = vi.hoisted(() => [] as string[]);
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: vi.fn(), push: vi.fn() }), useSearchParams: () => new URLSearchParams(window.location.search), usePathname: () => window.location.pathname }));
vi.mock("@/components/benchmark-analyze", () => {
  asked.push("analyze");
  return { BenchmarkAnalyze: () => <p>Analyze view</p> };
});
vi.mock("@/components/task-qa", () => {
  asked.push("qa");
  return { TaskQa: () => <p>Task QA view</p> };
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

// Break: a tab's code imported with the page, asked before the rows are on screen, or a loaded tab held behind a loading line.
it("asks for both tabs' code in idle time once the rows are drawn, then opens Analyze at once", async () => {
  const idle: (() => void)[] = [];
  vi.stubGlobal("requestIdleCallback", (then: () => void) => idle.push(then));
  identity.setIdentity(identity.PRESETS.contributor);
  serve([member(1)]);
  let rows!: (page: Awaited<ReturnType<typeof benchmarks.fetchCustomBenchmarkMembers>>) => void;
  vi.mocked(benchmarks.fetchCustomBenchmarkMembers).mockReturnValue(new Promise((resolve) => (rows = resolve)));
  visitFresh("/benchmarks/custom/lazy");
  renderDetail();
  await screen.findByRole("tab", { name: /Analyze/ });
  expect(idle).toHaveLength(0);
  rows({ items: [member(1)], total: 1, limit: 500, offset: 0 });
  await waitFor(() => expect(rowNames()).toEqual(["task-1-fork"]));
  expect(asked).toEqual([]);
  await waitFor(() => expect(idle.length).toBeGreaterThan(0));
  idle.forEach((then) => then());
  await vi.dynamicImportSettled();
  expect([...asked].sort()).toEqual(["analyze", "qa"]);
  fireEvent.click(screen.getByRole("tab", { name: /Analyze/ }));
  expect(screen.getByText("Analyze view")).toBeVisible();
});
