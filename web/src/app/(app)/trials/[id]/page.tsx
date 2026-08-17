import { TrialReview } from "./trial-review";

export default async function TrialPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  return <TrialReview trialId={id} />;
}
