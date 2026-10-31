"use client";

import { useSyncExternalStore } from "react";
import { useIdentity } from "@/lib/identity";
import { TaskQaWorkspace, workspaceScope } from "./task-qa/workspace";
import type { TaskQaProps } from "./task-qa/types";

/** Hydration never ends once begun, so nothing here needs a subscription. */
const noSubscription = () => () => {};

/** A private entry point, remounted when its identity or workspace changes. An inline one
    waits for hydration: it restores a saved chat the server cannot know about. */
export function TaskQa(props: TaskQaProps) {
  const { identity, capabilities } = useIdentity();
  const hydrated = useSyncExternalStore(noSubscription, () => true, () => false);
  return capabilities.isAdmin && (hydrated || !props.inline) ? (
    <TaskQaWorkspace
      key={`${identity.userId}:${workspaceScope(props)}`}
      {...props}
    />
  ) : null;
}
