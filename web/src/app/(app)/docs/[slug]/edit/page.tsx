import type { Metadata } from "next";

import { DocsEditor } from "@/components/docs/docs-editor";

export const metadata: Metadata = { title: "Edit documentation" };

/** Open a documentation draft in the full-screen visual editor. */
export default async function DocsEditPage({ params }: { params: Promise<{ slug: string }> }) {
  const { slug } = await params;
  return <DocsEditor slug={slug} />;
}
