"use client";

import { TaskQa } from "@/components/task-qa";
import type { QaPlugin } from "@/components/task-qa/types";
import { WorkspaceHeader } from "@/components/workspace-header";
import { useIdentity } from "@/lib/identity";

const BUILDER: QaPlugin = {
  name: "benchmark-builder",
  title: "Benchmark builder",
  heading: "Say what you want to measure.",
  intro: "Describe the work you care about. The agent picks tasks from the public catalog, shows you the list, and builds a private benchmark when you say go. It never starts a run.",
  placeholder: "What do you want to measure?",
};

/** The builder chat, on its own page because it starts with no selection. */
export default function BuildBenchmarkPage() {
  const { capabilities } = useIdentity();
  if (!capabilities.isAdmin || !capabilities.canWrite) {
    return <p role="alert" className="p-6 text-sm">The benchmark builder is for admins for now.</p>;
  }
  return (
    <div className="flex h-[calc(100dvh-3.5rem)] min-h-0 flex-col">
      <WorkspaceHeader eyebrow="evaluations" title="Build with agent" description="Turn a goal into a private custom benchmark." />
      <div className="min-h-0 flex-1">
        <TaskQa inline plugin={BUILDER} />
      </div>
    </div>
  );
}
