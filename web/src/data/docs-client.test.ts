import { describe, expect, it, vi } from "vitest";
import blocks from "@/components/docs/docs-editor-blocknote.fixture.json";
import { docsBlockSchema, fetchDocsPage, fetchDocsPages } from "./docs-client";

describe("documentation API contract", /** Check serialized blocks and metadata envelopes. */ () => {
  it("preserves the actual BlockNote 0.56 editor output, including table geometry", /** Check the editor fixture round-trips through the schema. */ () => {
    expect(blocks.map(/** Validate each serialized editor block. */ (block) => docsBlockSchema.parse(block))).toEqual(blocks);
  });

  it("accepts metadata-only page lists without requiring document bodies", /** Check list responses need no block bodies. */ async () => {
    const page = { id: "page", slug: "guide", title: "Guide", parent_id: null, position: 0, revision_id: "revision", published_revision_id: null, targets: [], updated_at: "2026-11-05T12:00:00Z" };
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({ items: [page], total: 1, limit: 100, offset: 0 })));
    expect((await fetchDocsPages("draft")).items).toEqual([page]);
  });

  it("loads API-valid empty table cells and forwards the page request", /** Check an omitted cell body defaults to empty content. */ async () => {
    const page = { id: "page", slug: "guide", title: "Guide", parent_id: null, position: 0, revision_id: "rev", published_revision_id: "rev", targets: [], updated_at: "2026-11-05T12:00:00Z", blocks: [{ id: "table", type: "table", content: { type: "tableContent", rows: [{ cells: [{ type: "tableCell", props: {} }] }] } }] };
    const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify(page)));
    const controller = new AbortController();
    const result = await fetchDocsPage("guide/part", "draft", controller.signal);
    expect(fetcher.mock.calls.at(-1)?.[0]).toContain("/docs/pages/guide%2Fpart?view=draft");
    expect(fetcher.mock.calls.at(-1)?.[1]).toMatchObject({ signal: controller.signal });
    expect(result.blocks[0].content).toEqual({ type: "tableContent", rows: [{ cells: [{ type: "tableCell", props: {}, content: [] }] }] });
  });
  it("rejects a page missing its required block body", /** Check a malformed response cannot enter the reader cache. */ async () => {
    const page = { id: "page", slug: "guide", title: "Guide", parent_id: null, position: 0, revision_id: "rev", published_revision_id: "rev", targets: [], updated_at: "2026-11-05T12:00:00Z" };
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify(page)));
    await expect(fetchDocsPage("guide")).rejects.toThrow();
  });
});


it("preserves a body-read cancellation instead of reporting a schema error", /** Propagate an abort while parsing a documentation response. */ async () => {
  const error = new DOMException("cancelled", "AbortError");
  const response = new Response();
  vi.spyOn(response, "json").mockRejectedValue(error);
  vi.spyOn(globalThis, "fetch").mockResolvedValue(response);
  await expect(fetchDocsPage("guide")).rejects.toBe(error);
});

it("shows FastAPI validation messages from documentation requests", /** Preserve validation details through the shared API error policy. */ async () => {
  vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({ detail: [{ msg: "Invalid guide", loc: ["body"] }] }), { status: 422 }));
  await expect(fetchDocsPage("guide")).rejects.toThrow("Invalid guide");
});
