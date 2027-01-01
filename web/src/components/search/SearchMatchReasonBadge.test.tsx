import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { SearchMatchReasonBadge } from "./SearchMatchReasonBadge";
import type { SearchMatchReasonKind } from "./types";

describe("SearchMatchReasonBadge", () => {
  it.each<[SearchMatchReasonKind, string]>([
    ["name", "Name match"],
    ["benchmark", "Benchmark match"],
    ["exact", "Exact match"],
    ["prefix", "Title prefix"],
    ["coverage", "Title match"],
    ["direct", "Direct match"],
    ["member", "Task match"],
    ["task", "Task match"],
    ["filter", "Filtered match"],
  ])("renders %s as %s", (kind, expected) => {
    render(<SearchMatchReasonBadge reason={{ kind }} />);
    expect(screen.getByText(expected)).toBeInTheDocument();
  });

  it("renders exact singular, plural, and zero member match counts", () => {
    const { rerender } = render(
      <SearchMatchReasonBadge reason={{ kind: "member" }} matchingTaskCount={1} />,
    );
    expect(screen.getByText("1 matching task")).toBeInTheDocument();

    rerender(
      <SearchMatchReasonBadge reason={{ kind: "member" }} matchingTaskCount={14} />,
    );
    expect(screen.getByText("14 matching tasks")).toBeInTheDocument();

    rerender(
      <SearchMatchReasonBadge reason={{ kind: "member" }} matchingTaskCount={0} />,
    );
    expect(screen.getByText("0 matching tasks")).toBeInTheDocument();
  });

  it("displays deduplicated readable labels for contributing search fields", () => {
    render(
      <SearchMatchReasonBadge
        reason={{
          kind: "task",
          fields: ["mcps_text", "generated_summary", "mcps_text", "custom_field"],
        }}
      />,
    );
    expect(screen.getByText("Task match")).toBeInTheDocument();
    expect(screen.getByText("Named MCP, AI summary, custom field")).toBeInTheDocument();
  });
});
