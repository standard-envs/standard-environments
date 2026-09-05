import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { AgentRosterEntry } from "@/contracts";
import type { OpenRouterModelSearchResult } from "@/data/client";

import { OpenRouterModelCombobox } from "./openrouter-model-combobox";

// A test that times out mid-body never reaches its own `useRealTimers()`
// cleanup, which would otherwise poison every later test in this file.
afterEach(() => {
  vi.useRealTimers();
});

function model(providerModelId: string, overrides: Record<string, unknown> = {}) {
  return {
    providerModelId,
    harborModelName: `openrouter/${providerModelId}`,
    displayName: providerModelId,
    contextLength: 32_000,
    inputModalities: ["text"],
    outputModalities: ["text"],
    supportedParameters: [],
    price: null,
    efforts: [],
    isFree: true,
    available: true,
    ...overrides,
  };
}

function agent(overrides: Partial<AgentRosterEntry> = {}): AgentRosterEntry {
  return {
    name: "aider",
    state: "available",
    credentialProvider: "openrouter",
    credentialKinds: ["api_key"],
    routing: {
      classification: "shared-routing",
      acceptedProviders: ["openrouter"],
      credentialChannel: "model_connection",
      evidenceFreshness: "fresh",
    },
    modelCatalog: {
      state: "credential_derived",
      choices: ["acme/one"],
      freshness: "fresh",
      models: [model("acme/one")],
    },
    ...overrides,
  };
}

