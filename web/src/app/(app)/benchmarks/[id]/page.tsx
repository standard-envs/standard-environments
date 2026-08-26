import { BenchmarkDetail } from "./benchmark-detail";

export default async function BenchmarkDetailPage({
  params,
  searchParams,
}: {
  params: Promise<{ id: string }>;
  searchParams: Promise<{ sector?: string }>;
}) {
  const [{ id }, { sector }] = await Promise.all([params, searchParams]);
  return <BenchmarkDetail datasetId={id} initialSector={sector ?? ""} />;
}
