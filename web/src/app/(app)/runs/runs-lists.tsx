"use client";

import { useState } from "react";

import type { RunQuery } from "@/data/runs-client";

import { RunsActivity } from "./runs-activity";
import { RunsTable } from "./runs-table";

/** The in-progress strip above the runs table, both opening on the viewer's own runs (issue
 *  1830); clearing the table's Only mine widens both to every run the viewer may see. */
export function RunsLists({
  devUserId,
  scope = {},
  title,
  initialSearch,
}: {
  devUserId: string;
  scope?: RunQuery;
  title?: string;
  initialSearch?: string;
}) {
  const [mineOnly, setMineOnly] = useState(true);

  return (
    <>
      <RunsActivity
        devUserId={devUserId}
        scope={mineOnly ? { ...scope, submittedBy: devUserId } : scope}
      />
      <RunsTable
        devUserId={devUserId}
        scope={scope}
        title={title}
        initialSearch={initialSearch}
        mineOnly={mineOnly}
        onMineOnlyChange={setMineOnly}
      />
    </>
  );
}
