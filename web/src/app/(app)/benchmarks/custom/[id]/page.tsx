import { CustomBenchmarkDetail } from "./custom-benchmark-detail";

/** One of the caller's custom benchmarks, opening on its tasks or, with `?view=runs`, its runs. */
export default async function CustomBenchmarkPage({
  params,
  searchParams,
}: {
  params: Promise<{ id: string }>;
  searchParams: Promise<{ view?: string; group?: string }>;
}) {
  const [{ id }, search] = await Promise.all([params, searchParams]);
  return (
    <CustomBenchmarkDetail
      benchmarkId={id}
      initialView={search.view === "runs" ? "runs" : "tasks"}
      initialGroupId={search.group}
    />
  );
}
