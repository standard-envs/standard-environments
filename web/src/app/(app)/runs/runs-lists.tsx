"use client";

import { useState } from "react";

import type { RunQuery } from "@/data/runs-client";

import { RunsActivity } from "./runs-activity";
import { RunsTable } from "./runs-table";

/** The in-progress strip above the runs table, sharing its Only mine filter: on by default
 *  (issue 1830) but off for a `?q=` link; clearing it widens both to every visible run. */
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
  // The retry, replacement and regrade links may name another account's job. Review note:
  // the choice lasts until the next `?q=` link, as the table's other filters do; a
  // production account change is a full AuthKit redirect, so it never crosses accounts.
  const [mineOnly, setMineOnly] = useState(!initialSearch);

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
