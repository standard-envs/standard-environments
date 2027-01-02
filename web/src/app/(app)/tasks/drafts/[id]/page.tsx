import type { Metadata } from "next";

import { DraftWorkbench } from "./workbench";

export const metadata: Metadata = { title: "Task draft" };

export default async function DraftWorkbenchPage({
  params,
  searchParams,
}: {
  params: Promise<{ id: string }>;
  searchParams: Promise<{ job?: string }>;
}) {
  const { id } = await params;
  const { job } = await searchParams;
  return <DraftWorkbench draftId={id} initialJobId={job} />;
}
