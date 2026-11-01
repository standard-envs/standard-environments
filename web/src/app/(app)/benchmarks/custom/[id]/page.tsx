import { CustomBenchmarkDetail } from "./custom-benchmark-detail";

/** One of the caller's custom benchmarks, opening on its tasks or, with `?view=runs`, its runs. */
export default async function CustomBenchmarkPage({
  params,
  searchParams,
}: {
  params: Promise<{ id: string }>;
  searchParams: Promise<{ view?: string; group?: string; issue?: string }>;
}) {
  const [{ id }, search] = await Promise.all([params, searchParams]);
  return (
    <CustomBenchmarkDetail
      benchmarkId={id}
      initialView={
        search.view === "runs" || search.view === "scores" || search.view === "prompts" || search.view === "analyze" || search.view === "qa" || search.view === "leaderboard"
          ? search.view
          : "tasks"
      }
      initialGroupId={search.group}
      issueId={search.issue}
    />
  );
}
