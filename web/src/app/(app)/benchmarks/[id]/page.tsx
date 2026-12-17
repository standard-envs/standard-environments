import { viewFrom } from "@/lib/benchmark-views";

import { BenchmarkDetail } from "./benchmark-detail";
import { catalogViews } from "./catalog-views";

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
  const datasetId = id.toLowerCase();
  return (
    <BenchmarkDetail
      datasetId={datasetId}
      initialDomain={search.domain ?? search.sector ?? ""}
      initialCategory={search.category ?? ""}
      initialView={viewFrom(search.view, catalogViews(datasetId))}
      initialGroupId={search.group}
    />
  );
}
