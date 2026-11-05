import { describe, expect, it, vi } from "vitest";
import blocks from "@/components/docs/docs-editor-blocknote.fixture.json";
import { docsBlockSchema, fetchDocsPages, saveDocsPage, type DocsDraft } from "./docs-client";

describe("documentation API contract", () => {
  it("preserves the actual BlockNote 0.56 editor output, including table geometry", () => {
    expect(blocks.map((block) => docsBlockSchema.parse(block))).toEqual(blocks);
  });

  it("accepts metadata-only page lists without requiring document bodies", async () => {
    const page = { id: "page", slug: "guide", title: "Guide", parent_id: null, position: 0, revision_id: "revision", published_revision_id: null, targets: [], updated_at: "2026-11-05T12:00:00Z" };
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({ items: [page], total: 1, limit: 100, offset: 0 })));
    expect((await fetchDocsPages("draft")).items).toEqual([page]);
  });

  it("preserves a 409 status and sends source references with the expected revision", async () => {
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({ detail: "Revision changed" }), { status: 409 }));
    const draft: DocsDraft = { slug: "guide", title: "Guide", parent_id: null, position: 0, blocks: [], targets: [], source_refs: ["okf/product.md"] };
    await expect(saveDocsPage("page", "revision", draft)).rejects.toMatchObject({ status: 409, message: "Revision changed" });
    expect(JSON.parse(fetch.mock.calls[0]![1]!.body as string)).toMatchObject({ expected_revision_id: "revision", source_refs: ["okf/product.md"] });
  });
});
