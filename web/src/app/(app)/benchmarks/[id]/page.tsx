import type { Metadata } from "next";

import { viewFrom } from "@/lib/benchmark-views";

import { BenchmarkDetail } from "./benchmark-detail";
import { catalogViews } from "./catalog-views";

/** Use the lowercased benchmark slug until the client fetches its full title. */
export async function generateMetadata({
  params,
}: {
  params: Promise<{ id: string }>;
}): Promise<Metadata> {
  return { title: (await params).id.toLowerCase() };
}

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
