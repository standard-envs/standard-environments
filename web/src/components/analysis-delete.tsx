"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { RowMenu } from "@/components/ui/row-menu";
import {
  AnalysisActionError,
  deleteAnalysis,
  previewAnalysisDeletion,
  type Analysis,
  type AnalysisDeletionPreview,
} from "@/data/analyses-client";
import { useIdentity } from "@/lib/identity";

import { errorText } from "./delete-notes";

/** "1 comparison" or "N comparisons". */
function comparisons(count: number): string {
  return `${count} comparison${count === 1 ? "" : "s"}`;
}

/** What the confirm says goes, and which follow-ups lose their link and close to
 * their launchers and admins. */
export function deletionQuestion(preview: AnalysisDeletionPreview): string {
  const what = preview.comparisons
    ? `Delete this analysis and the ${comparisons(preview.comparisons)} built on it?`
    : "Delete this analysis?";
  const followups = preview.clearedFollowups;
  if (!followups) return what;
  return followups === 1
    ? `${what} 1 follow-up keeps its report but loses its link to this analysis, and only its launcher and admins can open it from then on.`
    : `${what} ${followups} follow-ups keep their report but lose their links to this analysis, and only their launchers and admins can open them from then on.`;
}

/** A ⋯ menu on an analysis the viewer may delete (its launcher or an admin, once it has
    finished): Delete analysis…, previewed then confirmed in place; *onDeleted* runs after. */
export function AnalysisDeleteMenu({ analysis, onDeleted }: { analysis: Analysis; onDeleted?: (analysisIds: readonly string[]) => void }) {
  const { identity } = useIdentity();
  const queryClient = useQueryClient();
  const [preview, setPreview] = useState<AnalysisDeletionPreview | null>(null);
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);
  if (!analysis.canDelete) return null;

  /** Asks the server what this delete removes; it refuses one it will not delete. */
  async function start() {
    setBusy(true);
    setError(undefined);
    try {
      setPreview(await previewAnalysisDeletion(analysis.analysisId));
    } catch (failure) {
      setError(errorText(failure, "Delete preview failed"));
    } finally {
      setBusy(false);
    }
  }

  /** Reconcile every deleted report, including dependent comparisons. */
  async function gone(deleted: readonly string[]) {
    onDeleted?.(deleted);
    for (const id of deleted) {
      queryClient.removeQueries({ queryKey: ["analyses", identity.userId, id] });
      queryClient.removeQueries({ queryKey: ["analysis-metric-file", identity.userId, id] });
    }
    // Analyze reads reports and saved comparisons through its own query families.
    await Promise.all(["analyses", "comparison-history", "analyze-metrics"].map((family) =>
      queryClient.invalidateQueries({ queryKey: [family, identity.userId] })));
  }

  /** Deletes the previewed set, drops the deleted ones' cached reads, then rereads every
      analysis list; *onDeleted* goes first so a page leaves before its read 404s. */
  async function confirm() {
    if (!preview) return;
    setBusy(true);
    try {
      const deleted = await deleteAnalysis(analysis.analysisId, preview.previewToken);
      await gone(deleted);
    } catch (failure) {
      try {
        await previewAnalysisDeletion(analysis.analysisId);
      } catch (recheck) {
        if (recheck instanceof AnalysisActionError && recheck.status === 404) {
          await gone(preview.analysisIds);
          return;
        }
      }
      setError(errorText(failure, "Delete failed"));
    } finally {
      setPreview(null);
      setBusy(false);
    }
  }

  return (
    <span className="flex flex-wrap items-center gap-1.5">
      {preview ? (
        <>
          <span className="text-[11px] text-muted">{deletionQuestion(preview)}</span>
          <Button size="sm" variant="danger" disabled={busy} onClick={() => void confirm()}>
            Delete analysis
          </Button>
          <Button size="sm" variant="ghost" autoFocus disabled={busy} onClick={() => setPreview(null)}>
            Keep
          </Button>
        </>
      ) : (
        <RowMenu
          label={`Actions for analysis ${analysis.analysisId.slice(0, 8)}`}
          disabled={busy}
          items={[{ label: "Delete analysis…", tone: "danger", onSelect: () => void start() }]}
        />
      )}
      {error ? (
        <span role="alert" className="text-[11px] text-err">
          {error}
        </span>
      ) : null}
    </span>
  );
}
