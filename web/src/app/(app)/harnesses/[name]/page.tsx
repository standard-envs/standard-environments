import { HarnessSource } from "../source";

/** Open a harness file at a shareable, immutable source revision. */
export default async function HarnessPage({
  params,
  searchParams,
}: {
  params: Promise<{ name: string }>;
  searchParams: Promise<{ path?: string; view?: string; revision?: string }>;
}) {
  const query = await searchParams;
  return (
    <HarnessSource
      name={(await params).name}
      initialPath={query.path}
      initialView={query.view === "adapter" ? "adapter" : "original"}
      initialRevision={query.revision}
    />
  );
}
