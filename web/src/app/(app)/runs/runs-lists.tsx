"use client";

import { useState } from "react";

import type { RunQuery } from "@/data/runs-client";

import { RunsActivity } from "./runs-activity";
import { RunsTable } from "./runs-table";

/** A scoped in-progress strip and runs table share the Only mine filter, checked by default. */
export function RunsLists({
  devUserId,
  scope,
  title,
}: {
  devUserId: string;
  scope: RunQuery;
  title?: string;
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
        mineOnly={mineOnly}
        onMineOnlyChange={setMineOnly}
      />
    </>
  );
}
