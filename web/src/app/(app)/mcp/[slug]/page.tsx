import type { Metadata } from "next";

import { McpSource } from "../source";

/** Use the MCP server slug as the browser tab title. */
export async function generateMetadata({
  params,
}: {
  params: Promise<{ slug: string }>;
}): Promise<Metadata> {
  return { title: (await params).slug };
}

/** Open an MCP server's stored source tree and task TOML configuration. */
export default async function McpServerPage({
  params,
  searchParams,
}: {
  params: Promise<{ slug: string }>;
  searchParams: Promise<{ path?: string }>;
}) {
  const { slug } = await params;
  const query = await searchParams;
  return <McpSource key={slug} slug={slug} initialPath={query.path} />;
}
