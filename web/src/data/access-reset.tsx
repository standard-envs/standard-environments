"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useEffect } from "react";

import { RUN_ROOTS } from "@/lib/query-client";
import { useZeroListChange } from "@/lib/zero-reads";

/** The first part of every key a task, benchmark or run is cached under. */
const ROOTS = ["tasks", "task", "task-preview-workspace", "launch-task", "custom-benchmarks", ...RUN_ROOTS];

/** When the viewer's permission list moves, forget every task, benchmark and run read no page holds, and ask
 *  again, in place, for those one does: a page still readable keeps what was typed in it. */
export function AccessReset() {
  const client = useQueryClient();
  const generation = useZeroListChange();
  useEffect(/** Ask again at each generation. */ () => {
    if (generation === undefined) return;
    for (const root of ROOTS) {
      client.removeQueries({ queryKey: [root], type: "inactive" });
      // Review finding (mask the rows until they are re-read) shown invalid: after a refused or failed re-read a task or fork
      // comparison page shows only its error, a benchmark page drops its data, and My organization goes with the membership.
      // Rows already on screen stay only while the API hangs on every request, and a mask would wipe what was typed
      // whenever the viewer's own permission list moves.
      void client.invalidateQueries({ queryKey: [root] });
    }
  }, [client, generation]);
  return null;
}
