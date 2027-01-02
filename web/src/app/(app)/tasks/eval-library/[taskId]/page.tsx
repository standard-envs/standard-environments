import type { Metadata } from "next";

import { EvalLibraryTaskPageView } from "./eval-library-task-page";

export const metadata: Metadata = { title: "Eval library task" };

/** The page of one Eval library task. */
export default async function EvalLibraryTaskPage({ params }: { params: Promise<{ taskId: string }> }) {
  const { taskId } = await params;
  return <EvalLibraryTaskPageView taskId={taskId} />;
}
