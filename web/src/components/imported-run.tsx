import { Chip } from "@/components/ui/chip";
import { RowLink } from "@/components/ui/row-link";
import type { ImportedRun, Run } from "@/data/runs-client";
import { retainedCostLabel } from "@/lib/retained-metrics";

/** An import's points, a missing grade kept apart from a measured zero. */
export function importedPoints({ earned, available }: ImportedRun): string {
  return earned === null || available === null ? "—" : `${Number(earned.toFixed(2))}/${Number(available.toFixed(2))}`;
}

/** Why an import is no ordinary graded attempt; a regrade's chip opens the trial it regrades. */
export function ImportedLabel({ imported }: { imported: ImportedRun | undefined }) {
  if (!imported?.label) return null;
  if (!imported.sourceTrialId) return <Chip className="ml-1.5">{imported.label}</Chip>;
  return (
    <RowLink className="ml-1.5" href={`/trials/${imported.sourceTrialId}`} title="Open the original trial" onClick={(event) => event.stopPropagation()}>
      <Chip tone="accent">{imported.label}</Chip>
    </RowLink>
  );
}

/** A run's cost, or the spend its import recorded where the run has no cost of its own. */
export function runCostLabel(
  { costUsd, retainedMetrics, imported }: Pick<Run, "costUsd" | "retainedMetrics" | "imported">, missing = "Not recorded", includeCoverage = true,
): string {
  if (costUsd === null && imported?.usageUsd != null) {
    return `$${imported.usageUsd.toFixed(2)}${imported.unpriced ? " · partial" : ""}`;
  }
  return retainedCostLabel(costUsd, retainedMetrics, missing, includeCoverage);
}
