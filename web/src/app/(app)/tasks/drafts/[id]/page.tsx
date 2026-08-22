import { DraftWorkbench } from "./workbench";

export default async function DraftWorkbenchPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  return <DraftWorkbench draftId={id} />;
}
