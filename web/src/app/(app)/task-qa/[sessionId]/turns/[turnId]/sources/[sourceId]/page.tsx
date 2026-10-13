import { QaSourceView } from "./source-view";

/** Open the exact file retained with a private conversation turn. */
export default async function QaSourcePage({ params }: {
  params: Promise<{ sessionId: string; turnId: string; sourceId: string }>;
}) {
  return <QaSourceView {...await params} />;
}
