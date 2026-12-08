"use client";

import { useZeroPluginRuns, type PluginHistoryAfter, type ZeroPluginRun } from "@/lib/zero-reads";

import { usePluginHistoryPage } from "./plugin-history-hooks";
import {
  fetchPluginRuns,
  pluginRunFromWire,
  pluginRunWireSchema,
  type PluginRun,
} from "./plugin-settings-client";

/** Validate Zero run rows and ensure none belong to another plugin or another owner. */
function parseRunRows(rows: readonly ZeroPluginRun[], plugin: string, userId: string): PluginRun[] | undefined {
  const parsed = pluginRunWireSchema.array().safeParse(rows.map(/** Preserve the stored timestamp verbatim. */ (row) => ({
    analysis_id: row.analysisId, target_kind: row.targetKind, status: row.status,
    producer: row.producer, model: row.model, error: null, created_at: row.createdAt,
  })));
  return parsed.success && rows.every(/** Never display another plugin's or another user's owner-only row. */ (row) =>
    row.plugin === plugin && (row.ownerId == null || row.ownerId === userId))
    ? parsed.data.map(pluginRunFromWire) : undefined;
}

/** A plugin run page from the replica, or REST once the replica cannot answer. */
export function usePluginRunsPage(plugin: string, after?: PluginHistoryAfter) {
  return usePluginHistoryPage(plugin, after, {
    noun: "runs",
    useZero: useZeroPluginRuns,
    parseRows: parseRunRows,
    fetchPage: fetchPluginRuns,
  });
}
