"use client";

import { useSyncExternalStore } from "react";
import { useChatAccess } from "@/data/chat-access";
import { useIdentity } from "@/lib/identity";
import { TaskQaWorkspace, workspaceScope } from "./task-qa/workspace";
import { TASK_QA_PLUGIN, type TaskQaProps } from "./task-qa/types";

/** Hydration never ends once begun, so nothing here needs a subscription. */
const noSubscription = () => () => {};

/** A private entry point, remounted when its identity or workspace changes. An inline one
    waits for hydration: it restores a saved chat the server cannot know about. Its plugin's
    launch switch and the caller's pick decide who may start one; saved ones stay readable. */
export function TaskQa(props: TaskQaProps) {
  const { identity } = useIdentity();
  const name = props.plugin?.name ?? TASK_QA_PLUGIN;
  const access = useChatAccess(name, props.benchmarkId);
  const hydrated = useSyncExternalStore(noSubscription, () => true, () => false);
  if (access.failed) {
    return <p role="alert" className="p-4 text-[13px] text-err">Could not check who may use {props.plugin?.title ?? "Task QA"}. Reload the page to try again.</p>;
  }
  if (!access.shown || !(hydrated || !props.inline)) return null;
  return (
    <TaskQaWorkspace
      key={`${identity.userId}:${workspaceScope(props)}`}
      {...props}
      blocked={access.closed ? "closed" : access.needsPick ? "pick" : undefined}
    />
  );
}
