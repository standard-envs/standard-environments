import { EvalLibraryTaskPageView } from "./eval-library-task-page";

/** The page of one Eval library task. */
export default async function EvalLibraryTaskPage({ params }: { params: Promise<{ taskId: string }> }) {
  const { taskId } = await params;
  return <EvalLibraryTaskPageView taskId={taskId} />;
}
