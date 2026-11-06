import { redirect } from "next/navigation";
import { DEFAULT_APP_PATH } from "@/lib/app-path";

/** Preserve shared guide links while keeping the application visible. */
export default async function DocsPage({ params, searchParams }: { params: Promise<{ slug: string }>; searchParams?: Promise<{ docsBlock?: string | string[] }> }) {
  const { slug } = await params;
  const passage = (await searchParams)?.docsBlock;
  const query = new URLSearchParams({ docs: slug });
  if (typeof passage === "string" && passage) query.set("docsBlock", passage);
  redirect(`${DEFAULT_APP_PATH}?${query}`);
}
