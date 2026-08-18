import { BenchTrial } from "./bench-trial";

export default async function BenchTrialPage({
  params,
}: {
  params: Promise<{ trial: string }>;
}) {
  const { trial } = await params;
  return <BenchTrial trialId={trial} />;
}
