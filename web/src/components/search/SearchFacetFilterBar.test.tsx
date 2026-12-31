import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";

import { SearchFacetFilterBar } from "./SearchFacetFilterBar";
import {
  EMPTY_SEARCH_FILTER_STATE,
  type SearchFacetCounts,
  type SearchFacetLabels,
  type SearchFilterState,
} from "./types";

const sampleFacets: SearchFacetCounts = {
  apps: { slack: 230, github: 45 },
  mcps: { "slack-mcp": 19, filesystem: 84 },
  domains: { finance_accounting: 120, health_medicine: 32 },
  capabilities: { research_information_retrieval: 80 },
  difficulty: { easy: 15, hard: 28 },
  empirical_difficulty: { medium: 40, hard: 12 },
};

const sampleLabels: SearchFacetLabels = {
  domains: {
    finance_accounting: "Finance & Accounting",
    health_medicine: "Health & Medicine",
  },
  capabilities: {
    research_information_retrieval: "Research & Information Retrieval",
  },
};

/** Controlled host wrapper capturing emitted filter updates. */
function ControlledBar({
  initial = EMPTY_SEARCH_FILTER_STATE,
  facets = sampleFacets,
  labels = sampleLabels,
  onEmit,
}: {
  initial?: SearchFilterState;
  facets?: SearchFacetCounts;
  labels?: SearchFacetLabels;
  onEmit?: (next: SearchFilterState) => void;
}) {
  const [value, setValue] = useState<SearchFilterState>(initial);
  return (
    <SearchFacetFilterBar
      value={value}
      facets={facets}
      labels={labels}
      onChange={(next) => {
        setValue(next);
        onEmit?.(next);
      }}
    />
  );
}

