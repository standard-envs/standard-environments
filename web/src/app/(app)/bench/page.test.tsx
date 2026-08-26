import { describe, expect, it, vi } from "vitest";

const redirect = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ redirect }));

import BenchPage from "./page";

describe("/bench", () => {
  /**
   * The page is gone, the URL is not. It was in the nav and in anything
   * anyone bookmarked, so it lands on the list that absorbed it rather than
   * on a 404.
   */
  it("redirects to the benchmark list", () => {
    BenchPage();
    expect(redirect).toHaveBeenCalledWith("/benchmarks");
  });
});
