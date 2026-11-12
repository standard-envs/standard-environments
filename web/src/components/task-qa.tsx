"use client";

import Link from "next/link";
import { useSyncExternalStore } from "react";
import { pluginSettingsHref } from "@/app/(app)/settings/settings-sections";
import { buttonVariants } from "@/components/ui/button";
import { useChatAccess } from "@/data/chat-access";
import { useIdentity } from "@/lib/identity";
import { TaskQaWorkspace, workspaceScope } from "./task-qa/workspace";
import { TASK_QA_PLUGIN, type TaskQaProps } from "./task-qa/types";

/** Hydration never ends once begun, so nothing here needs a subscription. */
const noSubscription = () => () => {};

/** A private entry point, remounted when its identity or workspace changes. An inline one
    waits for hydration: it restores a saved chat the server cannot know about. Its plugin's
    launch switch decides who sees it, and a caller with no pick of their own is sent to save one. */
export function TaskQa(props: TaskQaProps) {
  const { identity } = useIdentity();
  const name = props.plugin?.name ?? TASK_QA_PLUGIN;
  const access = useChatAccess(name);
  const hydrated = useSyncExternalStore(noSubscription, () => true, () => false);
  if (access.failed) {
    return <p role="alert" className="p-4 text-[13px] text-err">Could not check who may use {props.plugin?.title ?? "Task QA"}. Reload the page to try again.</p>;
  }
  if (!access.shown || !(hydrated || !props.inline)) return null;
  if (access.needsPick) {
    return (
      <div role="status" className="flex flex-wrap items-center gap-3 p-4 text-[13px] text-muted">
        <span>Choose the harness, model and credential your {props.plugin?.title ?? "Task QA"} conversations run on.</span>
        <Link href={pluginSettingsHref(name)} className={buttonVariants({ variant: "default", size: "sm" })}>
          Set up
        </Link>
      </div>
    );
  }
  return (
    <TaskQaWorkspace
      key={`${identity.userId}:${workspaceScope(props)}`}
      {...props}
    />
  );
}
