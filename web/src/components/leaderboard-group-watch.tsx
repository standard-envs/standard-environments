"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { fetchGroupWatch, GROUP_OWNERS, saveGroupWatch, type GroupOwnerKind } from "@/data/leaderboard-group-owners";

/** The switch that starts an analysis of a saved group's new trials when its runs finish, with no
 *  one opening the board; each analysis runs under the launch rules as whoever turned it on. */
export function GroupWatchToggle({ ownerKind, ownerId, groupId, devUserId }: {
  ownerKind: GroupOwnerKind;
  ownerId: string;
  groupId: string;
  devUserId: string;
}) {
  const queryClient = useQueryClient();
  const owner = GROUP_OWNERS[ownerKind];
  const path = owner.watchPath(ownerId, groupId);
  const queryKey = [...owner.key(devUserId, ownerId), "watch", groupId];
  const read = useQuery({ queryKey, queryFn: /** Read whether the group is watched. */ ({ signal }) => fetchGroupWatch(path, signal) });
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string>();

  /** Save the choice and show what the server kept; a refusal leaves it as it was. */
  async function change(watched: boolean) {
    setSaving(true); setError(undefined);
    try {
      const saved = await saveGroupWatch(path, watched);
      // A read still going may have started before this write landed.
      await queryClient.cancelQueries({ queryKey });
      queryClient.setQueryData(queryKey, saved);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not change this.");
    } finally {
      setSaving(false);
    }
  }

  return <div className="text-sm">
    <label className="inline-flex items-center gap-2">
      <input type="checkbox" checked={read.data ?? false} disabled={read.isPending || read.isError || saving} onChange={/** Save the new choice. */ (event) => void change(event.target.checked)} />
      Analyze new trials when this group&apos;s runs finish
    </label>
    {read.isError && <p role="alert">Could not read whether this group is watched.</p>}
    {error && <p role="alert">{error}</p>}
  </div>;
}
