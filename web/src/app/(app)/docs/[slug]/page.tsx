import { redirect } from "next/navigation";
import { DEFAULT_APP_PATH } from "@/lib/app-path";

/** Preserve shared guide links while keeping the application visible. */
export default async function DocsPage({ params }: { params: Promise<{ slug: string }> }) {
  const { slug } = await params;
  redirect(`${DEFAULT_APP_PATH}?${new URLSearchParams({ docs: slug })}`);
}
