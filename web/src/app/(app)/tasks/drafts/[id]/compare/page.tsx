import { ForkComparisonSurface } from "./surface";

export default async function ForkComparisonPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  return <ForkComparisonSurface draftId={id} />;
}
