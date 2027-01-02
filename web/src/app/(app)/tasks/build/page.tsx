"use client";

import { TaskQa } from "@/components/task-qa";
import { BUILDER } from "@/components/task-qa/builder";
import { WorkspaceHeader } from "@/components/workspace-header";
import { useChatAccess } from "@/data/chat-access";
import { useIdentity } from "@/lib/identity";
import { useDocumentTitle } from "@/lib/page-title";

/** The builder chat, on its own page because it starts with no selection. */
export default function BuildBenchmarkPage() {
  const { capabilities } = useIdentity();
  const access = useChatAccess(BUILDER.name);
  useDocumentTitle("Build with agent");
  if (!capabilities.canWrite) {
    return <p role="alert" className="p-6 text-sm text-warn">The benchmark builder needs an account that can create benchmarks.</p>;
  }
  if (access.known && !access.shown) {
    return <p role="alert" className="p-6 text-sm text-warn">The benchmark builder is not open to your account.</p>;
  }
  return (
    <div className="flex h-full min-h-0 flex-col">
      <WorkspaceHeader title="Build with agent" description="Turn a goal into a private custom benchmark." />
      <div className="min-h-0 flex-1">
        <TaskQa inline plugin={BUILDER} />
      </div>
    </div>
  );
}
