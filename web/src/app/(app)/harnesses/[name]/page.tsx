import type { Metadata } from "next";

import { HarnessSource } from "../source";

/** Use the harness slug as the browser tab title. */
export async function generateMetadata({
  params,
}: {
  params: Promise<{ name: string }>;
}): Promise<Metadata> {
  return { title: (await params).name };
}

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
      initialView={query.view === "adapter" || query.view === "original" ? query.view : undefined}
      initialRevision={query.revision}
    />
  );
}
