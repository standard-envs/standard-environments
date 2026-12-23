import { WorkflowPageView } from "./workflow-page";

/** One workflow's page: its finished runs, or with `?view=log` the log of their end events. */
export default async function WorkflowPage({
  params,
  searchParams,
}: {
  params: Promise<{ workflowId: string }>;
  searchParams: Promise<{ view?: string }>;
}) {
  const [{ workflowId }, { view }] = await Promise.all([params, searchParams]);
  return <WorkflowPageView workflowId={workflowId} log={view === "log"} />;
}
