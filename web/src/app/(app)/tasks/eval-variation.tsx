import { skipToken, useQuery } from "@tanstack/react-query";
import Link from "next/link";

import { fetchEvalVariation, isVariationSource, refinementKeys } from "@/data/refinement-client";

import { evalHref } from "./evals-list";
import { evalFormHref } from "./workflows/workflow-addresses";

/** Share an owner's seed between the eval and its form, refreshing it when the form opens. */
export function useEvalVariation(userId: string, source: string | undefined) {
  return useQuery({
    queryKey: [...refinementKeys.eval(userId, source ?? ""), "variation"],
    queryFn: source && isVariationSource(source) ? ({ signal }) => fetchEvalVariation(source, signal) : skipToken,
    refetchOnMount: "always",
    retry: false,
  });
}

/** Link an eval or library task to its round's variation form. */
export function MakeVariationLink({ workflow, round, source }: { workflow: string; round: string; source: string }) {
  return (
    <Link className="button-secondary" href={`${evalFormHref(workflow, round)}?variation=${encodeURIComponent(source)}`}>
      Make variation
    </Link>
  );
}

/** Name the parent in the form preview or on the saved variation. */
function sourceLabel(task: boolean, preview: boolean): string {
  if (preview && task) return "Source task";
  if (preview) return "Source eval";
  if (task) return "Variation of a task";
  return "Variation of an eval";
}

/** The immediate source is either a library task or an eval, including one without tasks. */
export function VariationSource({ source, preview = false }: { source: string; preview?: boolean }) {
  if (!isVariationSource(source)) return null;
  const task = !source.startsWith("eval-");
  const href = task ? `/tasks/eval-library/${encodeURIComponent(source)}` : evalHref(source);
  return <Link className="text-accent underline" href={href}>{sourceLabel(task, preview)}</Link>;
}
