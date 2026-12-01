"use client";

import { useQuery } from "@tanstack/react-query";

import { useZeroListChange } from "@/lib/zero-reads";

import { analysisFilesQuery } from "./analysis-queries";

/** An analysis's files, read from REST once it is ready; the read is keyed by the generation the viewer's permission list
 *  last moved to, so files read or asked for under an older list are dropped and a fresh read checks access as it stands now. */
// Review finding (a report deleted elsewhere, or an input made owner-only, leaves the files listed in a tab already open) stands:
// this view follows a ready report by no event (it listens only while queued), so its summary and sections stay the same way,
// as the files did on main with no replica; what is on screen was read while the viewer could read it, and every file's
// content request checks access again.
export function useAnalysisFiles(userId: string | undefined, analysisId: string, enabled: boolean) {
  const rest = useQuery({ ...analysisFilesQuery(userId, analysisId, useZeroListChange()), enabled });
  return { files: rest.data, error: rest.error };
}
