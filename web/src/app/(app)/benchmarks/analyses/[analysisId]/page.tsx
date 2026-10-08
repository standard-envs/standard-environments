import { RoundAnalysisView } from "./round-analysis-view";

/** One published round analysis, by its id. */
export default async function RoundAnalysisPage({
  params,
}: {
  params: Promise<{ analysisId: string }>;
}) {
  const { analysisId } = await params;
  return <RoundAnalysisView analysisId={analysisId} />;
}
