import type { Metadata } from "next";

import { HarnessSource } from "../../source";

export const metadata: Metadata = { title: "Harness version" };

/** Browse an exact private source snapshot. */
export default async function HarnessVersionPage({
  params,
}: {
  params: Promise<{ versionId: string }>;
}) {
  return <HarnessSource name={(await params).versionId} privateVersion />;
}
