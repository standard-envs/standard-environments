import type { Metadata } from "next";

import { EvalPageView } from "./eval-page";

export const metadata: Metadata = { title: "Eval" };

/** The page of one eval. */
export default async function EvalPage({ params }: { params: Promise<{ evalId: string }> }) {
  const { evalId } = await params;
  return <EvalPageView evalId={evalId} />;
}
