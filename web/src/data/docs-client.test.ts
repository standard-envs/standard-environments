import { describe, expect, it, vi } from "vitest";
import blocks from "@/components/docs/docs-editor-blocknote.fixture.json";
import { createDocsPage, docsBlockSchema, fetchDocsHistory, fetchDocsPage, fetchDocsPages, publishDocsPage, restoreDocsRevision, saveDocsPage, seedDocsPages, uploadDocsImage, uploadDocsMedia } from "./docs-client";

describe("documentation API contract", /** Check serialized blocks and metadata envelopes. */ () => {
  it("preserves the actual BlockNote 0.56 editor output, including table geometry", /** Check the editor fixture round-trips through the schema. */ () => {
    expect(blocks.map(/** Validate each serialized editor block. */ (block) => docsBlockSchema.parse(block))).toEqual(blocks);
  });

  it("accepts metadata-only page lists without requiring document bodies", /** Check list responses need no block bodies. */ async () => {
    const page = { id: "page", slug: "guide", title: "Guide", parent_id: null, position: 0, revision_id: "revision", published_revision_id: null, targets: [], updated_at: "2026-11-05T12:00:00Z" };
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({ items: [page], total: 1, limit: 100, offset: 0 })));
    expect((await fetchDocsPages("draft")).items).toEqual([page]);
  });

  it("retains existing guide IDs returned by an all-skipped import", /** Keep the editor handoff for existing guides. */ async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({ created: [], skipped: 7, existing: ["guide-id"] })));
    expect(await seedDocsPages()).toEqual({ created: [], skipped: 7, existing: ["guide-id"] });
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


it("sends the editor mutations and history through the documented routes", /** Verify request boundaries used by the visual editor. */ async () => {
  const page = { id: "page", slug: "guide", title: "Guide", parent_id: null, position: 0, revision_id: "revision", published_revision_id: null, targets: [], blocks: [], updated_at: "2026-11-05T12:00:00Z" };
  const draft = { slug: "guide", title: "Guide", parent_id: null, position: 0, targets: [], blocks: [] };
  const history = { items: [{ ...page, id: "old", page_id: "page", created_by: "operator", created_at: "2026-11-04T12:00:00Z" }], total: 1, limit: 100, offset: 0 };
  const fetcher = vi.spyOn(globalThis, "fetch").mockReset();
  for (const payload of [page, page, page, history, page, { sha256: "a".repeat(64), url: "/image", content_type: "image/png", size_bytes: 3 }]) {
    fetcher.mockResolvedValueOnce(new Response(JSON.stringify(payload)));
  }
  expect(await createDocsPage({ slug: "guide", title: "Guide" })).toMatchObject(page);
  expect(await saveDocsPage("page", "revision", draft)).toMatchObject(page);
  expect(await publishDocsPage("page", "revision")).toMatchObject(page);
  expect((await fetchDocsHistory("page")).items[0]).toMatchObject({ id: "old", page_id: "page" });
  expect(await restoreDocsRevision("page", "revision", "old")).toMatchObject(page);
  const file = new File(["png"], "image.png", { type: "image/png" });
  expect(await uploadDocsImage(file)).toContain(`/docs/images/${"a".repeat(64)}`);
  expect(fetcher.mock.calls.map(/** Read the requested route for each operation. */ (call) => String(call[0]).replace(/^.*\/docs/, "/docs"))).toEqual([
    "/docs/pages", "/docs/pages/page", "/docs/pages/page/publish", "/docs/pages/page/history?limit=100&offset=0", "/docs/pages/page/restore", "/docs/images",
  ]);
  expect(fetcher.mock.calls[0][1]).toMatchObject({ method: "POST", body: JSON.stringify({ slug: "guide", title: "Guide" }) });
  expect(fetcher.mock.calls[1][1]).toMatchObject({ method: "PUT", body: JSON.stringify({ ...draft, expected_revision_id: "revision" }) });
  expect(fetcher.mock.calls[2][1]).toMatchObject({ method: "POST", body: JSON.stringify({ expected_revision_id: "revision" }) });
  expect(fetcher.mock.calls[4][1]).toMatchObject({ method: "POST", body: JSON.stringify({ expected_revision_id: "revision", revision_id: "old" }) });
  expect(fetcher.mock.calls[5][1]?.method).toBe("POST");
  expect((fetcher.mock.calls[5][1]?.body as FormData).get("file")).toBe(file);
});

it("streams a video as the raw body to the video route and keeps images on the image route", /** Route editor uploads by file kind. */ async () => {
  const sha = "b".repeat(64);
  const fetcher = vi.spyOn(globalThis, "fetch").mockImplementation(/** Answer each upload with its stored digest. */ async () => new Response(JSON.stringify({ sha256: sha, url: "", content_type: "video/mp4", size_bytes: 5 })));
  const video = new File(["video"], "how-it-starts.mp4", { type: "video/mp4" });
  expect(await uploadDocsMedia(video)).toContain(`/docs/videos/${sha}`);
  expect(String(fetcher.mock.calls[0][0])).toMatch(/\/docs\/videos\?size=5$/);
  expect(fetcher.mock.calls[0][1]?.body).toBe(video);
  expect(new Headers(fetcher.mock.calls[0][1]?.headers).get("content-type")).toBe("video/mp4");
  expect(await uploadDocsMedia(new File(["image"], "guide.png", { type: "image/png" }))).toContain(`/docs/images/${sha}`);
  expect(String(fetcher.mock.calls[1][0])).toMatch(/\/docs\/images$/);
});

it("sends an MP4 or WebM the browser could not type to the video route", /** Route an untyped video by its extension. */ async () => {
  const sha = "c".repeat(64);
  const fetcher = vi.spyOn(globalThis, "fetch").mockImplementation(/** Answer each upload with its stored digest. */ async () => new Response(JSON.stringify({ sha256: sha, url: "", content_type: "video/mp4", size_bytes: 5 })));
  expect(await uploadDocsMedia(new File(["video"], "clip.MP4", { type: "" }))).toContain(`/docs/videos/${sha}`);
  expect(await uploadDocsMedia(new File(["video"], "clip.webm", { type: "" }))).toContain(`/docs/videos/${sha}`);
  expect(await uploadDocsMedia(new File(["image"], "photo.mp4.png", { type: "" }))).toContain(`/docs/images/${sha}`);
  expect(String(fetcher.mock.calls[0][0])).toMatch(/\/docs\/videos\?size=5$/);
});

it("shows FastAPI validation messages from documentation requests", /** Preserve validation details through the shared API error policy. */ async () => {
  vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({ detail: [{ msg: "Invalid guide", loc: ["body"] }] }), { status: 422 }));
  await expect(fetchDocsPage("guide")).rejects.toThrow("Invalid guide");
});
