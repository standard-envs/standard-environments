import { describe, expect, it, vi } from "vitest";
import blocks from "@/components/docs/docs-editor-blocknote.fixture.json";
import { docsBlockSchema, fetchDocsPages, seedDocsPages } from "./docs-client";

describe("documentation API contract", /** Check serialized blocks and metadata envelopes. */ () => {
  it("preserves the actual BlockNote 0.56 editor output, including table geometry", /** Check the editor fixture round-trips through the schema. */ () => {
    expect(blocks.map(/** Validate each serialized editor block. */ (block) => docsBlockSchema.parse(block))).toEqual(blocks);
  });

  it("accepts metadata-only page lists without requiring document bodies", /** Check list responses need no block bodies. */ async () => {
    const page = { id: "page", slug: "guide", title: "Guide", parent_id: null, position: 0, revision_id: "revision", published_revision_id: null, targets: [], updated_at: "2026-11-05T12:00:00Z" };
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({ items: [page], total: 1, limit: 100, offset: 0 })));
    expect((await fetchDocsPages("draft")).items).toEqual([page]);
  });

  it("retains existing guide IDs returned by an all-skipped import", /** Retains existing guide IDs returned by an all-skipped import. */ async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({ created: [], skipped: 7, existing: ["guide-id"] })));
    expect(await seedDocsPages()).toEqual({ created: [], skipped: 7, existing: ["guide-id"] });
  });

});
