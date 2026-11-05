// @vitest-environment node
import { expect, it, vi } from "vitest";
vi.mock("next/navigation", () => ({ redirect: vi.fn((url: string) => { throw new Error(`redirect:${url}`); }) }));
import DocsPage from "./page";
import GuidePage from "./[slug]/page";

it("opens documentation beside the actual app instead of replacing it", async () => {
  await expect(DocsPage()).rejects.toThrow("redirect:/benchmarks?docs=getting-started");
});

it("keeps a shared guide selection while restoring the app background", async () => {
  await expect(GuidePage({ params: Promise.resolve({ slug: "credentials" }) })).rejects.toThrow("redirect:/benchmarks?docs=credentials");
});
