import { HarnessSource } from "../../source";

/** Browse an exact private source snapshot. */
export default async function HarnessVersionPage({
  params,
}: {
  params: Promise<{ versionId: string }>;
}) {
  return <HarnessSource name={(await params).versionId} privateVersion />;
}
