import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import * as datasetApi from "@/data/dataset-client";
import * as identityStore from "@/lib/identity-store";
import { visitFresh } from "@/test/beacons";

import { APEX_AGENTS_ID, manyTasksPage, renderDetail } from "./benchmark-detail.test-support";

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

// Break: Analyze's code imported with the page or asked before the rows are drawn, or Task QA's asked by a page without that tab.
// Review note: the whole page on purpose, as only it shows no tab code is asked before the rows; 0.1 s.
it("asks for Analyze's code alone, in idle time once the rows are drawn, then opens it at once", async () => {
  const idle: (() => void)[] = [];
  vi.stubGlobal("requestIdleCallback", (then: () => void) => idle.push(then));
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(datasetApi, "fetchDataset").mockResolvedValue(undefined);
  vi.spyOn(datasetApi, "fetchBenchmarkTaxonomyFacets").mockResolvedValue({ items: [], total: 1, derived: false, truncated: false });
  vi.spyOn(datasetApi, "fetchBenchmarkTaskNames").mockResolvedValue({ ids: new Set(), names: new Set(), runCounts: new Map(), truncated: false });
  let rows!: (page: ReturnType<typeof manyTasksPage>) => void;
  vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockReturnValue(new Promise((resolve) => (rows = resolve)));
  visitFresh("/benchmarks/lazy");
  renderDetail(APEX_AGENTS_ID);
  await screen.findByRole("tab", { name: /Analyze/ });
  expect(idle).toHaveLength(0);
  rows(manyTasksPage(0, 1, 1));
  expect(await screen.findByText("Task 1")).toBeVisible();
  expect(asked).toEqual([]);
  await waitFor(() => expect(idle.length).toBeGreaterThan(0));
  idle.forEach((then) => then());
  await vi.dynamicImportSettled();
  expect(asked).toEqual(["analyze"]);
  fireEvent.click(screen.getByRole("tab", { name: /Analyze/ }));
  expect(screen.getByText("Analyze view")).toBeVisible();
});
