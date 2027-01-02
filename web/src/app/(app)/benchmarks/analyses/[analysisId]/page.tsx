import type { Metadata } from "next";

import { AnalysisView } from "./analysis-view";

export const metadata: Metadata = { title: "Analysis" };

/** One analysis of a round, run group or chosen task runs, by its id. */
export default async function AnalysisPage({
  params,
}: {
  params: Promise<{ analysisId: string }>;
}) {
  const { analysisId } = await params;
  return <AnalysisView analysisId={analysisId} />;
}