describe("OpenRouterModelCombobox", () => {
  it("consumes the search endpoint with q, free_only, limit, and offset", async () => {
    const user = userEvent.setup();
    const searchModels = vi.fn().mockResolvedValue({
      items: [model("acme/ling")],
      total: 1,
      limit: 20,
      offset: 0,
      providerTotal: 1,
    });
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent()}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );

    await user.type(screen.getByRole("combobox", { name: "aider model" }), "ling");
    await user.click(document.body); // free_only checkbox unrelated; force a settle
    await waitFor(() =>
      expect(searchModels).toHaveBeenLastCalledWith(
        { q: "ling", freeOnly: false, limit: 20 },
        expect.anything(),
      ),
    );

    await user.click(screen.getByRole("checkbox", { name: "Free only" }));
    await waitFor(() =>
      expect(searchModels).toHaveBeenLastCalledWith(
        { q: "ling", freeOnly: true, limit: 20 },
        expect.anything(),
      ),
    );
  });

  it("debounces the live search rather than firing on every keystroke", async () => {
    vi.useFakeTimers();
    const searchModels = vi.fn().mockResolvedValue({
      items: [],
      total: 0,
      limit: 20,
      offset: 0,
      providerTotal: 0,
    });
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent()}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={200}
      />,
    );
    searchModels.mockClear(); // discard the initial empty-query search on mount

    const input = screen.getByRole("combobox", { name: "aider model" });
    fireEvent.change(input, { target: { value: "l" } });
    fireEvent.change(input, { target: { value: "li" } });
    fireEvent.change(input, { target: { value: "lin" } });
    fireEvent.change(input, { target: { value: "ling" } });
    expect(searchModels).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(200);

    expect(searchModels).toHaveBeenCalledTimes(1);
    expect(searchModels).toHaveBeenCalledWith(
      { q: "ling", freeOnly: false, limit: 20 },
      expect.anything(),
    );
  });

  it("shows a loading state while a live search request is in flight", async () => {
    let resolveSearch: (value: OpenRouterModelSearchResult) => void = () => {};
    const searchModels = vi.fn(
      () =>
        new Promise<OpenRouterModelSearchResult>((resolve) => {
          resolveSearch = resolve;
        }),
    );
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent()}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );

    expect(screen.getByText(/searching…/)).toBeInTheDocument();
    await waitFor(() => expect(searchModels).toHaveBeenCalled());
    resolveSearch({ items: [], total: 0, limit: 20, offset: 0, providerTotal: 0 });
    await waitFor(() => expect(screen.queryByText(/searching…/)).not.toBeInTheDocument());
  });

  it("shows a no-results state when nothing matches the query", async () => {
    const user = userEvent.setup();
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent()}
        value=""
        onSelect={vi.fn()}
      />,
    );

    await user.type(screen.getByRole("combobox", { name: "aider model" }), "no-such-model");

    expect(screen.getByText(/No models match/)).toBeInTheDocument();
  });

  it("shows an incomplete-catalog banner and falls back to the local catalog when live search fails", async () => {
    const searchModels = vi.fn().mockRejectedValue(new Error("network down"));
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent()}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );

    await waitFor(() =>
      expect(screen.getByText(/live search unavailable/)).toBeInTheDocument(),
    );
    expect(
      within(screen.getByRole("listbox", { name: "aider model results" })).getByRole(
        "option",
        { name: /acme\/one/ },
      ),
    ).toBeVisible();
  });

  it("shows the retained catalog's stale note without a live transport", () => {
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({
          modelCatalog: {
            state: "credential_derived",
            choices: [],
            freshness: "stale",
            reason: "cache_expired",
            models: [model("acme/one")],
          },
        })}
        value=""
        onSelect={vi.fn()}
      />,
    );

    expect(screen.getByText(/stale catalog/)).toBeInTheDocument();
  });

  it("renders one row per model id with both route badges when direct and platform both offer it", () => {
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({
          modelCatalog: {
            state: "credential_derived",
            choices: ["acme/shared"],
            freshness: "fresh",
            models: [model("acme/shared")],
          },
          gatewayModels: {
            state: "gateway_proven",
            choices: ["acme/shared"],
            freshness: "fresh",
          },
        })}
        value=""
        onSelect={vi.fn()}
      />,
    );

    const results = screen.getByRole("listbox", { name: "aider model results" });
    const rows = within(results).getAllByRole("option", { name: /acme\/shared/ });
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveTextContent("Direct OpenRouter + Platform LiteLLM");
  });

  it("shows a per-model disabled reason for a harness with no proven route", () => {
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({
          modelCatalog: {
            state: "credential_derived",
            choices: ["acme/unproven"],
            freshness: "fresh",
            models: [
              model("acme/unproven", {
                available: false,
                availabilityReason: "no proven route for this harness",
              }),
            ],
          },
        })}
        value=""
        onSelect={vi.fn()}
      />,
    );

    const option = screen.getByRole("option", { name: /no proven route for this harness/ });
    expect(option).toBeDisabled();
    expect(option).toHaveAttribute("title", "no proven route for this harness");
  });

  it("keeps a typed query across a harness/value change", async () => {
    const user = userEvent.setup();
    const { rerender } = render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent()}
        value="acme/one"
        onSelect={vi.fn()}
      />,
    );

    const input = screen.getByRole("combobox", { name: "aider model" });
    await user.type(input, "ling");
    expect(input).toHaveValue("ling");

    rerender(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent()}
        value="acme/two"
        onSelect={vi.fn()}
      />,
    );

    expect(screen.getByRole("combobox", { name: "aider model" })).toHaveValue("ling");
  });

  it("selects via keyboard: ArrowDown then Enter submits the exact model id", async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({
          modelCatalog: {
            state: "credential_derived",
            choices: ["acme/one", "acme/two"],
            freshness: "fresh",
            models: [model("acme/one"), model("acme/two")],
          },
        })}
        value=""
        onSelect={onSelect}
      />,
    );

    const input = screen.getByRole("combobox", { name: "aider model" });
    await user.click(input);
    await user.keyboard("{ArrowDown}{Enter}");

    expect(onSelect).toHaveBeenCalledWith("acme/two");
  });

  it("clears the typed query on Escape", async () => {
    const user = userEvent.setup();
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent()}
        value=""
        onSelect={vi.fn()}
      />,
    );

    const input = screen.getByRole("combobox", { name: "aider model" });
    await user.type(input, "something");
    await user.keyboard("{Escape}");

    expect(input).toHaveValue("");
  });

  it("restores focus to the input after a mouse click selection", async () => {
    const user = userEvent.setup();
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent()}
        value=""
        onSelect={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("option", { name: /acme\/one/ }));

    expect(screen.getByRole("combobox", { name: "aider model" })).toHaveFocus();
  });
});
