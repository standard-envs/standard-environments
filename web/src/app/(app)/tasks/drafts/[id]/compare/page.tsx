import type { Metadata } from "next";

import { ForkComparisonSurface } from "./surface";

export const metadata: Metadata = { title: "Compare draft" };

export default async function ForkComparisonPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  return <ForkComparisonSurface draftId={id} />;
}
