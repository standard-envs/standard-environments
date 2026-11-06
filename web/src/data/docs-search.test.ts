import { afterEach, expect, it, vi } from "vitest";
import { searchDocs } from "./docs-client";

afterEach(/** Restore the network stub. */ () => vi.restoreAllMocks());

it("encodes the submitted search and validates its response", /** Check the search endpoint and abort signal. */ async () => {
  const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({ items: [], total: 0 })));
  const signal = new AbortController().signal;
  await expect(searchDocs("run & score", signal)).resolves.toEqual({ items: [], total: 0 });
  expect(fetcher).toHaveBeenCalledWith(expect.stringContaining("/docs/search?q=run%20%26%20score&limit=100"), { signal });
});
