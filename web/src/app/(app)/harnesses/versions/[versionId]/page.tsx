import type { Metadata } from "next";

import { HarnessSource } from "../../source";

/** Include the version ID prefix in the initial browser tab title. */
export async function generateMetadata({
  params,
}: {
  params: Promise<{ versionId: string }>;
}): Promise<Metadata> {
  return { title: `Harness version ${(await params).versionId.slice(0, 8)}` };
}

/** Browse an exact private source snapshot. */
export default async function HarnessVersionPage({
  params,
}: {
  params: Promise<{ versionId: string }>;
}) {
  return <HarnessSource name={(await params).versionId} privateVersion />;
}
