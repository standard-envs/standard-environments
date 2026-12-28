import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { AgentRosterEntry, ModelEndpoint } from "@/contracts";
import type { OpenRouterModelSearchResult } from "@/data/client";

import { AgentDropdown } from "./agent-dropdown";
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
    provider: "openrouter",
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
  it.each([
    ["vendor/m", "openrouter/vendor/m"],
    ["openrouter/vendor/m", "vendor/m"],
  ])("shows and reselects the saved spelling %s on its own key only", (value, offered) => {
    const credentialId = "9a9e3327-38ae-451e-a486-cebc7ce60ff5";
    const other = "d13b3791-bba3-4ba8-a328-ad21f0696510";
    const onSelect = vi.fn();
    const row = agent({
      modelRoutes: [credentialId, other].map((id) => ({
        provider: "openrouter", credentialId: id, credentialLabel: "Same", gateway: "litellm",
        catalog: { state: "gateway_proven", choices: [id === other ? value : offered], freshness: "fresh" },
      })),
    });
    const listings = new Map([credentialId, other].map((id) => [id, {
      items: [
        model("vendor/m", { displayName: id === other ? "Elsewhere" : "Mine", isFree: id === other }),
        ...(id === credentialId ? [model("vendor/free-sibling", { displayName: "Free Sibling", isFree: true })] : []),
      ],
      total: id === credentialId ? 2 : 1, freshness: "fresh" as const,
    }]));
    render(<OpenRouterModelCombobox id="saved" label="saved model" agent={row} value={value}
      credentialId={credentialId} source={`byok:${credentialId}`} onSelect={onSelect} credentialListings={listings} />);
    const input = screen.getByRole("combobox", { name: "saved model" });
    const selected = screen.getByRole("option", { selected: true });
    expect(selected).toHaveAccessibleName(expect.stringContaining(`Mine (${value})`));
    expect(within(selected).getByText(value)).toBeVisible();
    fireEvent.click(selected);
    expect(onSelect).toHaveBeenCalledWith(expect.objectContaining({ credentialId, providerModelId: value }));
    fireEvent.change(input, { target: { value: offered } });
    expect(screen.getByText(/Same · 9a9e3327 · 1$/)).toBeVisible();
    fireEvent.change(input, { target: { value: "Elsewhere" } });
    expect(screen.getByText(/Same · 9a9e3327 · 0$/)).toBeVisible();
    expect(screen.getByRole("option", { selected: true })).toBe(selected);
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onSelect).toHaveBeenCalledTimes(2);
    expect(onSelect).toHaveBeenLastCalledWith(expect.objectContaining({ credentialId, providerModelId: value }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Free only" }));
    expect(screen.queryByRole("option", { name: /Mine/ })).toBeNull();
    expect(screen.getByRole("option", { name: /Free Sibling/ })).toBeVisible();
    expect(screen.getByRole("status", { name: "saved model selection" })).toHaveTextContent("Mine");
  });

  it("never invents a live-search pin for a model missing from its own key", () => {
    const onSelect = vi.fn();
    render(<OpenRouterModelCombobox id="removed" label="removed model" value="vendor/gone"
      credentialId="cred-a" onSelect={onSelect} notOffered agent={agent({
        modelRoutes: [{ credentialId: "cred-a", provider: "openrouter", gateway: "litellm",
          catalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] } }],
      })} />);
    expect(screen.queryByRole("option", { name: /vendor\/gone/ })).toBeNull();
    expect(screen.getByRole("status", { name: "removed model selection" })).toHaveTextContent("not offered");
  });

  it("renders equal Platform and CheaperInference BYOK models as separate choices", async () => {
    const credentialId = "9a9e3327-38ae-451e-a486-cebc7ce60ff5";
    const onSelect = vi.fn();
    const shared = model("cheaperinference/acme/model", {
      displayName: "Acme Model",
    });
    render(
      <OpenRouterModelCombobox
        id="funding"
        label="funding model"
        value=""
        onSelect={onSelect}
        agent={agent({
          credentialProvider: undefined,
          gatewayModels: {
            state: "gateway_proven",
            choices: [],
            freshness: "fresh",
            models: [shared],
          },
          modelRoutes: [
            {
              provider: "cheaperinference",
              credentialId,
              credentialLabel: "Personal CI",
              gateway: "litellm",
              catalog: {
                state: "gateway_proven",
                choices: [],
                freshness: "fresh",
                models: [shared],
              },
            },
          ],
        })}
      />,
    );

    const platform = screen.getByRole("option", {
      name: /Acme Model.*OpenRouter · owner's key/,
    });
    const byok = screen.getByRole("option", {
      name: /Acme Model.*CheaperInference · Personal CI/,
    });
    expect(platform).toBeVisible();
    expect(byok).toBeVisible();

    await userEvent.click(byok);
    expect(onSelect).toHaveBeenCalledWith(
      expect.objectContaining({ credentialId, routes: ["byo_api_key"] }),
    );
  });

  it("renders a price on a BYOK row from its credential's listing, keeping the submitted id (ticket 424, Codex r1)", () => {
    const credentialId = "9a9e3327-38ae-451e-a486-cebc7ce60ff5";
    // Production shape: the roster's choice is the Harbor name; the listing
    // carries the bare provider id beside it (`_live_catalog`, ticket 424).
    const priced = model("acme-model", {
      harborModelName: "cheaperinference/acme-model",
      provider: "cheaperinference",
      displayName: "Acme Model",
      isFree: false,
      price: {
        inputUsdPerToken: "0.00000125",
        outputUsdPerToken: "0.00001",
        requestUsd: null,
        imageUsd: null,
        webSearchUsd: null,
        internalReasoningUsd: null,
        inputCacheReadUsdPerToken: null,
        inputCacheWriteUsdPerToken: null,
        currency: "USD" as const,
        tokenUnit: "token" as const,
        requestUnit: "request" as const,
        imageUnit: "image" as const,
        observedAt: "2026-09-16T12:00:00Z",
      },
    });
    const onSelect = vi.fn();
    const routed = agent({
      credentialProvider: undefined,
      modelRoutes: [
        {
          provider: "cheaperinference",
          credentialId,
          credentialLabel: "Personal CI",
          gateway: "litellm",
          catalog: {
            state: "gateway_proven",
            choices: ["cheaperinference/acme-model"],
            freshness: "fresh",
          },
        },
      ],
    });
    const view = render(
      <OpenRouterModelCombobox
        id="funding"
        label="funding model"
        value=""
        onSelect={onSelect}
        agent={routed}
      />,
    );

    // Before the listing resolves: the roster's id-only row, no price yet.
    expect(
      screen.getByRole("option", { name: /cheaperinference\/acme-model.*Personal CI/ }),
    ).toHaveTextContent("pricing unavailable");

    view.rerender(
      <OpenRouterModelCombobox
        id="funding"
        label="funding model"
        value=""
        onSelect={onSelect}
        agent={routed}
        credentialListings={
          new Map([[credentialId, { items: [priced], total: 1, freshness: "fresh" as const }]])
        }
      />,
    );
    const pricedRow = screen.getByRole("option", { name: /Acme Model.*Personal CI/ });
    expect(pricedRow).toHaveTextContent("$1.25 input · $10 output / 1M tokens");
    expect(pricedRow).not.toHaveTextContent("pricing unavailable");
  });

  it("drops a credential's rows and shows its own reason when its listing says unavailable (ticket 424, Codex r1)", () => {
    const credentialId = "9a9e3327-38ae-451e-a486-cebc7ce60ff5";
    render(
      <OpenRouterModelCombobox
        id="funding"
        label="funding model"
        value=""
        source={`byok:${credentialId}`}
        onSelect={vi.fn()}
        agent={agent({
          credentialProvider: undefined,
          modelRoutes: [
            {
              provider: "cheaperinference",
              credentialId,
              credentialLabel: "Personal CI",
              gateway: "litellm",
              catalog: {
                state: "gateway_proven",
                choices: ["cheaperinference/acme-model"],
                freshness: "fresh",
              },
            },
          ],
        })}
        credentialListings={
          new Map([
            [
              credentialId,
              {
                items: [],
                total: 0,
                freshness: "unavailable" as const,
                reason: "credential_unusable" as const,
              },
            ],
          ])
        }
      />,
    );

    expect(screen.queryByRole("option", { name: /acme-model/ })).toBeNull();
    expect(
      screen.getAllByRole("status").map((status) => status.textContent),
    ).toContainEqual(expect.stringContaining("No usable credential to list models; add or replace one in Settings."));
  });

  it("falls back to the generic BYOK route label for an unlabeled credential", () => {
    const shared = model("cheaperinference/acme/model", {
      displayName: "Acme Model",
    });
    render(
      <OpenRouterModelCombobox
        id="unlabeled-funding"
        label="unlabeled funding model"
        value=""
        onSelect={vi.fn()}
        agent={agent({
          credentialProvider: undefined,
          modelRoutes: [
            {
              provider: "cheaperinference",
              credentialId: "9a9e3327-38ae-451e-a486-cebc7ce60ff5",
              gateway: "litellm",
              catalog: {
                state: "gateway_proven",
                choices: [],
                freshness: "fresh",
                models: [shared],
              },
            },
          ],
        })}
      />,
    );

    expect(
      screen.getByRole("option", { name: /Acme Model.*Your API key/ }),
    ).toBeVisible();
  });

  it.each(["anthropic", "google", "openai"] as const)("labels native %s API-key models with their provider and metered pricing", (provider) => {
    render(<OpenRouterModelCombobox id="native" label="native model" value="" onSelect={vi.fn()}
      agent={agent({ credentialProvider: provider, satisfyingCredentialSource: "byo_api_key",
        modelCatalog: { state: "credential_derived", choices: [], freshness: "fresh",
          models: [model("native/model", { isFree: false })] },
        gatewayModels: { state: "gateway_proven", choices: ["gateway/model"], freshness: "fresh" },
      })} />);
    const native = screen.getByRole("option", { name: /native\/model/ });
    expect(native).toHaveTextContent(new RegExp(`Direct ${provider}`, "i"));
    expect(native).toHaveTextContent("metered by the provider");
    expect(native).not.toHaveTextContent("subscription");
    expect(native).not.toHaveTextContent("OpenRouter");
    expect(screen.getByRole("option", { name: /gateway\/model/ })).toHaveTextContent("pricing unavailable");
  });

  it.each([false, true])("retains selected names across search pages with ID-only fallback %s and resets on external selection", async (idOnlyFallback) => {
    const user = userEvent.setup();
    const selectedId = "inclusionai/ling-3.0-flash-sante:free";
    const searchModels = vi.fn(async ({ q }: { q?: string }) => ({
      items: q === "other" ? [] : [model(selectedId, { displayName: q === "renamed" ? "Updated Ling" : "Ling Sante" })],
      total: q === "other" ? 0 : 1, limit: 20, offset: 0, providerTotal: 1, freshness: "fresh" as const,
    }));
    const source = agent({ modelCatalog: { state: "credential_derived", choices: idOnlyFallback ? [selectedId] : [], freshness: "fresh" } });
    const picker = (value: string) => <OpenRouterModelCombobox id="live" label="live model" agent={source}
      value={value} onSelect={vi.fn()} searchModels={searchModels} debounceMs={0} />;
    const view = render(picker(""));
    await screen.findByRole("option", { name: /Ling Sante/ });
    view.rerender(picker(selectedId));
    const selection = screen.getByRole("status", { name: "live model selection" });
    const input = screen.getByRole("combobox", { name: "live model" });
    await user.type(input, "other");
    await screen.findByText("showing 0 of 0");
    expect(selection).toHaveTextContent("Ling Sante");
    expect(selection).toHaveTextContent(selectedId);
    await user.clear(input);
    await user.type(input, "renamed");
    await waitFor(() => expect(selection).toHaveTextContent("Updated Ling"));
    await user.clear(input);
    await user.type(input, "other");
    await screen.findByText("showing 0 of 0");
    view.rerender(picker("external/model"));
    expect(screen.getByRole("status", { name: "live model selection" })).toHaveTextContent("external/model");
    expect(screen.getByRole("status", { name: "live model selection" })).not.toHaveTextContent("Ling");
    view.rerender(picker(""));
    expect(screen.getByRole("status", { name: "live model selection" })).toHaveTextContent("No model selected");
  });

  it("confirms the selected model while hover, keyboard focus, and filters browse other models", async () => {
    const user = userEvent.setup();
    const lingId = "inclusionai/ling-3.0-flash-sante:free";
    const otherId = "nvidia/nemotron-3-super:free";
    function Picker() {
      const [value, setValue] = useState("");
      return <OpenRouterModelCombobox id="pi-model" label="pi model" value={value}
        agent={agent({ modelCatalog: { state: "credential_derived", choices: [], freshness: "fresh",
          models: [model(lingId, { displayName: "Ling 3.0 Flash Sante" }), model(otherId, { displayName: "Nemotron 3 Super" })],
        } })}
        onSelect={(option) => setValue(option.providerModelId)} />;
    }
    render(<Picker />);
    const selection = screen.getByRole("status", { name: "pi model selection" });
    expect(selection).toHaveTextContent("No model selected");
    const ling = screen.getByRole("option", { name: /Ling 3.0 Flash Sante/ });
    const other = screen.getByRole("option", { name: /Nemotron 3 Super/ });
    await user.click(ling);
    expect(selection).toHaveTextContent("✓ Selected model");
    expect(selection).toHaveTextContent(lingId);
    expect(within(ling).getByText("✓ Selected")).toBeVisible();
    await user.hover(other);
    expect(selection).toHaveTextContent(lingId);
    expect(within(other).queryByText("✓ Selected")).not.toBeInTheDocument();
    const input = screen.getByRole("combobox", { name: "pi model" });
    await user.click(input);
    await user.keyboard("{Enter}");
    expect(selection).toHaveTextContent(otherId);
    expect(other).toHaveAttribute("aria-selected", "true");
    expect(within(ling).queryByText("✓ Selected")).not.toBeInTheDocument();
    await user.type(input, "Ling");
    expect(selection).toHaveTextContent(otherId);
  });

  it("keeps the selected summary visible when Free only hides a paid selection", async () => {
    const user = userEvent.setup();
    render(<OpenRouterModelCombobox id="paid" label="paid model" value="acme/paid" onSelect={vi.fn()}
      agent={agent({ modelCatalog: { state: "credential_derived", choices: [], freshness: "fresh",
        models: [model("acme/paid", { isFree: false }), model("acme/free", { isFree: true })],
      } })} />);
    await user.click(screen.getByRole("checkbox", { name: "Free only" }));
    expect(screen.queryByRole("option", { name: /acme\/paid/ })).not.toBeInTheDocument();
    expect(screen.getByRole("option", { name: /acme\/free/ })).toBeInTheDocument();
    expect(screen.getByRole("status", { name: "paid model selection" })).toHaveTextContent("acme/paid");
  });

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
        { q: "ling", freeOnly: false, limit: 20, offset: 0 },
        expect.anything(),
      ),
    );

    await user.click(screen.getByRole("checkbox", { name: "Free only" }));
    await waitFor(() =>
      expect(searchModels).toHaveBeenLastCalledWith(
        { q: "ling", freeOnly: true, limit: 20, offset: 0 },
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
      { q: "ling", freeOnly: false, limit: 20, offset: 0 },
      expect.anything(),
    );
  });

  it("searches once after a word typed in a drop-down's box, and not when it only opens", async () => {
    vi.useFakeTimers();
    const searchModels = vi.fn().mockResolvedValue({
      items: [], total: 0, limit: 20, offset: 0, providerTotal: 0,
    });
    render(
      <AgentDropdown summary="none">
        <OpenRouterModelCombobox id="target-0-model" label="aider model" agent={agent()} value=""
          onSelect={vi.fn()} searchModels={searchModels} debounceMs={200} searchOnDemand />
      </AgentDropdown>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Credential and model: none" }));
    await vi.advanceTimersByTimeAsync(200);
    expect(searchModels).not.toHaveBeenCalled();

    // Keys closer together than the pause the search waits for.
    for (const value of ["l", "li", "lin", "ling"]) {
      fireEvent.change(screen.getByRole("searchbox"), { target: { value } });
      await vi.advanceTimersByTimeAsync(50);
    }
    expect(searchModels).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(200);

    expect(searchModels).toHaveBeenCalledTimes(1);
    expect(searchModels).toHaveBeenCalledWith(
      { q: "ling", freeOnly: false, limit: 20, offset: 0 },
      expect.anything(),
    );
  });

  it.each([
    ["Escape", () => fireEvent.keyDown(screen.getByRole("searchbox"), { key: "Escape" })],
    ["a model pick", () => fireEvent.click(screen.getByRole("option", { name: /acme\/one/ }))],
  ])("asks for nothing once %s closes a searched drop-down, and for the whole list when it reopens", async (_way, closeIt) => {
    vi.useFakeTimers();
    const searchModels = vi.fn().mockResolvedValue({
      items: [], total: 0, limit: 20, offset: 0, providerTotal: 0,
    });
    render(
      <AgentDropdown summary="none">
        <OpenRouterModelCombobox id="target-0-model" label="aider model" agent={agent()} value=""
          onSelect={vi.fn()} searchModels={searchModels} debounceMs={200} searchOnDemand />
      </AgentDropdown>,
    );
    const settle = () => act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    const button = screen.getByRole("button", { name: "Credential and model: none" });
    fireEvent.click(button);
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "one" } });
    await settle();
    expect(searchModels).toHaveBeenCalledTimes(1);

    closeIt();
    await settle();
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(searchModels).toHaveBeenCalledTimes(1);

    fireEvent.click(button);
    expect(screen.getByRole("searchbox")).toHaveValue("");
    await settle();
    expect(searchModels).toHaveBeenCalledTimes(2);
    expect(searchModels).toHaveBeenLastCalledWith(
      { q: undefined, freeOnly: false, limit: 20, offset: 0 },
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
    expect(rows[0]).toHaveTextContent("Direct OpenRouter + OpenRouter · owner's key");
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

    expect(onSelect).toHaveBeenCalledWith(
      expect.objectContaining({ providerModelId: "acme/two", routes: ["direct"] }),
    );
  });

  it("labels a gateway-only row's live search results platform, not direct (193)", async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();
    const searchModels = vi.fn().mockResolvedValue({
      items: [model("inclusionai/ling-3.0-flash-sante:free")],
      total: 1,
      limit: 20,
      offset: 0,
      providerTotal: 409,
    });
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="goose model"
        agent={agent({
          name: "goose",
          credentialProvider: undefined,
          modelCatalog: {
            state: "gateway_proven",
            choices: [],
            freshness: "unavailable",
          },
        })}
        value=""
        onSelect={onSelect}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );

    await user.type(
      screen.getByRole("combobox", { name: "goose model" }),
      "ling-3.0-flash-sante",
    );
    const option = await screen.findByRole("option", {
      name: /ling-3\.0-flash-sante/,
    });
    await user.click(option);

    expect(onSelect).toHaveBeenCalledWith(
      expect.objectContaining({
        providerModelId: "inclusionai/ling-3.0-flash-sante:free",
        routes: ["owner_keys"],
      }),
    );
  });

  it("disables a gateway-only row's embedded platform rows when the live catalog is unavailable (193)", async () => {
    const ling = "inclusionai/ling-3.0-flash-sante:free";
    const searchModels = vi.fn().mockResolvedValue({
      items: [],
      total: 0,
      limit: 20,
      offset: 0,
      providerTotal: 0,
      freshness: "unavailable",
      reason: "provider_unavailable",
    });
    const smoke = "inclusionai/ling-3.0-flash-fin:free";
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="goose model"
        agent={agent({
          name: "goose",
          credentialProvider: undefined,
          routing: {
            ...agent().routing,
            gatewaySmokeProven: true,
            gatewaySmokeModel: `openrouter/${smoke}`,
          },
          modelCatalog: { state: "gateway_proven", choices: [ling, smoke], freshness: "fresh" },
          gatewayModels: { state: "gateway_proven", choices: [ling, smoke], freshness: "fresh" },
        })}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );

    await waitFor(() => expect(searchModels).toHaveBeenCalled());
    const option = await screen.findByRole("option", { name: /ling-3\.0-flash-sante/ });
    await waitFor(() => expect(option).toBeDisabled());
    expect(option).toHaveAttribute("title", "The provider is unavailable.");
    // The retained smoke model's proof is the route's, so it stays launchable.
    expect(screen.getByRole("option", { name: /ling-3\.0-flash-fin/ })).not.toBeDisabled();
  });

  it("keeps native models selectable when a platform-route live verdict is unavailable (193)", async () => {
    const searchModels = vi.fn().mockResolvedValue({
      items: [],
      total: 0,
      limit: 20,
      offset: 0,
      providerTotal: 0,
      freshness: "unavailable",
      reason: "provider_unavailable",
    });
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="claude-code model"
        agent={agent({
          name: "claude-code",
          credentialProvider: "anthropic",
          modelCatalog: {
            state: "credential_derived",
            choices: ["claude-sonnet-5"],
            freshness: "fresh",
            models: [model("claude-sonnet-5")],
          },
          gatewayModels: {
            state: "gateway_proven",
            choices: ["inclusionai/ling-3.0-flash-sante:free"],
            freshness: "fresh",
          },
        })}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );

    await waitFor(() => expect(searchModels).toHaveBeenCalled());
    const ownerKeysRow = await screen.findByRole("option", { name: /ling-3\.0-flash-sante/ });
    await waitFor(() => expect(ownerKeysRow).toBeDisabled());
    expect(screen.getByRole("option", { name: /claude-sonnet-5/ })).not.toBeDisabled();
  });

  it("gives a dual-route agent's live results both routes (193)", async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();
    const searchModels = vi.fn().mockResolvedValue({
      items: [model("inclusionai/ling-3.0-flash-sante:free")],
      total: 1,
      limit: 20,
      offset: 0,
      providerTotal: 409,
    });
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({
          gatewayModels: { state: "gateway_proven", choices: [], freshness: "fresh" },
        })}
        value=""
        onSelect={onSelect}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );

    await user.type(
      screen.getByRole("combobox", { name: "aider model" }),
      "ling-3.0-flash-sante",
    );
    await user.click(await screen.findByRole("option", { name: /ling-3\.0-flash-sante/ }));

    expect(onSelect).toHaveBeenCalledWith(
      expect.objectContaining({
        providerModelId: "inclusionai/ling-3.0-flash-sante:free",
        routes: ["direct", "owner_keys"],
      }),
    );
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

  it("keeps both route badges from the embedded catalogs for a model outside the live page (ticket 169 §2)", async () => {
    const searchModels = vi.fn().mockResolvedValue({
      items: [model("acme/live-only")],
      total: 1,
      limit: 20,
      offset: 0,
      providerTotal: 1,
    });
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
        searchModels={searchModels}
        debounceMs={0}
      />,
    );

    await waitFor(() => expect(searchModels).toHaveBeenCalled());
    const results = screen.getByRole("listbox", { name: "aider model results" });
    const rows = within(results).getAllByRole("option", { name: /acme\/shared/ });
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveTextContent("Direct OpenRouter + OpenRouter · owner's key");
  });

  it('shows "Show more" and appends the next offset page, keeping the count truthful (ticket 169 §3)', async () => {
    const searchModels = vi.fn().mockImplementation(({ offset }) =>
      Promise.resolve(
        offset === 0
          ? { items: [model("acme/a"), model("acme/b")], total: 3, limit: 2, offset: 0, providerTotal: 3 }
          : { items: [model("acme/c")], total: 3, limit: 2, offset: 2, providerTotal: 3 },
      ),
    );
    const user = userEvent.setup();
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({ modelCatalog: { state: "credential_derived", choices: [], freshness: "fresh", models: [] } })}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );

    await waitFor(() => expect(screen.getByText(/showing 2 of 3/)).toBeInTheDocument());
    expect(screen.queryByRole("option", { name: /acme\/c/ })).toBeNull();

    await user.click(screen.getByRole("button", { name: "Show more" }));

    await waitFor(() => expect(screen.getByRole("option", { name: /acme\/c/ })).toBeInTheDocument());
    expect(screen.getByText(/showing 3 of 3/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
    expect(searchModels).toHaveBeenLastCalledWith({
      q: undefined,
      freeOnly: false,
      limit: 20,
      offset: 2,
    });
  });

  it('hides "Show more" the instant the query changes, before the new page lands (PR 236, Codex P2)', async () => {
    const searchModels = vi.fn().mockImplementation(({ q, offset }) =>
      !q
        ? Promise.resolve(
            offset === 0
              ? { items: [model("acme/a"), model("acme/b")], total: 3, limit: 2, offset: 0, providerTotal: 3 }
              : { items: [model("acme/c")], total: 3, limit: 2, offset: 2, providerTotal: 3 },
          )
        : new Promise(() => {}), // still in flight for the rest of this test
    );
    const user = userEvent.setup();
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({ modelCatalog: { state: "credential_derived", choices: [], freshness: "fresh", models: [] } })}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );

    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Show more" })).toBeInTheDocument(),
    );

    await user.type(screen.getByRole("combobox", { name: "aider model" }), "z");

    // No page belongs to "z" yet -- the button must not offer to extend the
    // now-stale "" page while its own fetch is still unresolved.
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
  });

  it("keeps the currently selected model pinned and visible once the query no longer matches it (ticket 169 §3)", async () => {
    const user = userEvent.setup();
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent()}
        value="acme/one"
        onSelect={vi.fn()}
      />,
    );

    await user.type(screen.getByRole("combobox", { name: "aider model" }), "unrelated-query");

    expect(screen.getByRole("option", { name: /acme\/one/ })).toBeInTheDocument();
  });

  it("shows the live result's own stale note even when the embedded catalog is fresh (ticket 169 §4)", async () => {
    const searchModels = vi.fn().mockResolvedValue({
      items: [model("acme/one")],
      total: 1,
      limit: 20,
      offset: 0,
      providerTotal: 1,
      freshness: "stale",
      reason: "cache_expired",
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

    await waitFor(() => expect(screen.getByText(/stale catalog/)).toBeInTheDocument());
  });

  it("formats exponent prices per million tokens and explains an expired cache", async () => {
    const stale = {
      ...model("aion-labs/aion-2-0"),
      price: {
        inputUsdPerToken: "7.90698E-7",
        outputUsdPerToken: "0.000001581396",
        requestUsd: null,
        imageUsd: null,
        webSearchUsd: null,
        internalReasoningUsd: null,
        inputCacheReadUsdPerToken: null,
        inputCacheWriteUsdPerToken: null,
        currency: "USD" as const,
        tokenUnit: "token" as const,
        requestUnit: "request" as const,
        imageUnit: "image" as const,
        observedAt: "2026-09-13T12:00:00Z",
      },
      available: false,
      availabilityReason: "cache_expired" as const,
    };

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
            models: [stale],
          },
        })}
        value="aion-labs/aion-2-0"
        onSelect={vi.fn()}
      />,
    );

    const option = screen.getByRole("option", { name: /aion-labs\/aion-2-0/ });
    expect(option).toHaveTextContent(
      "$0.790698 input · $1.581396 output / 1M tokens",
    );
    expect(option).toHaveTextContent(
      "The cached catalog expired before it could refresh.",
    );
    expect(option).not.toHaveTextContent("7.90698E-7");
    expect(option).not.toHaveTextContent("cache_expired");
  });

  it("uses endpoint credential guidance for an unavailable self-hosted row", () => {
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({
          selfHostedModels: {
            state: "runtime_default",
            choices: ["sh-12345678-local"],
            freshness: "fresh",
            models: [
              model("sh-12345678-local", {
                available: false,
                availabilityReason: "credential_unusable",
              }),
            ],
          },
        })}
        value=""
        onSelect={vi.fn()}
      />,
    );

    const option = screen.getByRole("option", { name: /sh-12345678-local/ });
    expect(option).toHaveTextContent("the stored server token was refused");
    expect(option).not.toHaveTextContent("No usable credential to list models");
  });

  it("shows an explicit catalog-unavailable state from a successful but empty live result, not \"No models match\" (ticket 169 §4)", async () => {
    const searchModels = vi.fn().mockResolvedValue({
      items: [],
      total: 0,
      limit: 20,
      offset: 0,
      providerTotal: 0,
      freshness: "unavailable",
      reason: "credential_unusable",
    });
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({
          modelCatalog: { state: "credential_derived", choices: [], freshness: "unavailable", reason: "credential_unusable" },
        })}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );

    await waitFor(() =>
      expect(
        within(screen.getByRole("listbox", { name: "aider model results" }))
          .getByRole("status"),
      ).toHaveTextContent("No usable credential to list models; add or replace one in Settings."),
    );
    expect(screen.queryByText(/No models match/)).toBeNull();
  });

  it("attributes live operator-key failures to OpenRouter instead of the harness provider", async () => {
    const searchModels = vi.fn().mockResolvedValue({
      items: [],
      total: 0,
      limit: 20,
      offset: 0,
      providerTotal: 0,
      freshness: "unavailable",
      reason: "platform_key_missing",
    });
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="claude model"
        agent={agent({
          credentialProvider: "anthropic",
          modelCatalog: {
            state: "credential_derived",
            choices: ["native/only"],
            freshness: "fresh",
            models: [
              model("native/only", {
                available: false,
                availabilityReason: "platform_key_missing",
              }),
            ],
          },
          gatewayModels: {
            state: "gateway_proven",
            choices: ["acme/one"],
            freshness: "fresh",
            models: [model("acme/one")],
          },
        })}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );

    await waitFor(() =>
      expect(
        within(screen.getByRole("listbox", { name: "claude model results" }))
          .getByRole("status"),
      ).toHaveTextContent("The operator has not added an API key for OpenRouter"),
    );
    const option = screen.getByRole("option", { name: /acme\/one/ });
    expect(option).toHaveAccessibleName(
      expect.stringContaining("OpenRouter"),
    );
    expect(option).not.toHaveAccessibleName(
      expect.stringContaining("API key for Anthropic"),
    );
    expect(screen.getByRole("option", { name: /native\/only/ })).toHaveAccessibleName(
      expect.stringContaining("API key for Anthropic"),
    );
  });

  it("disables a fresh embedded row and still shows the unavailable banner once the live check reports unavailable (PR 236, Codex P2)", async () => {
    const searchModels = vi.fn().mockResolvedValue({
      items: [],
      total: 0,
      limit: 20,
      offset: 0,
      providerTotal: 0,
      freshness: "unavailable",
      reason: "credential_unusable",
    });
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({
          modelCatalog: {
            state: "credential_derived",
            choices: ["acme/one"],
            freshness: "fresh",
            models: [model("acme/one")],
          },
        })}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );

    await waitFor(() =>
      expect(
        within(screen.getByRole("listbox", { name: "aider model results" }))
          .getByRole("status"),
      ).toHaveTextContent("No usable credential to list models; add or replace one in Settings."),
    );
    const row = screen.getByRole("option", { name: /acme\/one/ });
    expect(row).toBeVisible();
    expect(row).toBeDisabled();
  });

  it("also hides paid self-hosted rows under the free-only filter (ticket 169 §5)", async () => {
    const user = userEvent.setup();
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({
          modelCatalog: { state: "credential_derived", choices: [], freshness: "unavailable" },
          selfHostedModels: {
            state: "gateway_proven",
            choices: ["workstation/free-model", "workstation/paid-model"],
            freshness: "fresh",
            models: [
              model("workstation/free-model", { isFree: true }),
              model("workstation/paid-model", { isFree: false }),
            ],
          },
        })}
        value=""
        onSelect={vi.fn()}
      />,
    );

    expect(screen.getByRole("option", { name: /paid-model/ })).toBeInTheDocument();

    await user.click(screen.getByRole("checkbox", { name: "Free only" }));

    expect(screen.getByRole("option", { name: /free-model/ })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: /paid-model/ })).toBeNull();
  });

  it("drops an already-selected paid self-hosted model once Free only is checked (PR 236, Greptile P1)", async () => {
    const user = userEvent.setup();
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({
          modelCatalog: { state: "credential_derived", choices: [], freshness: "unavailable" },
          selfHostedModels: {
            state: "gateway_proven",
            choices: ["workstation/paid-model", "workstation/free-model"],
            freshness: "fresh",
            models: [
              model("workstation/paid-model", { isFree: false }),
              model("workstation/free-model", { isFree: true }),
            ],
          },
        })}
        value="workstation/paid-model"
        onSelect={vi.fn()}
      />,
    );

    expect(screen.getByRole("option", { name: /paid-model/ })).toBeInTheDocument();

    await user.click(screen.getByRole("checkbox", { name: "Free only" }));

    expect(screen.queryByRole("option", { name: /paid-model/ })).toBeNull();
    expect(screen.getByRole("option", { name: /free-model/ })).toBeInTheDocument();
  });

  it("drops an already-selected paid direct model once Free only is checked (PR 236, Greptile P1)", async () => {
    const user = userEvent.setup();
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({
          modelCatalog: {
            state: "credential_derived",
            choices: ["acme/paid", "acme/free"],
            freshness: "fresh",
            models: [
              model("acme/paid", { isFree: false }),
              model("acme/free", { isFree: true }),
            ],
          },
        })}
        value="acme/paid"
        onSelect={vi.fn()}
      />,
    );

    expect(screen.getByRole("option", { name: /acme\/paid/ })).toBeInTheDocument();

    await user.click(screen.getByRole("checkbox", { name: "Free only" }));

    expect(screen.queryByRole("option", { name: /acme\/paid/ })).toBeNull();
    expect(screen.getByRole("option", { name: /acme\/free/ })).toBeInTheDocument();
  });

  it("shows a self-hosted row's real route badge, since it runs through the platform gateway (PR 236, Codex P2)", () => {
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({
          modelCatalog: { state: "credential_derived", choices: [], freshness: "unavailable" },
          selfHostedModels: {
            state: "gateway_proven",
            choices: ["workstation/local-model"],
            freshness: "fresh",
            models: [model("workstation/local-model")],
          },
        })}
        value=""
        onSelect={vi.fn()}
      />,
    );

    const row = screen.getByRole("option", { name: /workstation\/local-model/ });
    expect(row).toHaveTextContent("Self-hosted");
    expect(row).toHaveAccessibleName(/Self-hosted/);
    expect(row).not.toHaveTextContent("LiteLLM");
  });

  it("hands back a live-fresh source freshness even though the embedded catalog is stale (PR 236, Greptile P1)", async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();
    const searchModels = vi.fn().mockResolvedValue({
      items: [model("acme/one")],
      total: 1,
      limit: 20,
      offset: 0,
      providerTotal: 1,
      freshness: "fresh",
    });
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({
          modelCatalog: {
            state: "credential_derived",
            choices: ["acme/one"],
            freshness: "stale",
            reason: "cache_expired",
            models: [model("acme/one")],
          },
        })}
        value=""
        onSelect={onSelect}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );

    await waitFor(() =>
      expect(screen.getByRole("option", { name: /acme\/one/ })).not.toBeDisabled(),
    );
    await user.click(screen.getByRole("option", { name: /acme\/one/ }));

    expect(onSelect).toHaveBeenCalledWith(
      expect.objectContaining({ providerModelId: "acme/one", sourceFreshness: "fresh" }),
    );
  });

  it("drops the direct badge and re-enables the row when only platform still offers it (PR 236, Codex P2)", async () => {
    const searchModels = vi.fn().mockResolvedValue({
      items: [],
      total: 0,
      limit: 20,
      offset: 0,
      providerTotal: 0,
      freshness: "unavailable",
      reason: "credential_unusable",
    });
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
        searchModels={searchModels}
        debounceMs={0}
      />,
    );

    await waitFor(() =>
      expect(
        screen.getByRole("option", { name: /acme\/shared/ }),
      ).not.toHaveTextContent("Direct OpenRouter"),
    );
    const row = screen.getByRole("option", { name: /acme\/shared/ });
    expect(row).toHaveTextContent("OpenRouter · owner's key");
    expect(row).not.toBeDisabled();
    expect(row).not.toHaveTextContent("credential_unusable");
  });

  it("keeps CheaperInference rows selectable during an independent OpenRouter outage", async () => {
    const searchModels = vi.fn().mockResolvedValue({
      items: [],
      total: 0,
      limit: 20,
      offset: 0,
      providerTotal: 0,
      freshness: "unavailable",
      reason: "provider_timeout",
    });
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="goose model"
        agent={agent({
          credentialProvider: undefined,
          modelCatalog: { state: "gateway_proven", choices: [] },
          gatewayModels: {
            state: "gateway_proven",
            choices: ["cheaperinference/gpt-4.1-nano"],
            freshness: "fresh",
            models: [
              model("cheaperinference/gpt-4.1-nano", {
                harborModelName: "openai/cheaperinference/gpt-4.1-nano",
                provider: "cheaperinference",
              }),
            ],
          },
        })}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );

    await waitFor(() =>
      expect(
        screen.getByRole("option", { name: /cheaperinference\/gpt-4\.1-nano/ }),
      ).not.toBeDisabled(),
    );
  });

  it("keeps an id-only pinned pick unselectable when the live catalog is stale (PR 236, Greptile P1)", async () => {
    const searchModels = vi.fn().mockResolvedValue({
      items: [],
      total: 0,
      limit: 20,
      offset: 0,
      providerTotal: 0,
      freshness: "stale",
      reason: "cache_expired",
    });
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
        })}
        value="acme/live-only"
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );

    await waitFor(() =>
      expect(screen.getByRole("option", { name: /acme\/live-only/ })).toBeDisabled(),
    );
  });

  it("does not let a stale live response OR-rescue a row back to selectable (PR 236, Codex P2, PRRT_kwDOT8sw5c6fmsfc)", async () => {
    const searchModels = vi.fn().mockResolvedValue({
      items: [model("acme/shared", { available: false })],
      total: 1,
      limit: 20,
      offset: 0,
      providerTotal: 1,
      freshness: "stale",
      reason: "cache_expired",
    });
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
        })}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );

    await waitFor(() =>
      expect(screen.getByRole("option", { name: /acme\/shared/ })).toBeDisabled(),
    );
  });

  it('releases "Show more" after an interrupted request settles, once a new search starts (PR 236, Codex P2)', async () => {
    let resolveShowMore: (value: OpenRouterModelSearchResult) => void = () => {};
    const searchModels = vi.fn().mockImplementation(({ q, offset }) => {
      if (offset && offset > 0) {
        return new Promise<OpenRouterModelSearchResult>((resolve) => {
          resolveShowMore = resolve;
        });
      }
      return Promise.resolve(
        !q
          ? { items: [model("acme/a"), model("acme/b")], total: 3, limit: 2, offset: 0, providerTotal: 3 }
          : { items: [model("acme/z1")], total: 2, limit: 1, offset: 0, providerTotal: 2 },
      );
    });
    const user = userEvent.setup();
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({ modelCatalog: { state: "credential_derived", choices: [], freshness: "fresh", models: [] } })}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );

    await waitFor(() => expect(screen.getByRole("button", { name: "Show more" })).toBeInTheDocument());
    await user.click(screen.getByRole("button", { name: "Show more" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "loading…" })).toBeInTheDocument());

    await user.type(screen.getByRole("combobox", { name: "aider model" }), "z");

    // The new query also has more pages -- the button must read "Show more",
    // not stay stuck disabled on "loading…" from the interrupted request.
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Show more" })).not.toBeDisabled(),
    );
    resolveShowMore({ items: [], total: 1, limit: 2, offset: 2, providerTotal: 1 });
  });

  it("keeps loaded live items and offers a retry when Show more fails (PR 236, Codex P2, PRRT_kwDOT8sw5c6fmsff)", async () => {
    const searchModels = vi.fn().mockImplementation(({ offset }) => {
      if (offset && offset > 0) return Promise.reject(new Error("network down"));
      return Promise.resolve({
        items: [model("acme/a"), model("acme/b")],
        total: 3,
        limit: 2,
        offset: 0,
        providerTotal: 3,
      });
    });
    const user = userEvent.setup();
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({ modelCatalog: { state: "credential_derived", choices: [], freshness: "fresh", models: [] } })}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );

    await waitFor(() => expect(screen.getByRole("option", { name: /acme\/a/ })).toBeInTheDocument());
    await user.click(screen.getByRole("button", { name: "Show more" }));

    // A failed page keeps loaded items and offers a retry, never falling
    // back to the embedded (empty) catalog.
    await waitFor(() => expect(screen.getByRole("status", { name: "" })).toHaveTextContent(/retry/));
    expect(screen.getByRole("option", { name: /acme\/a/ })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: /acme\/b/ })).toBeInTheDocument();
    const button = screen.getByRole("button", { name: "Show more" });
    expect(button).not.toBeDisabled();
  });

  it("marks aria-selected on the chosen model, not the keyboard-active row (PR 236, CodeRabbit minor)", async () => {
    const user = userEvent.setup();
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
        value="acme/one"
        onSelect={vi.fn()}
      />,
    );

    const chosen = screen.getByRole("option", { name: /acme\/one/ });
    const other = screen.getByRole("option", { name: /acme\/two/ });
    expect(chosen).toHaveAttribute("aria-selected", "true");
    expect(other).toHaveAttribute("aria-selected", "false");

    const input = screen.getByRole("combobox", { name: "aider model" });
    await user.click(input);
    await user.keyboard("{ArrowDown}");

    expect(input).toHaveAttribute("aria-activedescendant", "target-0-model-option-1");
    expect(chosen).toHaveAttribute("aria-selected", "true");
    expect(other).toHaveAttribute("aria-selected", "false");
  });
});

