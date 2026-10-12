import { AnalysisView } from "./analysis-view";

/** One analysis of a round, run group or chosen task runs, by its id. */
export default async function AnalysisPage({
  params,
}: {
  params: Promise<{ analysisId: string }>;
}) {
  const { analysisId } = await params;
  return <AnalysisView analysisId={analysisId} />;
}
