import { describe, expect, it } from "vitest";

import { EMPTY_SEARCH_FILTER_STATE } from "@/components/search/types";

import {
  buildTaskSearchHref,
  hasAdvancedSearchV2Filters,
  hasAnySearchV2Filter,
  parseSearchV2Url,
  shouldUseRankedBenchmarkSearch,
  taxonomyFacetLabels,
  writeSearchV2Url,
} from "./search-v2-url";

describe("parseSearchV2Url and writeSearchV2Url", () => {
  it("parses all axes, merges legacy category, strips search_tasks, and preserves U+FEFF", () => {
    const params = new URLSearchParams(
      "q=%00%EF%BB%BFfinance%C2%85&app_slug=slack&app_slug=slack&mcp=github&domain=finance_accounting"
      + "&capability=tool_api_use&category=analysis_reasoning&category=tool_api_use"
      + "&difficulty=easy&empirical_difficulty=hard&min_runtime_sec=0&max_runtime_sec=45.5"
      + "&dataset_id=ds-1&search_tasks=true&campaign=start&docs=benchmarks&docsBlock=benchmarks-p-2",
    );

    const parsed = parseSearchV2Url(params);
    expect(parsed).toEqual({
      q: "\ufefffinance",
      datasetId: "ds-1",
      filters: {
        appSlug: ["slack"],
        mcp: ["github"],
        domain: ["finance_accounting"],
        capability: ["tool_api_use", "analysis_reasoning"],
        difficulty: ["easy"],
        empiricalDifficulty: ["hard"],
        minRuntimeSec: 0,
        maxRuntimeSec: 45.5,
      },
    });

    const rewritten = writeSearchV2Url(
      new URL(`http://localhost/benchmarks?${params.toString()}`),
      { q: "\ufeffBird\u001f" },
    );
    expect(rewritten.searchParams.get("q")).toBe("\ufeffBird");
    expect(rewritten.searchParams.getAll("capability")).toEqual([
      "tool_api_use",
      "analysis_reasoning",
    ]);
    expect(rewritten.searchParams.has("category")).toBe(false);
    expect(rewritten.searchParams.has("search_tasks")).toBe(false);
    expect(rewritten.searchParams.get("campaign")).toBe("start");
    expect(rewritten.searchParams.get("docs")).toBe("benchmarks");
    expect(rewritten.searchParams.get("docsBlock")).toBe("benchmarks-p-2");
  });

  it("drops invalid, negative, and inverted runtime bounds in malformed URLs", () => {
    expect(parseSearchV2Url(new URLSearchParams("min_runtime_sec=-5&max_runtime_sec=NaN")).filters).toEqual(
      EMPTY_SEARCH_FILTER_STATE,
    );
    expect(parseSearchV2Url(new URLSearchParams("min_runtime_sec=60&max_runtime_sec=10")).filters).toEqual(
      EMPTY_SEARCH_FILTER_STATE,
    );
    expect(parseSearchV2Url(new URLSearchParams("min_runtime_sec=10&max_runtime_sec=10")).filters).toMatchObject({
      minRuntimeSec: 10,
      maxRuntimeSec: 10,
    });
  });

  it("clears all search params while keeping unrelated navigation params", () => {
    const cleared = writeSearchV2Url(
      new URL("http://localhost/benchmarks?q=slack&app_slug=slack&domain=finance_accounting&campaign=start&docs=benchmarks"),
      {},
      true,
    );
    expect(cleared.searchParams.toString()).toBe("campaign=start&docs=benchmarks");
  });
});

