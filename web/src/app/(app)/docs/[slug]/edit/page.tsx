import { DocsEditor } from "@/components/docs/docs-editor";

/** Open a documentation draft in the full-screen visual editor. */
export default async function DocsEditPage({ params }: { params: Promise<{ slug: string }> }) {
  const { slug } = await params;
  return <DocsEditor slug={slug} />;
}
