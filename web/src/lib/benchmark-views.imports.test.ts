import { afterEach, expect, it, vi } from "vitest";

afterEach(() => {
  vi.doUnmock("@/data/dataset-client");
  vi.resetModules();
});

/** The custom benchmark pages read this module through url-view, so it must not load the dataset API client. */
it("loads without the dataset client", async () => {
  vi.doMock("@/data/dataset-client", () => {
    throw new Error("dataset client loaded");
  });
  const views = await import("./benchmark-views");
  expect(views.viewFrom("runs", views.CATALOG_BENCHMARK_VIEWS)).toBe("runs");
});