describe("Search v2 mode predicates", () => {
  it("keeps unfiltered and single-select taxonomy on Zero and routes keywords, multi-select, or advanced filters to Search v2", () => {
    expect(shouldUseRankedBenchmarkSearch({ q: "", filters: EMPTY_SEARCH_FILTER_STATE, datasetId: null })).toBe(false);
    expect(shouldUseRankedBenchmarkSearch({ q: "…!_", filters: EMPTY_SEARCH_FILTER_STATE, datasetId: null })).toBe(false);
    expect(shouldUseRankedBenchmarkSearch({
      q: "",
      filters: { ...EMPTY_SEARCH_FILTER_STATE, domain: ["finance_accounting"], capability: ["tool_api_use"] },
      datasetId: null,
    })).toBe(false);
    expect(shouldUseRankedBenchmarkSearch({ q: "finance", filters: EMPTY_SEARCH_FILTER_STATE, datasetId: null })).toBe(true);
    expect(shouldUseRankedBenchmarkSearch({
      q: "",
      filters: { ...EMPTY_SEARCH_FILTER_STATE, domain: ["finance_accounting", "health_medicine"] },
      datasetId: null,
    })).toBe(true);
    expect(shouldUseRankedBenchmarkSearch({
      q: "",
      filters: { ...EMPTY_SEARCH_FILTER_STATE, capability: ["tool_api_use", "analysis_reasoning"] },
      datasetId: null,
    })).toBe(true);
    expect(shouldUseRankedBenchmarkSearch({
      q: "",
      filters: { ...EMPTY_SEARCH_FILTER_STATE, appSlug: ["slack"] },
      datasetId: null,
    })).toBe(true);
    expect(shouldUseRankedBenchmarkSearch({
      q: "",
      filters: { ...EMPTY_SEARCH_FILTER_STATE, empiricalDifficulty: ["hard"] },
      datasetId: null,
    })).toBe(true);
    expect(shouldUseRankedBenchmarkSearch({
      q: "",
      filters: { ...EMPTY_SEARCH_FILTER_STATE, minRuntimeSec: 5 },
      datasetId: null,
    })).toBe(true);
  });

  it("distinguishes advanced Search v2 filters from taxonomy-only filters", () => {
    expect(hasAdvancedSearchV2Filters(EMPTY_SEARCH_FILTER_STATE)).toBe(false);
    expect(hasAdvancedSearchV2Filters({ ...EMPTY_SEARCH_FILTER_STATE, domain: ["finance_accounting"] })).toBe(false);
    expect(hasAnySearchV2Filter({ ...EMPTY_SEARCH_FILTER_STATE, domain: ["finance_accounting"] })).toBe(true);
    expect(hasAdvancedSearchV2Filters({ ...EMPTY_SEARCH_FILTER_STATE, mcp: ["slack"] })).toBe(true);
    expect(hasAdvancedSearchV2Filters({ ...EMPTY_SEARCH_FILTER_STATE, maxRuntimeSec: 30 })).toBe(true);
  });
});

describe("taxonomyFacetLabels", () => {
  it("maps bundled taxonomy keys and difficulty bands to display labels", () => {
    const labels = taxonomyFacetLabels();
    expect(labels.domains?.finance_accounting).toBe("Finance & Accounting");
    expect(labels.capabilities?.tool_api_use).toBe("Tool & API Use");
    expect(labels.difficulty).toEqual({ easy: "Easy", medium: "Medium", hard: "Hard" });
    expect(labels.empirical_difficulty).toEqual({ easy: "Easy", medium: "Medium", hard: "Hard" });
  });
});

it("replaces a stale dataset scope without losing repeated filters or the selected guide", /** Exercise scoped and global hrefs. */ () => {
  const search = "?docs=benchmarks&docsBlock=benchmarks-p-2&dataset_id=old&app_slug=inbox&app_slug=calendar";
  const state = parseSearchV2Url(new URLSearchParams(search));
  const path = "/benchmarks/tasks?docs=benchmarks&docsBlock=benchmarks-p-2&app_slug=inbox&app_slug=calendar";
  expect(buildTaskSearchHref(state, "new", search)).toBe(path + "&dataset_id=new");
  expect(buildTaskSearchHref(state, undefined, search)).toBe(path);
});
