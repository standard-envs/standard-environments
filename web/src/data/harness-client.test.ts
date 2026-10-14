import { afterEach, expect, expectTypeOf, it, vi } from "vitest";
import {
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
it("downloads the original repository directly at the displayed commit", () => {
  expect(harnessArchiveUrl("codex", "original", tree)).toBe(
    `https://github.com/openai/codex/archive/${tree.revision}.tar.gz`,
  );
});
it("downloads installed Harbor source through the authenticated API", () => {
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

afterEach(() => vi.unstubAllGlobals());

it.each([
  ["/codex/tree", { ...tree, paths: null }],
  ["/codex/tree", { ...tree, kind: "unknown" }],
  ["/versions", [{ version_id: "broken" }]],
  ["/versions/one", { version_id: "broken" }],
])("refuses malformed successful responses at %s", async (path, payload) => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json(payload)));
  const schema = path.endsWith("tree")
    ? harnessTreeSchema
    : path === "/versions" ? harnessVersionsSchema : harnessVersionSchema;
  await expect(harnessRequest<unknown>(path, schema)).rejects.toThrow(
    "Harness response was invalid. Reload and try again.",
  );
});

it("reports invalid JSON as an actionable response error", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response("not JSON")));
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

it("accepts API tree, version and list shapes with additional fields", async () => {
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
  async (path) => {
    vi.stubGlobal("fetch", vi.fn(async () =>
      Response.json({ ...version, created_at: "invalid" }),
    ));
    await expect(
      harnessRequest(path, harnessVersionSchema, { method: "POST" }),
    ).rejects.toThrow("Harness response was invalid");
  },
);

it("retains actionable API refusals instead of reporting schema errors", async () => {
  vi.stubGlobal("fetch", vi.fn(async () =>
    Response.json({ detail: "Source access revoked" }, { status: 403 }),
  ));
  await expect(harnessRequest("/codex/tree", harnessTreeSchema)).rejects.toThrow(
    "Source access revoked",
  );
});

it("rejects unknown source views instead of accepting arbitrary strings", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ ...tree, view: "unknown" })));
  await expect(harnessRequest("/codex/tree", harnessTreeSchema)).rejects.toThrow(
    "Harness response was invalid. Reload and try again.",
  );
});

it("accepts the private view returned by saved-version trees", async () => {
  const privateTree = {
    ...tree, kind: "private", repository: "Private upload",
    revision: `sha256:${"b".repeat(64)}`, view: "private",
  };
  vi.stubGlobal("fetch", vi.fn(async () => Response.json(privateTree)));
  await expect(harnessRequest("/versions/one/tree", harnessTreeSchema))
    .resolves.toEqual(privateTree);
});

it("restricts public source URL views to original and adapter", () => {
  expectTypeOf<Parameters<typeof harnessFileUrl>[1]>()
    .toEqualTypeOf<"original" | "adapter">();
  expectTypeOf<Parameters<typeof harnessArchiveUrl>[1]>()
    .toEqualTypeOf<"original" | "adapter">();
});
