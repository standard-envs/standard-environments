import { WorkflowSettingsView } from "./workflow-settings";

/** The loop settings of one workflow, or with `?lane=` of one of its lanes. */
export default async function WorkflowSettingsPage({ params, searchParams }: {
  params: Promise<{ workflowId: string }>;
  searchParams: Promise<{ lane?: string | string[] }>;
}) {
  const { workflowId } = await params;
  const { lane } = await searchParams;
  return <WorkflowSettingsView workflowId={workflowId} lane={typeof lane === "string" && lane ? lane : undefined} />;
}