describe("source groups (principal, 2026-09-16)", () => {
  const ALIAS = "sh-0123abcd-qwen-local";
  const CREDENTIAL_ID = "9a9e3327-38ae-451e-a486-cebc7ce60ff5";
  const endpoint: ModelEndpoint = {
    id: "0123abcd-0000-4000-8000-000000000001",
    label: "studio box",
    access: "relay",
    serverKind: "unsloth_studio",
    hasUpstreamKey: true,
    anthropicDialect: true,
    status: "connected",
    createdAt: "2026-09-02T10:00:00Z",
    models: [
      {
        modelId: "qwen/qwen3.8-27b",
        displayName: "Qwen 3.8 27B",
        gatewayAlias: ALIAS,
        harborModelName: `openai/${ALIAS}`,
        supportsTools: null,
        supportsVision: null,
        supportsReasoning: null,
        contextLength: 40_553,
        loaded: true,
        modelFormat: "gguf",
        quantization: "UD-Q4_K_XL",
        declaredQuantization: null,
        quantizationSource: "probed",
        trainingContextLength: 262144,
        parameterCount: null,
        sizeBytes: null,
        parallelSlots: 1,
        speculativeDecoding: null,
        serverBuild: null,
        judgeCertified: false,
        seenAt: "2026-09-02T10:00:00Z",
        loadOptions: null,
      },
    ],
  };

  function grouped(): AgentRosterEntry {
    return agent({
      credentialProvider: undefined,
      modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh" },
      gatewayModels: {
        state: "gateway_proven",
        choices: [],
        freshness: "fresh",
        models: [model("acme/one"), model("acme/two")],
      },
      modelRoutes: [
        {
          provider: "cheaperinference",
          credentialId: CREDENTIAL_ID,
          credentialLabel: "Personal CI",
          gateway: "litellm",
          catalog: {
            state: "gateway_proven",
            choices: [],
            freshness: "fresh",
            models: [model("cheaperinference/acme/model", { displayName: "Acme via CI" })],
          },
        },
      ],
      selfHostedModels: {
        state: "gateway_proven",
        choices: [ALIAS],
        freshness: "fresh",
        models: [model(ALIAS, { harborModelName: `openai/${ALIAS}`, displayName: "Qwen local" })],
      },
    });
  }

  it("lists self-hosted servers, then the caller's keys, then provider catalogs, each under a counted heading", () => {
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={grouped()}
        endpoints={[endpoint]}
        value=""
        onSelect={vi.fn()}
      />,
    );

    expect(screen.getAllByRole("group").map((group) => group.getAttribute("aria-label"))).toEqual([
      "Unsloth Studio · studio box",
      "CheaperInference · Personal CI",
      "OpenRouter",
    ]);
    expect(within(screen.getByRole("listbox", { name: /model results/ })).getByText("Unsloth Studio · studio box · 1")).toBeInTheDocument();
    expect(within(screen.getByRole("listbox", { name: /model results/ })).getByText("CheaperInference · Personal CI · 1")).toBeInTheDocument();
    expect(within(screen.getByRole("listbox", { name: /model results/ })).getByText("OpenRouter · 2")).toBeInTheDocument();

    const options = screen.getAllByRole("option");
    expect(options.map((option) => option.textContent)).toEqual([
      expect.stringContaining(ALIAS),
      expect.stringContaining("cheaperinference/acme/model"),
      expect.stringContaining("acme/one"),
      expect.stringContaining("acme/two"),
    ]);
    expect(options[0]).toHaveTextContent("Unsloth Studio · studio box");
    expect(options[0]).toHaveAccessibleName(/Unsloth Studio · studio box/);
    expect(options[1]).toHaveTextContent("CheaperInference · Personal CI");
    expect(options[2]).toHaveTextContent("OpenRouter · owner's key");
    expect(screen.queryByText(/LiteLLM/)).toBeNull();
  });

  function groupedPicker(source: string | null, onSelect = vi.fn()) {
    const picker = (next: string | null) => (
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={grouped()}
        endpoints={[endpoint]}
        value=""
        onSelect={onSelect}
        source={next}
      />
    );
    const view = render(picker(source));
    return { ...view, show: (next: string | null) => view.rerender(picker(next)) };
  }

  it("filters the list to the source named by the route dropdown (Dave, 2026-09-16)", () => {
    const view = groupedPicker(`self-hosted:endpoint:${endpoint.id}`);
    expect(screen.getAllByRole("option")).toHaveLength(1);
    expect(screen.getByRole("option", { name: new RegExp(ALIAS) })).toBeInTheDocument();
    expect(screen.getAllByRole("group")).toHaveLength(1);

    view.show(`byok:${CREDENTIAL_ID}`);
    expect(screen.getAllByRole("option")).toHaveLength(1);
    expect(screen.getByRole("option", { name: /cheaperinference\/acme\/model/ })).toBeInTheDocument();

    view.show("provider:openrouter");
    expect(screen.getAllByRole("option").map((option) => option.textContent)).toEqual([
      expect.stringContaining("acme/one"),
      expect.stringContaining("acme/two"),
    ]);

    view.show(null);
    expect(screen.getAllByRole("option")).toHaveLength(4);
    expect(screen.queryByRole("toolbar")).toBeNull();
  });

  it("keeps the caller's own credential and the platform key as separate OpenRouter sources (Codex P1, PR 413 r4)", () => {
    const dual = agent({
      modelCatalog: {
        state: "credential_derived",
        choices: ["acme/direct-only", "acme/shared"],
        freshness: "fresh",
        models: [model("acme/direct-only"), model("acme/shared")],
      },
      gatewayModels: {
        state: "gateway_proven",
        choices: [],
        freshness: "fresh",
        models: [model("acme/shared"), model("acme/platform-only")],
      },
    });
    const picker = (source: string | null) => (
      <OpenRouterModelCombobox id="target-0-model" label="aider model" agent={dual} value="" onSelect={vi.fn()} source={source} />
    );
    const view = render(picker("direct"));
    const names = () => screen.getAllByRole("option").map((option) => option.textContent);
    expect(names()).toEqual([expect.stringContaining("acme/direct-only"), expect.stringContaining("acme/shared")]);
    expect(screen.getByRole("group", { name: "Direct OpenRouter" })).toBeInTheDocument();

    view.rerender(picker("provider:openrouter"));
    expect(names()).toEqual([expect.stringContaining("acme/shared"), expect.stringContaining("acme/platform-only")]);
    expect(screen.getByRole("group", { name: "OpenRouter" })).toBeInTheDocument();

    view.rerender(picker(null));
    expect(screen.getAllByRole("option")).toHaveLength(3);
  });

  it("shows every source when the named one is not in the catalog", () => {
    groupedPicker("provider:nowhere");
    expect(screen.getAllByRole("option")).toHaveLength(4);
  });

  it("keeps the chosen source when a search matches only another source (Codex P1, PR 413)", async () => {
    const user = userEvent.setup();
    groupedPicker(`byok:${CREDENTIAL_ID}`);
    const input = screen.getByRole("combobox", { name: "aider model" });
    await user.type(input, "acme/one");
    expect(screen.queryAllByRole("option")).toHaveLength(0);
    expect(screen.getByText(/No models match "acme\/one" in CheaperInference · Personal CI/)).toBeInTheDocument();
    await user.clear(input);
    expect(screen.getAllByRole("option")).toHaveLength(1);
    expect(screen.getByRole("option", { name: /cheaperinference\/acme\/model/ })).toBeInTheDocument();
  });

  it("hides Show more while a source other than the live catalog is chosen (Codex P2, PR 413)", async () => {
    const searchModels = vi.fn().mockResolvedValue({
      items: [model("acme/a"), model("acme/b")],
      total: 3,
      limit: 2,
      offset: 0,
      providerTotal: 3,
    });
    const picker = (source: string | null) => (
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({
          modelCatalog: { state: "credential_derived", choices: [], freshness: "fresh", models: [] },
          selfHostedModels: {
            state: "gateway_proven",
            choices: [ALIAS],
            freshness: "fresh",
            models: [model(ALIAS, { harborModelName: `openai/${ALIAS}` })],
          },
        })}
        endpoints={[endpoint]}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
        source={source}
      />
    );
    const view = render(picker(null));
    await waitFor(() => expect(screen.getByRole("button", { name: "Show more" })).toBeInTheDocument());
    view.rerender(picker(`self-hosted:endpoint:${endpoint.id}`));
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
    view.rerender(picker(null));
    expect(screen.getByRole("button", { name: "Show more" })).toBeInTheDocument();
  });

  it("reports the visible count for the chosen source and the catalog count otherwise (Codex P2, PR 413)", () => {
    const view = groupedPicker(null);
    expect(screen.getByText(/^showing 3 of 3$/)).toBeInTheDocument();
    view.show(`self-hosted:endpoint:${endpoint.id}`);
    expect(screen.getByText("showing 1 in Unsloth Studio · studio box")).toBeInTheDocument();
    view.show(null);
    expect(screen.getByText(/^showing 3 of 3$/)).toBeInTheDocument();
  });

  it("keeps an OpenRouter outage out of another source's list (Codex P2, PR 413 r3)", async () => {
    const searchModels = vi.fn().mockResolvedValue({
      items: [],
      total: 0,
      limit: 20,
      offset: 0,
      providerTotal: 0,
      freshness: "unavailable",
      reason: "provider_unavailable",
    });
    const user = userEvent.setup();
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={grouped()}
        endpoints={[endpoint]}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
        source={`byok:${CREDENTIAL_ID}`}
      />,
    );
    await waitFor(() => expect(searchModels).toHaveBeenCalled());
    const results = screen.getByRole("listbox", { name: /model results/ });
    expect(within(results).queryByRole("status")).toBeNull();
    expect(within(results).getByRole("option", { name: /cheaperinference\/acme\/model/ })).toBeEnabled();
    await user.type(screen.getByRole("combobox", { name: "aider model" }), "zzz");
    await waitFor(() =>
      expect(screen.getByText(/No models match "zzz" in CheaperInference · Personal CI/)).toBeInTheDocument(),
    );
  });

  it("keeps a failed or stale OpenRouter lookup out of another source's status line (Codex P2, PR 413 r5)", async () => {
    const searchModels = vi.fn().mockRejectedValue(new Error("boom"));
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={grouped()}
        endpoints={[endpoint]}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
        source={`byok:${CREDENTIAL_ID}`}
      />,
    );
    await waitFor(() => expect(searchModels).toHaveBeenCalled());
    await waitFor(() => expect(screen.queryByText(/searching/)).toBeNull());
    expect(screen.queryByText(/live search unavailable/)).toBeNull();

    const stale = vi.fn().mockResolvedValue({
      items: [model("acme/a")],
      total: 1,
      limit: 20,
      offset: 0,
      providerTotal: 1,
      freshness: "stale",
      reason: "cache_expired",
    });
    cleanup();
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={grouped()}
        endpoints={[endpoint]}
        value=""
        onSelect={vi.fn()}
        searchModels={stale}
        debounceMs={0}
        source={`byok:${CREDENTIAL_ID}`}
      />,
    );
    await waitFor(() => expect(stale).toHaveBeenCalled());
    await waitFor(() => expect(screen.queryByText(/searching/)).toBeNull());
    expect(screen.queryByText(/stale catalog/)).toBeNull();
  });

  it("starts from the first row again when the source changes (Codex P2, PR 413 r7)", async () => {
    const onSelect = vi.fn();
    const user = userEvent.setup();
    const view = groupedPicker(null, onSelect);
    const input = screen.getByRole("combobox", { name: "aider model" });
    await user.click(input);
    await user.keyboard("{ArrowDown}{ArrowDown}");
    expect(input).toHaveAttribute("aria-activedescendant", "target-0-model-option-2");

    view.show("provider:openrouter");
    expect(input).toHaveAttribute("aria-activedescendant", "target-0-model-option-0");
    await user.keyboard("{Enter}");
    expect(onSelect).toHaveBeenCalledWith(expect.objectContaining({ providerModelId: "acme/one" }));
  });

  it("keeps the direct source active when a live outage strips the direct route from every row (Codex P1, PR 413 r8)", async () => {
    const searchModels = vi.fn().mockResolvedValue({
      items: [],
      total: 0,
      limit: 20,
      offset: 0,
      providerTotal: 0,
      freshness: "unavailable",
      reason: "provider_unavailable",
    });
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({
          gatewayModels: { state: "gateway_proven", choices: [], freshness: "fresh", models: [model("acme/one")] },
        })}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
        source="direct"
      />,
    );
    await waitFor(() => expect(searchModels).toHaveBeenCalled());
    await waitFor(() => expect(screen.queryByText(/searching/)).toBeNull());
    // The platform copy of acme/one must not surface under the caller's own key.
    expect(screen.queryAllByRole("option")).toHaveLength(0);
    expect(screen.getByText(/showing 0 in Direct OpenRouter/)).toBeInTheDocument();
    expect(within(screen.getByRole("listbox", { name: /model results/ })).getByRole("status")).toBeInTheDocument();
  });

  it("keeps the direct source active when the native catalog itself is empty (self-review, PR 413 r9)", () => {
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({
          satisfyingCredentialId: CREDENTIAL_ID,
          satisfyingCredentialSource: "byo_api_key",
          modelCatalog: {
            state: "credential_derived",
            choices: [],
            freshness: "unavailable",
            reason: "provider_unavailable",
            models: [],
          },
          gatewayModels: { state: "gateway_proven", choices: [], freshness: "fresh", models: [model("acme/one")] },
        })}
        value=""
        onSelect={vi.fn()}
        source="direct"
      />,
    );
    // No native rows to show, but the platform copy must not fill the gap.
    expect(screen.queryAllByRole("option")).toHaveLength(0);
    expect(screen.getByText(/showing 0 in Direct OpenRouter/)).toBeInTheDocument();
  });

  it("keeps a BYOK source active when its catalog is unavailable (Codex P1, PR 413 r10)", () => {
    const base = grouped();
    const unavailable: AgentRosterEntry = {
      ...base,
      modelRoutes: [
        {
          ...base.modelRoutes![0]!,
          catalog: { state: "gateway_proven", choices: [], freshness: "unavailable", reason: "provider_unavailable", models: [] },
        },
      ],
    };
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={unavailable}
        endpoints={[endpoint]}
        value=""
        onSelect={vi.fn()}
        source={`byok:${CREDENTIAL_ID}`}
      />,
    );
    expect(screen.queryAllByRole("option")).toHaveLength(0);
    expect(screen.getByText(/showing 0 in CheaperInference · Personal CI/)).toBeInTheDocument();
  });

  it("keeps a platform provider source active when its catalog is unavailable (Codex P1, PR 413 r12)", () => {
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({
          gatewayModels: {
            state: "gateway_proven",
            choices: [],
            freshness: "unavailable",
            reason: "provider_unavailable",
            models: [
              {
                ...model("cheaperinference/gpt-4.1-nano", { available: false }),
                provider: "cheaperinference",
                harborModelName: "openai/cheaperinference/gpt-4.1-nano",
              },
            ],
          },
        })}
        value=""
        onSelect={vi.fn()}
        source="provider:cheaperinference"
      />,
    );
    expect(screen.queryAllByRole("option")).toHaveLength(0);
    expect(screen.getByText(/showing 0 in CheaperInference/)).toBeInTheDocument();
  });

  it("does not announce searching for a source the live request does not serve (Codex P2, PR 413 r12)", async () => {
    const pending = vi.fn().mockReturnValue(new Promise(() => undefined));
    const user = userEvent.setup();
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={grouped()}
        endpoints={[endpoint]}
        value=""
        onSelect={vi.fn()}
        searchModels={pending}
        debounceMs={0}
        source={`byok:${CREDENTIAL_ID}`}
      />,
    );
    await user.type(screen.getByRole("combobox", { name: "aider model" }), "acme");
    await waitFor(() => expect(pending).toHaveBeenCalled());
    expect(screen.queryByText(/searching/)).toBeNull();
  });

  it("owns the live catalog by transport, so a gateway-only agent sees the outage note under OpenRouter (Codex P2, PR 413 r12)", async () => {
    const searchModels = vi.fn().mockRejectedValue(new Error("boom"));
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="goose model"
        agent={agent({
          name: "goose",
          credentialProvider: undefined,
          modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh" },
          gatewayModels: {
            state: "gateway_proven",
            choices: [],
            freshness: "fresh",
            models: [
              model("acme/one"),
              {
                ...model("cheaperinference/gpt-4.1-nano"),
                provider: "cheaperinference",
                harborModelName: "openai/cheaperinference/gpt-4.1-nano",
              },
            ],
          },
        })}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
        source="provider:openrouter"
      />,
    );
    await waitFor(() => expect(searchModels).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByText(/live search unavailable/)).toBeInTheDocument());
  });

  it("keeps Enter inside the chosen source", async () => {
    const onSelect = vi.fn();
    const user = userEvent.setup();
    groupedPicker("provider:openrouter", onSelect);
    await user.click(screen.getByRole("combobox", { name: "aider model" }));
    await user.keyboard("{Enter}");
    expect(onSelect).toHaveBeenCalledWith(expect.objectContaining({ providerModelId: "acme/one" }));
  });

  it("keeps keyboard order aligned with the grouped rows: Enter picks the first self-hosted row", async () => {
    const onSelect = vi.fn();
    const user = userEvent.setup();
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={grouped()}
        endpoints={[endpoint]}
        value=""
        onSelect={onSelect}
      />,
    );
    const input = screen.getByRole("combobox", { name: "aider model" });
    expect(input).toHaveAttribute("aria-activedescendant", "target-0-model-option-0");
    await user.click(input);
    await user.keyboard("{ArrowDown}{ArrowUp}{Enter}");
    expect(onSelect).toHaveBeenCalledWith(expect.objectContaining({ providerModelId: ALIAS }));
  });

  it("keeps two same-labelled endpoints in two groups, keyed by endpoint id (Codex/CodeRabbit, PR 412)", () => {
    const OTHER = "sh-89abcdef-qwen-other";
    const twin: ModelEndpoint = {
      ...endpoint,
      id: "89abcdef-0000-4000-8000-000000000002",
      models: [{ ...endpoint.models[0], gatewayAlias: OTHER, harborModelName: `openai/${OTHER}` }],
    };
    const base = grouped();
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={{
          ...base,
          selfHostedModels: {
            state: "gateway_proven",
            choices: [ALIAS, OTHER],
            freshness: "fresh",
            models: [
              model(ALIAS, { harborModelName: `openai/${ALIAS}`, displayName: "Qwen local" }),
              model(OTHER, { harborModelName: `openai/${OTHER}`, displayName: "Qwen other" }),
            ],
          },
        }}
        endpoints={[endpoint, twin]}
        value=""
        onSelect={vi.fn()}
      />,
    );
    // Same label, different endpoints: the id tail keeps them apart (Codex P2, PR 413).
    const labels = screen.getAllByRole("group").map((group) => group.getAttribute("aria-label"));
    expect(labels.slice(0, 2)).toEqual([
      "Unsloth Studio · studio box · 0123abcd",
      "Unsloth Studio · studio box · 89abcdef",
    ]);
    expect(within(screen.getByRole("listbox", { name: /model results/ })).getByText("Unsloth Studio · studio box · 0123abcd · 1")).toBeInTheDocument();
    expect(within(screen.getByRole("listbox", { name: /model results/ })).getByText("Unsloth Studio · studio box · 89abcdef · 1")).toBeInTheDocument();
  });

  it("falls back to a plain Self-hosted group when the endpoint list is unknown", () => {
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={grouped()}
        value=""
        onSelect={vi.fn()}
      />,
    );
    expect(screen.getAllByRole("group")[0]).toHaveAttribute("aria-label", "Self-hosted");
    expect(within(screen.getByRole("listbox", { name: /model results/ })).getByText("Self-hosted · 1")).toBeInTheDocument();
  });

  it("groups a platform CheaperInference row by the API's provider stamp, not its Harbor adapter name (review F1)", () => {
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="goose model"
        agent={agent({
          credentialProvider: undefined,
          modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh" },
          gatewayModels: {
            state: "gateway_proven",
            choices: [],
            freshness: "fresh",
            models: [
              model("acme/one"),
              model("cheaperinference/gpt-4.1-nano", {
                harborModelName: "openai/cheaperinference/gpt-4.1-nano",
                provider: "cheaperinference",
                displayName: "GPT 4.1 Nano",
              }),
            ],
          },
        })}
        value=""
        onSelect={vi.fn()}
      />,
    );
    expect(screen.getAllByRole("group").map((group) => group.getAttribute("aria-label"))).toEqual([
      "CheaperInference",
      "OpenRouter",
    ]);
    const row = screen.getByRole("option", { name: /gpt-4\.1-nano/ });
    expect(row).toHaveTextContent("CheaperInference · owner's key");
    expect(screen.queryByText(/OpenAI/)).toBeNull();
  });

  it("files a platform row the API did not stamp under the platform key's provider (Codex P2, PR 413 r14)", () => {
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="goose model"
        agent={agent({
          credentialProvider: undefined,
          modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh" },
          gatewayModels: {
            state: "gateway_proven",
            choices: [],
            freshness: "fresh",
            models: [model("vendor/unstamped", { provider: undefined })],
          },
        })}
        value=""
        onSelect={vi.fn()}
      />,
    );
    expect(screen.getByRole("group", { name: "OpenRouter" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: /vendor\/unstamped/ })).toHaveTextContent(
      "OpenRouter",
    );
    expect(screen.queryByText(/Owner's key/)).toBeNull();
  });

  it("does not count a pinned off-query selection in the OpenRouter heading (Codex, PR 412)", async () => {
    const searchModels = vi.fn().mockResolvedValue({
      items: [model("acme/a"), model("acme/b")],
      total: 2,
      limit: 20,
      offset: 0,
      providerTotal: 2,
    });
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({
          modelCatalog: { state: "credential_derived", choices: [], freshness: "fresh", models: [] },
        })}
        value="acme/pinned"
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );
    await waitFor(() => expect(screen.getByRole("option", { name: /acme\/b/ })).toBeInTheDocument());
    expect(screen.getByRole("option", { name: /acme\/pinned/ })).toBeInTheDocument();
    expect(within(screen.getByRole("listbox", { name: /model results/ })).getByText("OpenRouter · 2 of 2")).toBeInTheDocument();
  });

  it("keeps a pinned live-search pick under OpenRouter for a gateway-only agent when the query excludes it (Codex, PR 412 r2)", async () => {
    const searchModels = vi.fn().mockImplementation(({ q }) =>
      Promise.resolve({
        items: q ? [model("acme/other")] : [model("acme/other"), model("acme/picked")],
        total: q ? 1 : 2,
        limit: 20,
        offset: 0,
        providerTotal: 2,
      }),
    );
    const user = userEvent.setup();
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="goose model"
        agent={agent({
          credentialProvider: undefined,
          modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh" },
        })}
        value="acme/picked"
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );
    await waitFor(() => expect(screen.getByRole("option", { name: /acme\/other/ })).toBeInTheDocument());
    await user.type(screen.getByRole("combobox", { name: "goose model" }), "other");
    await waitFor(() => expect(within(screen.getByRole("listbox", { name: /model results/ })).getByText("OpenRouter · 1 of 1")).toBeInTheDocument());
    const pinned = screen.getByRole("option", { name: /acme\/picked/ });
    expect(pinned).toHaveTextContent("OpenRouter · owner's key");
    expect(screen.queryByRole("group", { name: "Owner's key" })).toBeNull();
  });

  // Review finding shown invalid: this pins output the code already has, on purpose, and
  // reverting the group label to "Platform key" turns it red.
  it("files a live row with no provider and no direct route under the Owner's key group", /** A gateway-only agent's unstamped live row has no provider to name its group. */ async () => {
    const searchModels = vi.fn().mockResolvedValue({
      items: [model("acme/unstamped", { provider: undefined })],
      total: 1,
      limit: 20,
      offset: 0,
      providerTotal: 1,
    });
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="goose model"
        agent={agent({
          credentialProvider: undefined,
          modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh" },
        })}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );
    const group = await screen.findByRole("group", { name: "Owner's key" });
    expect(within(group).getByRole("option", { name: /acme\/unstamped/ })).toBeInTheDocument();
    expect(screen.queryByText(/Platform key/)).toBeNull();
  });

  it("keeps two same-labelled credentials in two contiguous groups (Codex, PR 412)", async () => {
    const first = "11111111-1111-4111-8111-111111111111";
    const second = "22222222-2222-4222-8222-222222222222";
    const route = (credentialId: string, ids: readonly string[]) => ({
      provider: "cheaperinference",
      credentialId,
      credentialLabel: "main key",
      gateway: "litellm" as const,
      catalog: {
        state: "gateway_proven" as const,
        choices: [],
        freshness: "fresh" as const,
        models: ids.map((id) => model(id, { provider: "cheaperinference" })),
      },
    });
    const user = userEvent.setup();
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="goose model"
        agent={agent({
          credentialProvider: undefined,
          modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh" },
          modelRoutes: [route(first, ["acme/a", "acme/c"]), route(second, ["acme/b"])],
        })}
        value=""
        onSelect={vi.fn()}
      />,
    );
    await user.type(screen.getByRole("combobox", { name: "goose model" }), "acme");
    const groups = screen.getAllByRole("group");
    expect(groups).toHaveLength(2);
    // Same credential label, two ids: the id tail keeps the groups distinct (PR 413).
    expect(groups.map((group) => group.getAttribute("aria-label"))).toEqual([
      "CheaperInference · main key · 11111111",
      "CheaperInference · main key · 22222222",
    ]);
    expect(
      screen.getAllByRole("option").map((option) => option.textContent?.includes("acme/a") || option.textContent?.includes("acme/c") ? "first" : "second"),
    ).toEqual(["first", "first", "second"]);
  });

  it("attaches the live total to the OpenRouter group only", async () => {
    const searchModels = vi.fn().mockResolvedValue({
      items: [model("acme/a"), model("acme/b")],
      total: 420,
      limit: 20,
      offset: 0,
      providerTotal: 420,
    });
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={agent({
          modelCatalog: { state: "credential_derived", choices: [], freshness: "fresh", models: [] },
          selfHostedModels: {
            state: "gateway_proven",
            choices: [ALIAS],
            freshness: "fresh",
            models: [model(ALIAS, { harborModelName: `openai/${ALIAS}` })],
          },
        })}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        debounceMs={0}
      />,
    );
    await waitFor(() => expect(within(screen.getByRole("listbox", { name: /model results/ })).getByText("OpenRouter · 2 of 420")).toBeInTheDocument());
    expect(within(screen.getByRole("listbox", { name: /model results/ })).getByText("Self-hosted · 1")).toBeInTheDocument();
    expect(screen.getByText(/showing 2 of 420/)).toBeInTheDocument();
  });
});

