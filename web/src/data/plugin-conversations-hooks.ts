"use client";

import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { z } from "zod";

import { useIdentity } from "@/lib/identity";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { zeroQueryStatus } from "@/lib/zero-query";
import { useZeroListChange, useZeroPluginConversations, type PluginConversationAfter } from "@/lib/zero-reads";

import { ApiRequestError } from "./client";
import { PLUGINS_KEY } from "./plugin-cards-hooks";
import { fetchPluginConversations, pluginConversationFromWire, pluginConversationWireSchema, pluginCursor, PLUGIN_HISTORY_PAGE_SIZE, type PluginConversation } from "./plugin-settings-client";

/** Normalize UTC offsets and pad fractions without passing microseconds through Date. */
function canonicalConversationAfter(after: PluginConversationAfter): PluginConversationAfter | undefined {
  const matched = /^(.*T\d{2}:\d{2}:\d{2})(?:\.(\d{1,6}))?(Z|[+-]\d{2}:\d{2})$/.exec(after.createdAt);
  if (!matched || !z.iso.datetime({ offset: true }).safeParse(after.createdAt).success) return undefined;
  const instant = new Date(`${matched[1]}${matched[3]}`);
  if (!Number.isFinite(instant.valueOf())) return undefined;
  const seconds = instant.toISOString().slice(0, -5);
  const createdAt = `${seconds}.${(matched[2] ?? "").padEnd(6, "0")}Z`;
  return z.iso.datetime({ precision: 6 }).safeParse(createdAt).success ? { createdAt, id: after.id } : undefined;
}

/** A conversation page from the replica, or REST once the replica cannot answer. */
export function usePluginConversationsPage(plugin: string, after?: PluginConversationAfter) {
  const { identity, capabilities } = useIdentity();
  const enabled = capabilities.isAdmin;
  const listGeneration = useZeroListChange();
  const canonical = useMemo(/** REST dates may carry offsets or fewer fractional digits. */ () => after && canonicalConversationAfter(after), [after]);
  const rows = useZeroPluginConversations(plugin, canonical, enabled && (!after || canonical !== undefined));
  const replica = useMemo(/** Validate the complete index before allowing it to replace REST. */ () => {
    if (!Array.isArray(rows)) return undefined;
    const parsed = pluginConversationWireSchema.array().safeParse(rows.map(/** Preserve the stored timestamp verbatim. */ (row) => ({
      session_id: row.sessionId, owner_id: row.ownerId, status: row.status, agent: row.agent, model: row.model,
      error: null, created_at: row.createdAt, files: row.files,
    })));
    return parsed.success && rows.every(/** Never display another plugin's row. */ (row) => row.plugin === plugin)
      ? parsed.data.map(pluginConversationFromWire) : undefined;
  }, [rows, plugin]);
  const waiting = rows === ZERO_PENDING;
  const revoked = rows && typeof rows === "object" && "zeroReadRevokedAt" in rows ? rows.zeroReadRevokedAt : undefined;
  const scope = JSON.stringify([identity.userId, identity.role, enabled, plugin]);
  const [authority, setAuthority] = useState({ scope, revoked });
  if (authority.scope !== scope || (revoked !== undefined && authority.revoked !== revoked)) setAuthority({ scope, revoked });
  const generation = authority.scope === scope ? revoked ?? authority.revoked : revoked;
  const cursor = after ? pluginCursor(after.createdAt, after.id) : undefined;
  const rest = useQuery({
    queryKey: [...PLUGINS_KEY, plugin, "conversations", identity.userId, enabled, cursor, generation, listGeneration],
    queryFn: /** REST rechecks this viewer's access before answering. */ ({ signal }) => fetchPluginConversations(plugin, { limit: PLUGIN_HISTORY_PAGE_SIZE + 1, cursor }, signal),
    enabled: enabled && replica === undefined && !waiting,
  });
  const status = zeroQueryStatus(replica !== undefined, rest, waiting);
  const denied = rest.error instanceof ApiRequestError && [401, 403, 404].includes(rest.error.status);
  let data: PluginConversation[] | undefined;
  if (enabled && !waiting) {
    if (replica !== undefined) data = replica;
    else if (!denied) data = rest.data;
  }
  return { ...status, authority: JSON.stringify([scope, generation, listGeneration]), zeroPending: waiting, data,
    isSuccess: !waiting && enabled && (replica !== undefined || rest.isSuccess),
    isFetching: waiting || (replica === undefined && rest.isFetching), refetch: rest.refetch };
}
