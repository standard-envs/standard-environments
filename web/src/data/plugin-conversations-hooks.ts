"use client";

import { useZeroPluginConversations, type PluginHistoryAfter, type ZeroPluginConversation } from "@/lib/zero-reads";

import { usePluginHistoryPage } from "./plugin-history-hooks";
import {
  fetchPluginConversations,
  pluginConversationFromWire,
  pluginConversationWireSchema,
  type PluginConversation,
} from "./plugin-settings-client";

/** Validate Zero conversation rows and ensure none belong to another plugin. */
function parseConversationRows(rows: readonly ZeroPluginConversation[], plugin: string): PluginConversation[] | undefined {
  const parsed = pluginConversationWireSchema.array().safeParse(rows.map(/** Preserve the stored timestamp verbatim. */ (row) => ({
    session_id: row.sessionId, owner_id: row.ownerId, status: row.status, agent: row.agent, model: row.model,
    error: null, created_at: row.createdAt, files: row.files,
  })));
  return parsed.success && rows.every(/** Never display another plugin's row. */ (row) => row.plugin === plugin)
    ? parsed.data.map(pluginConversationFromWire) : undefined;
}

/** A conversation page from the replica, or REST once the replica cannot answer. */
export function usePluginConversationsPage(plugin: string, after?: PluginHistoryAfter) {
  return usePluginHistoryPage(plugin, after, {
    noun: "conversations",
    useZero: useZeroPluginConversations,
    parseRows: parseConversationRows,
    fetchPage: fetchPluginConversations,
  });
}