describe("search on demand (STA-866)", () => {
  /** One page of a live search answer. */
  const page = (items: ReturnType<typeof model>[], total = items.length) => ({
    items,
    total,
    limit: 20,
    offset: 0,
    providerTotal: total,
  });
  /** An embedded catalog that holds a page of a longer list. */
  const truncated = () =>
    agent({
      modelCatalog: {
        state: "credential_derived",
        choices: ["acme/one"],
        freshness: "fresh",
        models: [model("acme/one")],
        providerTotal: 300,
        truncated: true,
      },
    });
  /** Mounts the combobox with a fake search that answers `result`, or the `searchModels` given. */
  function mount(
    result: ReturnType<typeof page>,
    onDemand: boolean,
    catalogAgent = agent(),
    searchModels = vi.fn().mockResolvedValue(result),
  ) {
    vi.useFakeTimers();
    render(
      <OpenRouterModelCombobox
        id="target-0-model"
        label="aider model"
        agent={catalogAgent}
        value=""
        onSelect={vi.fn()}
        searchModels={searchModels}
        searchOnDemand={onDemand}
        debounceMs={0}
      />,
    );
    return searchModels;
  }
  /** Lets the debounce and any pending search answer. */
  const settle = () => act(async () => { await vi.advanceTimersByTimeAsync(1000); });

  it("sends no search on mount and shows the embedded list", async () => {
    const searchModels = mount(page([]), true);
    await settle();

    expect(searchModels).not.toHaveBeenCalled();
    expect(screen.getByRole("option", { name: /acme\/one/ })).toBeInTheDocument();
    expect(screen.queryByText(/searching…/)).toBeNull();
  });

  it("searches once the viewer types", async () => {
    const searchModels = mount(page([]), true);
    await settle();

    fireEvent.change(screen.getByRole("combobox", { name: "aider model" }), { target: { value: "ling" } });
    await settle();

    expect(searchModels).toHaveBeenCalledTimes(1);
    expect(searchModels).toHaveBeenCalledWith({ q: "ling", freeOnly: false, limit: 20, offset: 0 }, expect.anything());
  });

  it("searches once Free only is checked", async () => {
    const searchModels = mount(page([]), true);
    await settle();

    fireEvent.click(screen.getByRole("checkbox", { name: "Free only" }));
    await settle();

    expect(searchModels).toHaveBeenCalledTimes(1);
    expect(searchModels).toHaveBeenCalledWith({ q: undefined, freeOnly: true, limit: 20, offset: 0 }, expect.anything());
  });

  it("offers Show more over a truncated catalog and runs the first page when pressed", async () => {
    const searchModels = mount(page([model("acme/live")], 300), true, truncated());
    await settle();
    expect(searchModels).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Show more" }));
    await settle();

    expect(searchModels).toHaveBeenCalledTimes(1);
    expect(searchModels).toHaveBeenCalledWith({ q: undefined, freeOnly: false, limit: 20, offset: 0 }, expect.anything());
    expect(screen.getByRole("option", { name: /acme\/live/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Show more" })).toBeInTheDocument();
  });

  it("asks the next offset when Show more is pressed again after the first page", async () => {
    /** One full page of live models numbered from `from`. */
    const live = (from: number) => Array.from({ length: 20 }, (_, at) => model(`acme/live${from + at}`));
    const searchModels = vi.fn().mockResolvedValueOnce(page(live(0), 300)).mockResolvedValueOnce(page(live(20), 300));
    mount(page([]), true, truncated(), searchModels);
    await settle();

    fireEvent.click(screen.getByRole("button", { name: "Show more" }));
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Show more" }));
    await settle();

    expect(searchModels.mock.calls.map(([query]) => query.offset)).toEqual([0, 20]);
  });

  it("offers Show more again when the first search fails, and asks again when pressed", async () => {
    const searchModels = vi
      .fn()
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValueOnce(page([model("acme/live")], 300));
    mount(page([]), true, truncated(), searchModels);
    await settle();

    fireEvent.click(screen.getByRole("button", { name: "Show more" }));
    await settle();
    expect(searchModels).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Show more" }));
    await settle();

    expect(searchModels).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("option", { name: /acme\/live/ })).toBeInTheDocument();
  });

  it("offers no Show more over a whole catalog", async () => {
    mount(page([]), true);
    await settle();

    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
  });

  it("still searches on mount when not asked to wait", async () => {
    const searchModels = mount(page([]), false);
    await settle();

    expect(searchModels).toHaveBeenCalledTimes(1);
    expect(searchModels).toHaveBeenCalledWith({ q: undefined, freeOnly: false, limit: 20, offset: 0 }, expect.anything());
  });
});

describe("the model list by keyboard", () => {
  const ids = ["acme/one", "acme/two", "acme/three"];

  /** The picker holding the pick it reports, as a card does, with a button to Tab on to. */
  function Card({ onSelect = () => undefined, stale = false }: { onSelect?: (id: string) => void; stale?: boolean }) {
    const [value, setValue] = useState("");
    return (
      <>
        <OpenRouterModelCombobox
          id="target-0-model"
          label="aider model"
          agent={agent(stale
            // A stale gateway list still offers its rows, while `AgentSelector` disables the search box for it.
            ? {
                modelCatalog: { state: "credential_derived", choices: [], freshness: "stale", models: [] },
                gatewayModels: { state: "gateway_proven", choices: ids, freshness: "stale", models: ids.map((id) => model(id)) },
              }
            : { modelCatalog: { state: "credential_derived", choices: ids, freshness: "fresh", models: ids.map((id) => model(id)) } })}
          value={value}
          disabled={stale}
          onSelect={(option) => {
            setValue(option.providerModelId);
            onSelect(option.providerModelId);
          }}
        />
        <button type="button">after the list</button>
      </>
    );
  }

  /** The list's search box. */
  const box = () => screen.getByRole("combobox", { name: "aider model" });
  /** The row of model `id`. */
  const row = (id: string) => screen.getByRole("option", { name: new RegExp(id) });
  /** The row a screen reader announces while the focus stays in the search box. */
  const announced = () => document.getElementById(box().getAttribute("aria-activedescendant") ?? "");

  afterEach(() => {
    Reflect.deleteProperty(Element.prototype, "scrollIntoView");
  });

  it("holds no tab stop on a model row", async () => {
    const user = userEvent.setup();
    render(<Card />);
    const after = screen.getByRole("button", { name: "after the list" });
    await user.click(box());
    const stops: (Element | null)[] = [];
    while (document.activeElement !== after && stops.length < 8) {
      await user.tab();
      stops.push(document.activeElement);
    }
    expect(stops.at(-1)).toBe(after);
    expect(stops.filter((stop) => stop?.getAttribute("role") === "option")).toEqual([]);
  });

  it("leaves the rows of a list with a disabled search box within reach of Tab", async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();
    render(<Card stale onSelect={onSelect} />);
    expect(box()).toBeDisabled();
    await user.tab();
    expect(row("acme/one")).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(onSelect).toHaveBeenCalledExactlyOnceWith("acme/one");
  });

  it("moves with the arrows, scrolls to and announces the row, and takes it with Enter", async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();
    // jsdom has no layout, so it has no scrollIntoView of its own.
    Element.prototype.scrollIntoView = vi.fn();
    render(<Card onSelect={onSelect} />);
    await user.click(box());

    await user.keyboard("{ArrowDown}{ArrowDown}");
    expect(announced()).toBe(row("acme/three"));
    await user.keyboard("{ArrowUp}");
    expect(announced()).toBe(row("acme/two"));
    expect(vi.mocked(Element.prototype.scrollIntoView).mock.contexts).toEqual([row("acme/two"), row("acme/three"), row("acme/two")]);
    expect(Element.prototype.scrollIntoView).toHaveBeenLastCalledWith({ block: "nearest" });

    await user.keyboard("{Enter}");
    expect(onSelect).toHaveBeenCalledExactlyOnceWith("acme/two");
    expect(box()).toHaveFocus();
  });

  it("clears a typed search with Escape and keeps the focus in the search box", async () => {
    const user = userEvent.setup();
    render(<Card />);
    await user.type(box(), "two");
    expect(screen.getAllByRole("option")).toHaveLength(1);
    await user.keyboard("{Escape}");
    expect(box()).toHaveValue("");
    expect(screen.getAllByRole("option")).toHaveLength(3);
    expect(box()).toHaveFocus();
  });

  it("puts the focus back in the search box after a row is clicked", async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();
    render(<Card onSelect={onSelect} />);
    await user.click(row("acme/three"));
    expect(onSelect).toHaveBeenCalledExactlyOnceWith("acme/three");
    expect(box()).toHaveFocus();
  });

  it("hides Free only on routes with no free models and resets it on route switch", async () => {
    const user = userEvent.setup();
    const paidDirect = model("claude-opus-5-5", { displayName: "Claude Opus 5.5", isFree: false });
    const freeKeyModel = model("vendor/free", { displayName: "Vendor Free", isFree: true });
    const paidKeyModel = model("vendor/paid", { displayName: "Vendor Paid", isFree: false });
    const keyId = "11111111-1111-4111-8111-111111111111";
    const row = agent({
      credentialProvider: "anthropic",
      satisfyingCredentialId: "22222222-2222-4222-8222-222222222222",
      modelCatalog: { state: "credential_derived", choices: [paidDirect.providerModelId], freshness: "fresh", models: [paidDirect] },
      modelRoutes: [{
        provider: "openrouter",
        credentialId: keyId,
        credentialLabel: "OR key",
        gateway: "litellm",
        catalog: { state: "gateway_proven", choices: [freeKeyModel.providerModelId, paidKeyModel.providerModelId], freshness: "fresh", models: [freeKeyModel, paidKeyModel] },
      }],
    });
    const view = render(
      <OpenRouterModelCombobox id="free-toggle" label="claude model" agent={row} value="" source="direct" onSelect={vi.fn()} />,
    );
    expect(screen.queryByRole("checkbox", { name: "Free only" })).not.toBeInTheDocument();
    expect(screen.getByRole("option", { name: /Claude Opus 5\.5/ })).toBeInTheDocument();

    // Switch to the OpenRouter BYOK route that has a free model -> Free only appears.
    view.rerender(
      <OpenRouterModelCombobox id="free-toggle" label="claude model" agent={row} value="" source={`byok:${keyId}`} onSelect={vi.fn()} />,
    );
    const toggle = screen.getByRole("checkbox", { name: "Free only" });
    await user.click(toggle);
    expect(toggle).toBeChecked();
    expect(screen.getByRole("option", { name: /Vendor Free/ })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: /Vendor Paid/ })).not.toBeInTheDocument();

    // Switch back to direct Anthropic (no free models) -> Free only hides AND resets so paid direct model stays visible.
    view.rerender(
      <OpenRouterModelCombobox id="free-toggle" label="claude model" agent={row} value="" source="direct" onSelect={vi.fn()} />,
    );
    expect(screen.queryByRole("checkbox", { name: "Free only" })).not.toBeInTheDocument();
    expect(screen.getByRole("option", { name: /Claude Opus 5\.5/ })).toBeInTheDocument();

    // Switching back to the BYOK route shows Free only unchecked (reset).
    view.rerender(
      <OpenRouterModelCombobox id="free-toggle" label="claude model" agent={row} value="" source={`byok:${keyId}`} onSelect={vi.fn()} />,
    );
    expect(screen.getByRole("checkbox", { name: "Free only" })).not.toBeChecked();
    expect(screen.getByRole("option", { name: /Vendor Paid/ })).toBeInTheDocument();
  });

  it("preserves Free only across a transient catalog outage on the same source without hiding paid-only refreshes", async () => {
    const user = userEvent.setup();
    const freeKeyModel = model("vendor/free", { displayName: "Vendor Free", isFree: true });
    const paidKeyModel = model("vendor/paid", { displayName: "Vendor Paid", isFree: false });
    const keyId = "11111111-1111-4111-8111-111111111111";
    const makeRow = (freshness: "fresh" | "unavailable", models: typeof freeKeyModel[]) =>
      agent({
        credentialProvider: "anthropic",
        satisfyingCredentialId: "22222222-2222-4222-8222-222222222222",
        modelRoutes: [{
          provider: "openrouter",
          credentialId: keyId,
          credentialLabel: "OR key",
          gateway: "litellm",
          catalog: {
            state: "gateway_proven",
            choices: models.map((m) => m.providerModelId),
            freshness,
            ...(freshness === "unavailable" ? { reason: "provider_unavailable" } : {}),
            models,
          },
        }],
      });
    const freshRow = makeRow("fresh", [freeKeyModel, paidKeyModel]);
    const view = render(
      <OpenRouterModelCombobox id="free-outage" label="claude model" agent={freshRow} value="" source={`byok:${keyId}`} onSelect={vi.fn()} />,
    );
    const toggle = screen.getByRole("checkbox", { name: "Free only" });
    await user.click(toggle);
    expect(toggle).toBeChecked();
    expect(screen.getByRole("option", { name: /Vendor Free/ })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: /Vendor Paid/ })).not.toBeInTheDocument();

    // Transient catalog outage on the same source hides the checkbox temporarily.
    view.rerender(
      <OpenRouterModelCombobox id="free-outage" label="claude model" agent={makeRow("unavailable", [])} value="" source={`byok:${keyId}`} onSelect={vi.fn()} />,
    );
    expect(screen.queryByRole("checkbox", { name: "Free only" })).not.toBeInTheDocument();

    // If the same source refreshes with paid-only rows, the hidden filter must not hide paid rows.
    view.rerender(
      <OpenRouterModelCombobox id="free-outage" label="claude model" agent={makeRow("fresh", [paidKeyModel])} value="" source={`byok:${keyId}`} onSelect={vi.fn()} />,
    );
    expect(screen.queryByRole("checkbox", { name: "Free only" })).not.toBeInTheDocument();
    expect(screen.getByRole("option", { name: /Vendor Paid/ })).toBeInTheDocument();

    // When free models return on the same source, the user's Free only filter is still active.
    view.rerender(
      <OpenRouterModelCombobox id="free-outage" label="claude model" agent={freshRow} value="" source={`byok:${keyId}`} onSelect={vi.fn()} />,
    );
    expect(screen.getByRole("checkbox", { name: "Free only" })).toBeChecked();
    expect(screen.getByRole("option", { name: /Vendor Free/ })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: /Vendor Paid/ })).not.toBeInTheDocument();
  });
});
