import { DocsReader } from "@/components/docs/docs-reader";

/** Read a stable published documentation route. */
export default async function DocsPage({ params }: { params: Promise<{ slug: string }> }) {
  const { slug } = await params;
  return <DocsReader slug={slug} />;
}
