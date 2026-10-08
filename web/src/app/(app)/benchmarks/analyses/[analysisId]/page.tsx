import { RoundAnalysisView } from "./round-analysis-view";

export default async function RoundAnalysisPage({
  params,
}: {
  params: Promise<{ analysisId: string }>;
}) {
  const { analysisId } = await params;
  return <RoundAnalysisView analysisId={analysisId} />;
}
