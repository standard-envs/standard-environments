import { CATALOG_BENCHMARK_VIEWS, viewFrom } from "@/lib/benchmark-views";

import { BenchmarkDetail } from "./benchmark-detail";

export default async function BenchmarkDetailPage({
  params,
  searchParams,
}: {
  params: Promise<{ id: string }>;
  searchParams: Promise<{
    domain?: string;
    category?: string;
    sector?: string;
    view?: string;
    group?: string;
  }>;
}) {
  const [{ id }, search] = await Promise.all([params, searchParams]);
  return (
    <BenchmarkDetail
      datasetId={id}
      initialDomain={search.domain ?? search.sector ?? ""}
      initialCategory={search.category ?? ""}
      initialView={viewFrom(search.view, CATALOG_BENCHMARK_VIEWS)}
      initialGroupId={search.group}
    />
  );
}
