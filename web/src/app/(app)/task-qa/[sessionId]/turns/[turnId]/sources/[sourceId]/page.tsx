import type { Metadata } from "next";

import { QaSourceView } from "./source-view";

export const metadata: Metadata = { title: "Conversation source" };

/** Open the exact file retained with a private conversation turn. */
export default async function QaSourcePage({ params }: {
  params: Promise<{ sessionId: string; turnId: string; sourceId: string }>;
}) {
  return <QaSourceView {...await params} />;
}
