"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useEffect } from "react";

import { useZeroListChange } from "@/lib/zero-reads";

/** The first part of every key a task or benchmark is cached under. */
const ROOTS = ["tasks", "task", "task-preview-workspace", "launch-task", "custom-benchmarks"];

/** When the viewer's permission list moves, forget every task and benchmark read no page holds, and ask
 *  again, in place, for those one does: a page still readable keeps what was typed in it. */
export function AccessReset() {
  const client = useQueryClient();
  const generation = useZeroListChange();
  useEffect(/** Ask again at each generation. */ () => {
    if (generation === undefined) return;
    for (const root of ROOTS) {
      client.removeQueries({ queryKey: [root], type: "inactive" });
      // A refused re-read leaves nothing on screen: a task or fork comparison page shows only its error, a benchmark page
      // drops its data, and a list answers 200 without what the viewer lost.
      void client.invalidateQueries({ queryKey: [root] });
    }
  }, [client, generation]);
  return null;
}
