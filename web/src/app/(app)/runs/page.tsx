import { RunsSurface } from "./runs-surface";

export default async function RunsPage({
  searchParams,
}: {
  searchParams: Promise<{ q?: string }>;
}) {
  const search = await searchParams;
  return <RunsSurface initialSearch={search.q ?? ""} />;
}
