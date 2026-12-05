import { McpSource } from "../source";

/** Open an MCP server's stored source tree and task TOML configuration. */
export default async function McpServerPage({
  params,
  searchParams,
}: {
  params: Promise<{ slug: string }>;
  searchParams: Promise<{ path?: string }>;
}) {
  const query = await searchParams;
  return <McpSource slug={(await params).slug} initialPath={query.path} />;
}
