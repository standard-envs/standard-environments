import type { Metadata } from "next";

import { BenchTrial } from "./bench-trial";

export const metadata: Metadata = { title: "Trial" };

export default async function BenchTrialPage({
  params,
}: {
  params: Promise<{ trial: string }>;
}) {
  const { trial } = await params;
  return <BenchTrial trialId={trial} />;
}
