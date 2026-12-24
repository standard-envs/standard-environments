import { EvalPageView } from "./eval-page";

/** The page of one eval. */
export default async function EvalPage({ params }: { params: Promise<{ evalId: string }> }) {
  const { evalId } = await params;
  return <EvalPageView evalId={evalId} />;
}
