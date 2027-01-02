import type { Metadata } from "next";

import { TrialReview } from "./trial-review";

export const metadata: Metadata = { title: "Trial" };

export default async function TrialPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  return <TrialReview trialId={id} />;
}
