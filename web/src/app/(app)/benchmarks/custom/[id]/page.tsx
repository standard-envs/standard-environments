import type { Metadata } from "next";

import { CUSTOM_BENCHMARK_VIEWS, viewFrom } from "@/lib/benchmark-views";

import { CustomBenchmarkDetail } from "./custom-benchmark-detail";

export const metadata: Metadata = { title: "Custom benchmark" };

/** One of the caller's custom benchmarks, opening on its tasks or, with `?view=runs`, its runs. */
export default async function CustomBenchmarkPage({
  params,
  searchParams,
}: {
  params: Promise<{ id: string }>;
  searchParams: Promise<{ view?: string; group?: string; issue?: string }>;
}) {
  const [{ id }, search] = await Promise.all([params, searchParams]);
  const benchmarkId = id.toLowerCase();
  return (
    <CustomBenchmarkDetail
      benchmarkId={benchmarkId}
      initialView={viewFrom(search.view, CUSTOM_BENCHMARK_VIEWS)}
      initialGroupId={search.group}
      issueId={search.issue}
    />
  );
}
