"use client";

import { useIdentity } from "@/lib/identity";
import { TaskQaWorkspace } from "./task-qa/workspace";
import type { TaskQaProps } from "./task-qa/types";

/** A private entry point, remounted when its identity or workspace changes. */
export function TaskQa(props: TaskQaProps) {
  const { identity, capabilities } = useIdentity();
  return capabilities.isAdmin ? (
    <TaskQaWorkspace
      key={`${identity.userId}:${props.plugin?.name ?? props.benchmarkId ?? "my-tasks"}`}
      {...props}
    />
  ) : null;
}
