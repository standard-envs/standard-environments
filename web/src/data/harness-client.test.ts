import { afterEach, expect, expectTypeOf, it, vi } from "vitest";
import defaultViews from "./harness-default-views.json";
import {
  defaultHarnessView,
  harnessDefaultSchema,
  harnessRequest,
  harnessTreeSchema,
  harnessVersionSchema,
  harnessVersionsSchema,
  harnessArchiveUrl,
  harnessFileUrl,
  type HarnessTree,
} from "./harness-client";

const tree: HarnessTree = {
  kind: "github" as const,
  repository: "https://github.com/openai/codex",
  revision: "a".repeat(40),
  paths: [],
  sizes: {},
  entrypoints: [],
  view: "original",
};
it("downloads the original repository directly at the displayed commit", /** Check original downloads target the displayed upstream commit. */ () => {
  expect(harnessArchiveUrl("codex", "original", tree)).toBe(
    `https://github.com/openai/codex/archive/${tree.revision}.tar.gz`,
  );
});
it("downloads installed Harbor source through the authenticated API", /** Check installed downloads use the authenticated archive endpoint. */ () => {
  expect(
    harnessArchiveUrl("terminus-2", "original", {
      ...tree,
      kind: "harbor" as const,
      repository: "Installed Harbor source",
      revision: "sha256:abc",
    }),
  ).toBe(
    "/api/ge/harnesses/terminus-2/archive?view=original&revision=sha256%3Aabc",
  );
});

afterEach(/** Restore global fetch after each client test. */ () => vi.unstubAllGlobals());

it.each([
  ["/codex/tree", { ...tree, paths: null }],
  ["/codex/tree", { ...tree, kind: "unknown" }],
  ["/versions", [{ version_id: "broken" }]],
  ["/versions/one", { version_id: "broken" }],
])("refuses malformed successful responses at %s", /** Verify malformed successful payloads fail before reaching components. */ async (path, payload) => {
  vi.stubGlobal("fetch", vi.fn(/** Return the malformed payload selected by this case. */ async () => Response.json(payload)));
  const schema = path.endsWith("tree")
    ? harnessTreeSchema
    : path === "/versions" ? harnessVersionsSchema : harnessVersionSchema;
  await expect(harnessRequest<unknown>(path, schema)).rejects.toThrow(
    "Harness response was invalid. Reload and try again.",
  );
});

it("reports invalid JSON as an actionable response error", /** Check invalid JSON produces an actionable response error. */ async () => {
  vi.stubGlobal("fetch", vi.fn(/** Return a non-JSON body with successful HTTP status. */ async () => new Response("not JSON")));
  await expect(harnessRequest("/codex/tree", harnessTreeSchema)).rejects.toThrow(
    "Harness response was invalid. Reload and try again.",
  );
});

const version = {
  version_id: "1b13b47f-d38e-4d3f-a88d-c935976449dc",
  name: "my-harness",
  digest: "sha256:abc",
  parent: null,
  entrypoint: null,
  upstream_url: null,
  upstream_revision: null,
  created_at: "2026-10-14T12:00:00Z",
};

it("accepts API tree, version and list shapes with additional fields", /** Verify schemas tolerate extra fields while preserving known data. */ async () => {
  const fetcher = vi
    .fn()
    .mockResolvedValueOnce(Response.json({ ...tree, future_field: true }))
    .mockResolvedValueOnce(Response.json({ ...version, future_field: true }))
    .mockResolvedValueOnce(Response.json([{ ...version, future_field: true }]));
  vi.stubGlobal("fetch", fetcher);
  await expect(harnessRequest("/codex/tree", harnessTreeSchema)).resolves.toEqual(
    tree,
  );
  await expect(
    harnessRequest("/versions/one", harnessVersionSchema),
  ).resolves.toEqual(version);
  await expect(
    harnessRequest("/versions", harnessVersionsSchema),
  ).resolves.toEqual([version]);
});

it.each(["/imports", "/versions"])(
  "validates saved-version mutation responses from %s",
  /** Check save responses receive version validation. */ async (path) => {
    vi.stubGlobal("fetch", vi.fn(/** Return a saved version with an invalid timestamp. */ async () =>
      Response.json({ ...version, created_at: "invalid" }),
    ));
    await expect(
      harnessRequest(path, harnessVersionSchema, { method: "POST" }),
    ).rejects.toThrow("Harness response was invalid");
  },
);

it("retains actionable API refusals instead of reporting schema errors", /** Verify server refusals retain their actionable detail. */ async () => {
  vi.stubGlobal("fetch", vi.fn(/** Return the upstream permission refusal. */ async () =>
    Response.json({ detail: "Source access revoked" }, { status: 403 }),
  ));
  await expect(harnessRequest("/codex/tree", harnessTreeSchema)).rejects.toThrow(
    "Source access revoked",
  );
});

it("rejects unknown source views instead of accepting arbitrary strings", /** Check unknown response views fail runtime validation. */ async () => {
  vi.stubGlobal("fetch", vi.fn(/** Return unsupported view metadata. */ async () => Response.json({ ...tree, view: "unknown" })));
  await expect(harnessRequest("/codex/tree", harnessTreeSchema)).rejects.toThrow(
    "Harness response was invalid. Reload and try again.",
  );
});

it("accepts the private view returned by saved-version trees", /** Verify private trees retain their legitimate response view. */ async () => {
  const privateTree = {
    ...tree, kind: "private", repository: "Private upload",
    revision: `sha256:${"b".repeat(64)}`, view: "private",
  };
  vi.stubGlobal("fetch", vi.fn(/** Return valid private-source metadata. */ async () => Response.json(privateTree)));
  await expect(harnessRequest("/versions/one/tree", harnessTreeSchema))
    .resolves.toEqual(privateTree);
});

it("restricts public source URL views to original and adapter", /** Check public helper types exclude private and arbitrary views. */ () => {
  expectTypeOf<Parameters<typeof harnessFileUrl>[1]>()
    .toEqualTypeOf<"original" | "adapter">();
  expectTypeOf<Parameters<typeof harnessArchiveUrl>[1]>()
    .toEqualTypeOf<"original" | "adapter">();
});

it.each(defaultViews)("opens on $view for original $originalUnavailable and adapter $adapterUnavailable",
  /** The page picks each case's view as the API's `default_view` does, from the same table. */ (row) => {
    expect(defaultHarnessView({ originalUnavailable: row.originalUnavailable, adapterUnavailable: row.adapterUnavailable })).toBe(row.view);
  });

it("opens on the original before the catalog names the harness", /** No entry yet is no reason to leave the original. */ () => {
  expect(defaultHarnessView(undefined)).toBe("original");
});

it("reads the default answer as a tree or a view's reason, and nothing else", /** `view=default` answers one of two shapes. */ () => {
  expect(harnessDefaultSchema.parse(tree)).toEqual(tree);
  expect(harnessDefaultSchema.parse({ view: "original", unavailable: "Browse upstream" })).toEqual({ view: "original", unavailable: "Browse upstream" });
  expect(harnessDefaultSchema.safeParse({ view: "private", unavailable: "Browse upstream" }).success).toBe(false);
});