describe("SearchFacetFilterBar", () => {
  it("renders exact facet counts and selects multiple values within and across axes", async () => {
    const user = userEvent.setup();
    const onEmit = vi.fn();
    render(<ControlledBar onEmit={onEmit} />);

    const appPicker = screen.getByRole("combobox", { name: "App" });
    await user.click(appPicker);
    expect(screen.getByRole("option", { name: "slack (230)" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "github (45)" })).toBeInTheDocument();

    await user.click(screen.getByRole("option", { name: "slack (230)" }));
    await user.click(screen.getByRole("option", { name: "github (45)" }));

    const mcpPicker = screen.getByRole("combobox", { name: "Named MCP" });
    await user.click(mcpPicker);
    expect(screen.getByRole("option", { name: "slack-mcp (19)" })).toBeInTheDocument();
    await user.keyboard("{ArrowDown}{Enter}");

    expect(onEmit).toHaveBeenLastCalledWith(
      expect.objectContaining({
        appSlug: ["slack", "github"],
        mcp: ["slack-mcp"],
      }),
    );

    expect(screen.getByRole("button", { name: "Remove App slack filter" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Remove Named MCP slack-mcp filter" })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Remove App github filter" }));
    expect(onEmit).toHaveBeenLastCalledWith(
      expect.objectContaining({
        appSlug: ["slack"],
        mcp: ["slack-mcp"],
      }),
    );
  });

  it("keeps declared and empirical difficulty axes separate and uses display labels", async () => {
    const user = userEvent.setup();
    const onEmit = vi.fn();
    render(<ControlledBar onEmit={onEmit} />);

    const declared = screen.getByRole("combobox", { name: "Declared difficulty" });
    await user.click(declared);
    await user.click(screen.getByRole("option", { name: "easy (15)" }));

    const empirical = screen.getByRole("combobox", { name: "Empirical difficulty" });
    await user.click(empirical);
    await user.click(screen.getByRole("option", { name: "hard (12)" }));

    const domain = screen.getByRole("combobox", { name: "Domain" });
    await user.click(domain);
    await user.click(screen.getByRole("option", { name: "Finance & Accounting (120)" }));

    expect(onEmit).toHaveBeenLastCalledWith(
      expect.objectContaining({
        difficulty: ["easy"],
        empiricalDifficulty: ["hard"],
        domain: ["finance_accounting"],
      }),
    );
    expect(screen.getByRole("button", { name: "Remove Declared difficulty easy filter" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Remove Empirical difficulty hard filter" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Remove Domain Finance & Accounting filter" })).toBeInTheDocument();
  });

  it("validates negative and inverted runtime bounds without emitting invalid values", async () => {
    const onEmit = vi.fn();
    render(<ControlledBar onEmit={onEmit} />);

    const minInput = screen.getByLabelText("Min runtime (s)");
    const maxInput = screen.getByLabelText("Max runtime (s)");

    fireEvent.change(minInput, { target: { value: "-5" } });
    expect(screen.getByRole("alert")).toHaveTextContent("0 seconds or greater");
    expect(onEmit).not.toHaveBeenCalled();

    fireEvent.change(minInput, { target: { value: "60" } });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(onEmit).toHaveBeenLastCalledWith(
      expect.objectContaining({ minRuntimeSec: 60, maxRuntimeSec: null }),
    );

    fireEvent.change(maxInput, { target: { value: "30" } });
    expect(screen.getByRole("alert")).toHaveTextContent("cannot exceed max runtime");
    expect(onEmit).toHaveBeenLastCalledWith(
      expect.objectContaining({ minRuntimeSec: 60, maxRuntimeSec: null }),
    );

    fireEvent.change(maxInput, { target: { value: "120" } });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(onEmit).toHaveBeenLastCalledWith(
      expect.objectContaining({ minRuntimeSec: 60, maxRuntimeSec: 120 }),
    );
    expect(screen.getByRole("button", { name: "Remove runtime filter" })).toHaveTextContent("60s–120s");
  });

  it("clears active filters and invalid runtime drafts", async () => {
    const user = userEvent.setup();
    const onEmit = vi.fn();
    render(
      <ControlledBar
        initial={{
          ...EMPTY_SEARCH_FILTER_STATE,
          appSlug: ["slack"],
          mcp: ["slack-mcp"],
          minRuntimeSec: 10,
        }}
        onEmit={onEmit}
      />,
    );

    fireEvent.change(screen.getByLabelText("Max runtime (s)"), { target: { value: "-2" } });
    expect(screen.getByRole("alert")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(onEmit).toHaveBeenLastCalledWith(EMPTY_SEARCH_FILTER_STATE);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Min runtime (s)")).toHaveValue(null);
    expect(screen.getByLabelText("Max runtime (s)")).toHaveValue(null);
  });

  it("retains selected options in pills even when absent from current facet counts", async () => {
    const user = userEvent.setup();
    const onEmit = vi.fn();
    render(
      <ControlledBar
        initial={{ ...EMPTY_SEARCH_FILTER_STATE, capability: ["unknown_cap"] }}
        facets={{}}
        onEmit={onEmit}
      />,
    );

    const removePill = screen.getByRole("button", { name: "Remove Capability unknown_cap filter" });
    await user.click(removePill);
    expect(onEmit).toHaveBeenLastCalledWith(EMPTY_SEARCH_FILTER_STATE);
  });

  it("navigates from the clamped active option after facet choices shrink", async () => {
    const user = userEvent.setup();
    const { rerender } = render(
      <SearchFacetFilterBar
        value={EMPTY_SEARCH_FILTER_STATE}
        facets={{ apps: { alpha: 30, beta: 20, gamma: 10 } }}
        onChange={vi.fn()}
      />,
    );

    const appPicker = screen.getByRole("combobox", { name: "App" });
    await user.click(appPicker);
    await user.keyboard("{ArrowDown}{ArrowDown}");
    const gamma = screen.getByRole("option", { name: "gamma (10)" });
    expect(appPicker).toHaveAttribute("aria-activedescendant", gamma.id);

    rerender(
      <SearchFacetFilterBar
        value={EMPTY_SEARCH_FILTER_STATE}
        facets={{ apps: { alpha: 30, beta: 20 } }}
        onChange={vi.fn()}
      />,
    );
    const beta = screen.getByRole("option", { name: "beta (20)" });
    expect(appPicker).toHaveAttribute("aria-activedescendant", beta.id);

    await user.keyboard("{ArrowUp}");
    const alpha = screen.getByRole("option", { name: "alpha (30)" });
    expect(appPicker).toHaveAttribute("aria-activedescendant", alpha.id);
  });

  it("closes open menus and disables all mutation controls when disabled becomes true", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const activeState: SearchFilterState = {
      ...EMPTY_SEARCH_FILTER_STATE,
      appSlug: ["slack"],
      minRuntimeSec: 10,
    };
    const { rerender } = render(
      <SearchFacetFilterBar
        value={activeState}
        facets={sampleFacets}
        onChange={onChange}
      />,
    );

    await user.click(screen.getByRole("combobox", { name: "App" }));
    expect(screen.getByRole("listbox", { name: "App" })).toBeInTheDocument();

    rerender(
      <SearchFacetFilterBar
        value={activeState}
        facets={sampleFacets}
        disabled
        onChange={onChange}
      />,
    );

    expect(screen.queryByRole("listbox", { name: "App" })).not.toBeInTheDocument();
    const removeApp = screen.getByRole("button", { name: "Remove App slack filter" });
    const removeRuntime = screen.getByRole("button", { name: "Remove runtime filter" });
    const clearButton = screen.getByRole("button", { name: "Clear filters" });
    expect(removeApp).toBeDisabled();
    expect(removeRuntime).toBeDisabled();
    expect(clearButton).toBeDisabled();

    fireEvent.click(removeApp);
    fireEvent.click(removeRuntime);
    fireEvent.click(clearButton);
    expect(onChange).not.toHaveBeenCalled();

    rerender(
      <SearchFacetFilterBar
        value={activeState}
        facets={sampleFacets}
        disabled={false}
        onChange={onChange}
      />,
    );
    expect(screen.queryByRole("listbox", { name: "App" })).not.toBeInTheDocument();
  });

  it("discards stale invalid runtime drafts when controlled bounds change and return", () => {
    const { rerender } = render(
      <SearchFacetFilterBar
        value={EMPTY_SEARCH_FILTER_STATE}
        facets={sampleFacets}
        onChange={vi.fn()}
      />,
    );

    const minInput = screen.getByLabelText("Min runtime (s)");
    fireEvent.change(minInput, { target: { value: "-5" } });
    expect(screen.getByRole("alert")).toHaveTextContent("0 seconds or greater");

    rerender(
      <SearchFacetFilterBar
        value={{ ...EMPTY_SEARCH_FILTER_STATE, minRuntimeSec: 10 }}
        facets={sampleFacets}
        onChange={vi.fn()}
      />,
    );
    expect(minInput).toHaveValue(10);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    rerender(
      <SearchFacetFilterBar
        value={EMPTY_SEARCH_FILTER_STATE}
        facets={sampleFacets}
        onChange={vi.fn()}
      />,
    );
    expect(minInput).toHaveValue(null);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});

it("limits pickers to the requested axes and replaces uncounted seeds with live options", /** Exercise cold and live lists. */ () => {
  const props = {
    value: EMPTY_SEARCH_FILTER_STATE, labels: sampleLabels, onChange: vi.fn(),
    axes: ["domains"] as const, seedOptions: { domains: ["finance_accounting"] },
  };
  const view = render(<SearchFacetFilterBar {...props} />);
  expect(screen.getAllByRole("combobox")).toHaveLength(1);
  fireEvent.focus(screen.getByLabelText("Domain"));
  expect(screen.getByRole("option", { name: "Finance & Accounting" })).toBeVisible();
  view.rerender(<SearchFacetFilterBar {...props} facets={{ domains: { health_medicine: 2 } }} />);
  expect(screen.getByRole("option", { name: "Health & Medicine (2)" })).toBeVisible();
  expect(screen.queryByText("Finance & Accounting")).toBeNull();
  view.rerender(<SearchFacetFilterBar {...props} facets={{ domains: {} }} />);
  expect(screen.getByRole("option", { name: "Finance & Accounting" })).toBeVisible();
  expect(screen.queryByText("Health & Medicine")).toBeNull();
});

it("allows a custom MCP before counts arrive without inventing taxonomy keys", /** Select a case-sensitive name by keyboard. */ () => {
  const change = vi.fn();
  render(<SearchFacetFilterBar value={EMPTY_SEARCH_FILTER_STATE} onChange={change} allowCustomAxes={["mcps"]} />);
  for (const label of ["Domain", "Named MCP"]) {
    const picker = screen.getByLabelText(label);
    fireEvent.change(picker, { target: { value: " Team-Box " } });
    fireEvent.keyDown(picker, { key: "Enter" });
  }
  expect(change).toHaveBeenCalledExactlyOnceWith({ ...EMPTY_SEARCH_FILTER_STATE, mcp: ["Team-Box"] });
});
