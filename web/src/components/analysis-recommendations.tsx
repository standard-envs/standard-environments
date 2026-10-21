"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { z } from "zod";
import { fetchAnalysisFile } from "@/data/analyses-client";
import { useIdentity } from "@/lib/identity";
import { withConfiguration } from "./ge-analysis-results";

const recommendationsSchema = z.object({
  suggestions: z.array(z.object({ id: z.string(), task: z.string(), configuration: z.string().optional(), where: z.string(), change: z.string(), expect: z.string() })),
});

/** Earlier recommendations beside the manual editor, preserving their analysis provenance. */
export function AnalysisRecommendations() {
  const params = useSearchParams();
  const analysisId = params?.get("previous_analysis");
  const { identity } = useIdentity();
  const query = useQuery({
    queryKey: ["analysis-recommendations", identity.userId, analysisId],
    enabled: Boolean(analysisId),
    queryFn: async ({ signal }) => recommendationsSchema.parse(JSON.parse((await fetchAnalysisFile(analysisId!, "recommendations.json", signal)).content)),
  });
  if (!analysisId) return null;
  return <aside className="space-y-3 border-b border-border-soft p-4 text-sm" aria-label="Analysis recommendations">
    <Link className="text-accent underline" href={`/benchmarks/analyses/${analysisId}`}>Recommendations from the baseline analysis</Link>
    <p>Edit prompts manually below, then run edited against committed. The next analysis can assess these recommendations.</p>
    {query.isPending ? <p>Loading recommendations…</p> : null}
    {query.error ? <p role="alert">{query.error.message}</p> : null}
    {query.data?.suggestions.map((s) => <details key={s.id}><summary>{withConfiguration(s)} · {s.where.replaceAll("_", " ")}</summary><p>{s.change}</p><p className="text-muted">Expected: {s.expect}</p></details>)}
  </aside>;
}
