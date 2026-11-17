"use client";

import { useSyncExternalStore } from "react";
import { useChatAccess } from "@/data/chat-access";
import { useIdentity } from "@/lib/identity";
import { useMarkContent } from "@/lib/page-reads";
import { TaskQaWorkspace, workspaceScope } from "./task-qa/workspace";
import { TASK_QA_PLUGIN, type TaskQaProps } from "./task-qa/types";

/** Hydration never ends once begun, so nothing here needs a subscription. */
const noSubscription = () => () => {};

/** A private entry point, remounted when its identity or workspace changes; an inline one waits for
    hydration to restore a saved chat. The switch and the caller's pick gate starting, not reading. */
export function TaskQa(props: TaskQaProps) {
  const { identity } = useIdentity();
  const name = props.plugin?.name ?? TASK_QA_PLUGIN;
  const access = useChatAccess(name, props.benchmarkId);
  const hydrated = useSyncExternalStore(noSubscription, () => true, () => false);
  useMarkContent(!access.failed && access.shown && (hydrated || !props.inline));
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
