import type { Metadata } from "next";

import { McpLibrary } from "./library";

export const metadata: Metadata = { title: "MCP servers" };

/** The searchable MCP server catalogue. */
export default function McpCatalogPage() {
  return <McpLibrary />;
}
