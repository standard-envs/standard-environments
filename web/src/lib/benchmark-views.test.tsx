import type { ReactElement } from "react";
import { describe, expect, it } from "vitest";

import BenchmarkDetailPage from "@/app/(app)/benchmarks/[id]/page";
import CustomBenchmarkPage from "@/app/(app)/benchmarks/custom/[id]/page";
import { DERIVED_CORPUS_ID } from "@/data/dataset-client";

import { benchmarkDetailKind, CATALOG_BENCHMARK_VIEWS, CUSTOM_BENCHMARK_VIEWS } from "./benchmark-views";

type Page = (props: { params: Promise<{ id: string }>; searchParams: Promise<{ view?: string }> }) => Promise<unknown>;

/** The view the server page for benchmark *id* hands its detail component for `?view=`*raw*. */
async function served(page: Page, raw: string | undefined, id = "b1"): Promise<string> {
  const search = raw === undefined ? {} : { view: raw };
  const element = (await page({ params: Promise.resolve({ id }), searchParams: Promise.resolve(search) })) as ReactElement<{ initialView: string }>;
  return element.props.initialView;
}

// Review finding (2026-11-11): each page's views were listed in its server route and again in its client.
describe.each([
  ["private", CustomBenchmarkPage as Page, CUSTOM_BENCHMARK_VIEWS],
  ["catalog", BenchmarkDetailPage as Page, CATALOG_BENCHMARK_VIEWS],
])("the %s benchmark page", (_name, page, views) => {
  it("opens on every view its client offers, and on Tasks for anything else", async () => {
    for (const view of views) expect(await served(page, view)).toBe(view);
    expect(await served(page, "unknown")).toBe("tasks");
    expect(await served(page, undefined)).toBe("tasks");
  });
});

it("opens the derived corpus on Tasks for ?view=leaderboard, a view its page does not offer", async () => {
  expect(await served(BenchmarkDetailPage as Page, "leaderboard", DERIVED_CORPUS_ID)).toBe("tasks");
});

it("lowercases uppercase benchmark route ids before passing them to detail views", async () => {
  const upper = "5D0C1E2F-0000-4000-8000-00000000C0DE";
  const custom = (await CustomBenchmarkPage({ params: Promise.resolve({ id: upper }), searchParams: Promise.resolve({}) })) as ReactElement<{ benchmarkId: string }>;
  const catalog = (await BenchmarkDetailPage({ params: Promise.resolve({ id: upper }), searchParams: Promise.resolve({}) })) as ReactElement<{ datasetId: string }>;
  expect(custom.props.benchmarkId).toBe(upper.toLowerCase());
  expect(catalog.props.datasetId).toBe(upper.toLowerCase());
});

it("keeps task search outside benchmark detail hosts", /** Protect docs and viewer cleanup. */ () => {
  expect(benchmarkDetailKind("/benchmarks/tasks")).toBeUndefined();
  expect(benchmarkDetailKind("/benchmarks/tasks/")).toBeUndefined();
  expect(benchmarkDetailKind("/benchmarks/b1")).toBe("library");
  expect(benchmarkDetailKind("/benchmarks/custom/b1")).toBe("custom");
});
