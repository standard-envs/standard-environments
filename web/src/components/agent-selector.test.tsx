import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("@/data/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/data/client")>();
  return { ...actual, fetchOpenRouterModelSearch: vi.fn(actual.fetchOpenRouterModelSearch) };
});
import { ApiRequestError, fetchOpenRouterModelSearch, type CredentialModelListing } from "@/data/client";


afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

import { runTargetRefusal, selectAvailableTargets } from "@/components/run-setup";
import type {
  AgentCatalogModel,
  AgentRosterEntry,
  Credential,
  ModelEndpoint,
  RunTargetSelection,
  StudioLoadOptions,
} from "@/contracts";

import { AgentSelector } from "./agent-selector";
import {
  CREDENTIAL_ID,
  OTHER_CREDENTIAL_ID,
  model,
  nativeRouteFixtures,
  openRouterAgent,
  selectorRoster,
} from "./agent-selector.test-support";
import { modelsFrom, verdictOf } from "@/data/roster.test-support";
import { LISTING_DEADLINE_MS, cardRowKey } from "@/lib/harness-versions";
import { rosterWithListings } from "@/lib/harness-routing";
import { emitChange, FakeSource, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";

const NO_ROWS: ReadonlyMap<string, AgentRosterEntry> = new Map();

function runtimeDefaultAgent(name: string): AgentRosterEntry {
  return {
    name,
    state: "available",
    credentialProvider: "openrouter",
    credentialKinds: ["api_key"],
    satisfyingCredentialId: CREDENTIAL_ID,
    satisfyingCredentialSource: "byo_api_key",
    routing: {
      classification: "shared-routing",
      acceptedProviders: ["openrouter"],
      modelNameSeparator: "/",
      credentialChannel: "model_connection",
      sourceSha256: "fixture-proof",
      evidenceFreshness: "fresh",
    },
    modelCatalog: { state: "runtime_default", choices: [] },
  };
}

function enabledHarnessOptions(): string[] {
  return within(screen.getByRole("combobox", { name: "Harness" }))
    .getAllByRole("option")
    .filter(
      (option): option is HTMLOptionElement =>
        option instanceof HTMLOptionElement &&
        option.value !== "" &&
        !option.disabled,
    )
    .map((option) => option.value);
}

const initialTarget: RunTargetSelection = {
  harness: "aider",
  providerModelId: "vendor/free",
  credentialId: CREDENTIAL_ID,
  credentialSource: "byo_api_key",
};

function renderSelector(
  agents: readonly AgentRosterEntry[],
  targets: readonly RunTargetSelection[] = [initialTarget],
  onTargetsChange = vi.fn(),
  devUserId?: string,
  maxTargets?: number,
) {
  return {
    onTargetsChange,
    ...render(
      <AgentSelector
        {...selectorRoster(agents)}
        targets={targets}
        onTargetsChange={onTargetsChange}
        devUserId={devUserId}
        maxTargets={maxTargets}
      />,
    ),
  };
}

describe("AgentSelector", () => {
  it("puts a CheaperInference key on the target when its route is chosen, then keeps it on a row click", async () => {
    const providerModelId = "cheaperinference/acme/model";
    const upstream = model(providerModelId);
    const onTargetsChange = vi.fn();
    const routed: AgentRosterEntry = {
      ...openRouterAgent("goose", []),
      credentialProvider: undefined,
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      modelCatalog: { state: "gateway_proven", choices: [] },
      gatewayModels: {
        state: "gateway_proven",
        choices: [],
        freshness: "fresh",
        models: [upstream],
      },
      modelRoutes: [
        {
          provider: "cheaperinference",
          credentialId: OTHER_CREDENTIAL_ID,
          gateway: "litellm",
          catalog: {
            state: "gateway_proven",
            choices: [],
            freshness: "fresh",
            models: [upstream],
          },
        },
      ],
    };
    const view = renderSelector(
      [routed],
      [{ harness: "goose", providerModelId, gateway: "litellm" }],
      onTargetsChange,
    );
    const route = screen.getByRole("combobox", { name: "goose route" });
    expect(
      within(route).getByRole("option", { name: "CheaperInference" }),
    ).toBeVisible();
    expect(
      screen.queryByRole("option", { name: /Acme.*Your API key/i }),
    ).toBeNull();

    await userEvent.selectOptions(route, `byok:${OTHER_CREDENTIAL_ID}`);
    const byokTarget = {
      harness: "goose",
      providerModelId,
      gateway: "litellm" as const,
      credentialId: OTHER_CREDENTIAL_ID,
      credentialSource: "byo_api_key" as const,
    };
    expect(onTargetsChange).toHaveBeenLastCalledWith([byokTarget], [0]);

    view.rerender(
      <AgentSelector
        {...selectorRoster([routed])}
        targets={[byokTarget]}
        onTargetsChange={onTargetsChange}
      />,
    );
    await userEvent.click(
      screen.getByRole("option", { name: /Acme.*Your API key/i }),
    );

    expect(onTargetsChange).toHaveBeenLastCalledWith([
      {
        harness: "goose",
        providerModelId,
        gateway: "litellm",
        credentialId: OTHER_CREDENTIAL_ID,
        credentialSource: "byo_api_key",
        modelFreshness: "fresh",
      },
    ]);
  });

  /** A row whose only models are an own-key route's (no native credential, no platform
   *  catalog): a plugin pick of a graph harness, or a trial row for a key-only account. */
  it("lists an own-key route's models on a row with no catalog of its own", () => {
    const upstream = model("deepseek/deepseek-chat");
    const keyOnly: AgentRosterEntry = {
      ...openRouterAgent("goose", []),
      credentialProvider: "anthropic",
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      credentialChoices: [],
      modelCatalog: { state: "credential_derived", choices: [] },
      gatewayModels: undefined,
      modelRoutes: [
        {
          provider: "deepseek",
          credentialId: OTHER_CREDENTIAL_ID,
          gateway: "litellm",
          catalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [upstream] },
        },
      ],
    };
    renderSelector(
      [keyOnly],
      [
        {
          harness: "goose",
          providerModelId: upstream.providerModelId,
          gateway: "litellm",
          credentialId: OTHER_CREDENTIAL_ID,
          credentialSource: "byo_api_key",
        },
      ],
    );
    expect(screen.getByRole("combobox", { name: "goose route" })).toHaveValue(
      `byok:${OTHER_CREDENTIAL_ID}`,
    );
    expect(screen.getByRole("option", { name: /deepseek-chat/i, selected: true })).toBeVisible();
  });

  /** The same row with a native sign-in beside the own key (Codex, PR 1803): picking
   *  the own-key route must list that key's models, not an empty native select. */
  it("lists an own-key route's models on a row that also has a native credential", () => {
    const upstream = model("deepseek/deepseek-chat");
    const native = model("claude-native");
    const mixed: AgentRosterEntry = {
      ...openRouterAgent("goose", []),
      credentialProvider: "anthropic",
      satisfyingCredentialId: CREDENTIAL_ID,
      satisfyingCredentialSource: "byo_oauth",
      modelCatalog: {
        state: "credential_derived",
        choices: [native.providerModelId],
        freshness: "fresh",
        models: [native],
      },
      gatewayModels: undefined,
      modelRoutes: [
        {
          provider: "deepseek",
          credentialId: OTHER_CREDENTIAL_ID,
          gateway: "litellm",
          catalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [upstream] },
        },
      ],
    };
    renderSelector(
      [mixed],
      [
        {
          harness: "goose",
          providerModelId: upstream.providerModelId,
          gateway: "litellm",
          credentialId: OTHER_CREDENTIAL_ID,
          credentialSource: "byo_api_key",
        },
      ],
    );
    expect(screen.getByRole("combobox", { name: "goose route" })).toHaveValue(
      `byok:${OTHER_CREDENTIAL_ID}`,
    );
    expect(screen.getByRole("option", { name: /deepseek-chat/i, selected: true })).toBeVisible();
    expect(screen.queryByRole("option", { name: /claude-native/i })).toBeNull();
  });

  it("offers an own-key route model's tiers when the gateway page does not list it", () => {
    // An own-key listing can hold a model the cut-short gateway page lacks.
    const providerModelId = "openrouter/deepseek/deepseek-v4.1-flash-1017";
    const listed = {
      ...model("deepseek/deepseek-v4.1-flash-1017"),
      providerModelId,
      harborModelName: providerModelId,
      efforts: ["high", "low", "none"],
      defaultEffort: "high",
    };
    const claude: AgentRosterEntry = {
      ...openRouterAgent("claude-code", []),
      credentialProvider: "anthropic",
      credentialKinds: ["oauth_subscription"],
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      launchOptions: [
        {
          name: "reasoning_effort",
          kind: "enum",
          choices: ["low", "medium", "high", "xhigh", "max"],
          source: "cli_flag",
          required: true,
          gatewayProviders: ["openrouter"],
        },
      ],
      gatewayModels: {
        state: "gateway_proven",
        choices: [],
        freshness: "fresh",
        models: [model("vendor/gw")],
        providerTotal: 739,
        truncated: true,
      },
      modelRoutes: [
        {
          provider: "openrouter",
          credentialId: OTHER_CREDENTIAL_ID,
          gateway: "litellm",
          catalog: { state: "gateway_proven", choices: [providerModelId], freshness: "fresh", models: [listed] },
        },
      ],
    };
    renderSelector([claude], [
      {
        harness: "claude-code",
        providerModelId,
        gateway: "litellm",
        credentialId: OTHER_CREDENTIAL_ID,
        credentialSource: "byo_api_key",
      },
    ]);

    const select = screen.getByRole("combobox", { name: "claude-code reasoning effort" });
    expect(within(select).getAllByRole("option").map((option) => option.textContent)).toEqual([
      "select reasoning effort",
      "high",
      "low",
    ]);
  });

  it("scopes the expired-catalog note to the active route when the same model id is priced under both (ticket 424)", async () => {
    const providerModelId = "cheaperinference/acme/model";
    const upstream = model(providerModelId);
    const routed: AgentRosterEntry = {
      ...openRouterAgent("goose", []),
      credentialProvider: undefined,
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      // The platform route's 24-hour price snapshot is expired (ticket 420);
      // the model itself stays selectable, only the catalog note is stale.
      modelCatalog: {
        state: "gateway_proven",
        choices: [],
        freshness: "stale",
        reason: "cache_expired",
        models: [upstream],
      },
      gatewayModels: {
        state: "gateway_proven",
        choices: [],
        freshness: "stale",
        reason: "cache_expired",
        models: [upstream],
      },
      modelRoutes: [
        {
          provider: "cheaperinference",
          credentialId: OTHER_CREDENTIAL_ID,
          gateway: "litellm",
          catalog: {
            state: "gateway_proven",
            choices: [],
            freshness: "fresh",
            models: [upstream],
          },
        },
      ],
    };
    const ownerKeysTarget: RunTargetSelection = {
      harness: "goose",
      providerModelId,
      gateway: "litellm",
    };
    const view = renderSelector([routed], [ownerKeysTarget]);

    expect(screen.getByRole("status", { name: "" })).toHaveTextContent(
      "The cached catalog expired before it could refresh.",
    );

    const route = screen.getByRole("combobox", { name: "goose route" });
    await userEvent.selectOptions(route, `byok:${OTHER_CREDENTIAL_ID}`);
    const byokTarget: RunTargetSelection = {
      harness: "goose",
      providerModelId,
      gateway: "litellm",
      credentialId: OTHER_CREDENTIAL_ID,
      credentialSource: "byo_api_key",
    };
    view.rerender(
      <AgentSelector {...selectorRoster([routed])} targets={[byokTarget]} onTargetsChange={vi.fn()} />,
    );

    expect(screen.queryByRole("status", { name: "" })).toBeNull();
  });

  it("fetches a BYOK credential's listing once for every target that can route through it (ticket 424, Codex r1)", async () => {
    const providerModelId = "cheaperinference/acme-model";
    const routed: AgentRosterEntry = {
      ...openRouterAgent("goose", []),
      credentialProvider: undefined,
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] },
      modelRoutes: [
        {
          provider: "cheaperinference",
          credentialId: OTHER_CREDENTIAL_ID,
          credentialLabel: "Personal CI",
          gateway: "litellm",
          catalog: { state: "gateway_proven", choices: [providerModelId], freshness: "fresh" },
        },
      ],
    };
    const byokTarget: RunTargetSelection = {
      harness: "goose",
      providerModelId,
      gateway: "litellm",
      credentialId: OTHER_CREDENTIAL_ID,
      credentialSource: "byo_api_key",
    };
    // Production shape: the listing's bare provider id beside the Harbor
    // name the roster's `choices` carry (ticket 424).
    const loadCredentialModels = vi.fn().mockResolvedValue({
      items: [
        {
          ...model("acme-model"),
          harborModelName: providerModelId,
          provider: "cheaperinference",
          displayName: "Acme Model",
        },
      ],
      total: 1,
      freshness: "fresh",
    });

    render(
      <AgentSelector
        {...selectorRoster([routed])}
        targets={[byokTarget, byokTarget]}
        onTargetsChange={vi.fn()}
        loadCredentialModels={loadCredentialModels}
      />,
    );

    await waitFor(() =>
      expect(screen.getAllByRole("option", { name: /Acme Model.*Personal CI/ })).toHaveLength(2),
    );
    expect(loadCredentialModels).toHaveBeenCalledTimes(1);
    expect(loadCredentialModels).toHaveBeenCalledWith(OTHER_CREDENTIAL_ID, expect.anything());
  });

  it.each(["anthropic", "cheaperinference", "deepseek", "google", "openai"] as const)(
    "shows a failed %s key with its reason and no selectable models",
    async (provider) => {
      const routed: AgentRosterEntry = {
        ...openRouterAgent("goose", []),
        credentialProvider: undefined,
        satisfyingCredentialId: undefined,
        satisfyingCredentialSource: undefined,
        modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] },
        gatewayModels: { state: "gateway_proven", choices: ["openrouter/vendor/model"], freshness: "fresh" },
        modelRoutes: [{
          provider,
          credentialId: OTHER_CREDENTIAL_ID,
          credentialLabel: "Personal key",
          gateway: "litellm",
          catalog: { state: "gateway_proven", choices: [], freshness: "unavailable", reason: "provider_unavailable" },
        }],
      };
      renderSelector([routed], [{ harness: "goose", providerModelId: "openrouter/vendor/model", gateway: "litellm" }]);
      const route = screen.getByRole("combobox", { name: "goose route" });
      expect(within(route).getByRole("option", { name: /Personal key/ })).toBeDisabled();
      const status = screen.getByText(/Personal key: The provider is unavailable/);
      expect(status).toHaveAttribute("role", "status");
      expect(status).toHaveClass("text-err");
      const settings = within(status).getByRole("link", { name: "Refresh models in Settings" });
      expect(settings).toHaveAttribute("href", "/settings?section=credentials");
      expect(settings).toHaveClass("border", "bg-accent");
    },
  );

  it("disables a BYOK route and reports it to the launch gate once its listing says unavailable (Codex r2)", async () => {
    const providerModelId = "cheaperinference/acme-model";
    const routed: AgentRosterEntry = {
      ...openRouterAgent("goose", []),
      credentialProvider: undefined,
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] },
      modelRoutes: [
        {
          provider: "cheaperinference",
          credentialId: OTHER_CREDENTIAL_ID,
          credentialLabel: "Personal CI",
          gateway: "litellm",
          catalog: { state: "gateway_proven", choices: [providerModelId], freshness: "fresh" },
        },
      ],
    };
    const byokTarget: RunTargetSelection = {
      harness: "goose",
      providerModelId,
      gateway: "litellm",
      credentialId: OTHER_CREDENTIAL_ID,
      credentialSource: "byo_api_key",
    };
    const unavailable = {
      items: [],
      total: 0,
      freshness: "unavailable" as const,
      reason: "credential_unusable" as const,
    };
    const onCredentialListingsChange = vi.fn();

    render(
      <AgentSelector
        {...selectorRoster([routed])}
        targets={[byokTarget]}
        onTargetsChange={vi.fn()}
        loadCredentialModels={vi.fn().mockResolvedValue(unavailable)}
        onCredentialListingsChange={onCredentialListingsChange}
      />,
    );

    await waitFor(() => {
      const unavailableRoute = within(
        screen.getByRole("combobox", { name: "goose route" }),
      ).getByRole("option", { name: /Personal CI.*No usable credential to list models/ });
      expect(unavailableRoute).toBeVisible();
      expect(unavailableRoute).toBeDisabled();
    });
    await waitFor(() => {
      const reported = onCredentialListingsChange.mock.calls.at(-1)?.[0] as Map<string, unknown>;
      expect(reported.get(OTHER_CREDENTIAL_ID)).toEqual(unavailable);
    });
  });

  it("asks again for a transient unavailable listing after a live change (Codex r2)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    installFakeEventSource();
    const { Wrapper } = liveWrapper();
    try {
      const providerModelId = "cheaperinference/acme-model";
      const routed: AgentRosterEntry = {
        ...openRouterAgent("goose", []),
        credentialProvider: undefined,
        satisfyingCredentialId: undefined,
        satisfyingCredentialSource: undefined,
        modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] },
        modelRoutes: [
          {
            provider: "cheaperinference",
            credentialId: OTHER_CREDENTIAL_ID,
            credentialLabel: "Personal CI",
            gateway: "litellm",
            catalog: { state: "gateway_proven", choices: [providerModelId], freshness: "fresh" },
          },
        ],
      };
      const byokTarget: RunTargetSelection = {
        harness: "goose",
        providerModelId,
        gateway: "litellm",
        credentialId: OTHER_CREDENTIAL_ID,
        credentialSource: "byo_api_key",
      };
      const loadCredentialModels = vi
        .fn()
        .mockResolvedValueOnce({
          items: [],
          total: 0,
          freshness: "unavailable",
          reason: "provider_timeout",
        })
        .mockResolvedValue({
          items: [
            {
              ...model("acme-model"),
              harborModelName: providerModelId,
              provider: "cheaperinference",
              displayName: "Acme Model",
            },
          ],
          total: 1,
          freshness: "fresh",
        });

      render(
        <Wrapper>
          <AgentSelector
            {...selectorRoster([routed])}
            targets={[byokTarget]}
            onTargetsChange={vi.fn()}
            devUserId="dev-contributor"
            loadCredentialModels={loadCredentialModels}
          />
        </Wrapper>,
      );

      await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(1));
      await waitFor(() =>
        expect(screen.queryByRole("option", { name: /acme-model/ })).toBeNull(),
      );
      await act(async () => markReady());
      await act(async () => {
        await vi.advanceTimersByTimeAsync(15_000);
      });
      expect(loadCredentialModels).toHaveBeenCalledTimes(1);
      await act(async () => emitChange(["listings:dev-contributor"]));
      await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(2));
      await waitFor(() =>
        expect(screen.getByRole("option", { name: /Acme Model.*Personal CI/ })).toBeInTheDocument(),
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it("asks again after an invalid provider response on a live change (Codex r7)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    installFakeEventSource();
    const { Wrapper } = liveWrapper();
    try {
      const providerModelId = "cheaperinference/acme-model";
      const routed: AgentRosterEntry = {
        ...openRouterAgent("goose", []),
        credentialProvider: undefined,
        satisfyingCredentialId: undefined,
        satisfyingCredentialSource: undefined,
        modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] },
        modelRoutes: [
          {
            provider: "cheaperinference",
            credentialId: OTHER_CREDENTIAL_ID,
            credentialLabel: "Personal CI",
            gateway: "litellm",
            catalog: { state: "gateway_proven", choices: [providerModelId], freshness: "fresh" },
          },
        ],
      };
      const byokTarget: RunTargetSelection = {
        harness: "goose",
        providerModelId,
        gateway: "litellm",
        credentialId: OTHER_CREDENTIAL_ID,
        credentialSource: "byo_api_key",
      };
      const loadCredentialModels = vi
        .fn()
        .mockResolvedValueOnce({
          items: [],
          total: 0,
          freshness: "unavailable",
          reason: "invalid_response",
        })
        .mockResolvedValue({
          items: [
            {
              ...model("acme-model"),
              harborModelName: providerModelId,
              provider: "cheaperinference",
              displayName: "Acme Model",
            },
          ],
          total: 1,
          freshness: "fresh",
        });

      render(
        <Wrapper>
          <AgentSelector
            {...selectorRoster([routed])}
            targets={[byokTarget]}
            onTargetsChange={vi.fn()}
            devUserId="dev-contributor"
            loadCredentialModels={loadCredentialModels}
          />
        </Wrapper>,
      );

      await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(1));
      await act(async () => markReady());
      await act(async () => {
        await vi.advanceTimersByTimeAsync(15_000);
      });
      expect(loadCredentialModels).toHaveBeenCalledTimes(1);
      await act(async () => emitChange(["listings:dev-contributor"]));
      await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(2));
      await waitFor(() =>
        expect(screen.getByRole("option", { name: /Acme Model.*Personal CI/ })).toBeInTheDocument(),
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it("publishes each credential's listing as it settles instead of behind the slowest one (Codex r7)", async () => {
    const providerModelId = "cheaperinference/acme-model";
    const route = {
      provider: "cheaperinference",
      gateway: "litellm" as const,
      catalog: { state: "gateway_proven" as const, choices: [providerModelId], freshness: "fresh" as const },
    };
    const routed: AgentRosterEntry = {
      ...openRouterAgent("goose", []),
      credentialProvider: undefined,
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] },
      modelRoutes: [
        { ...route, credentialId: OTHER_CREDENTIAL_ID, credentialLabel: "Personal CI" },
        { ...route, credentialId: CREDENTIAL_ID, credentialLabel: "Work CI" },
      ],
    };
    const byokTarget: RunTargetSelection = {
      harness: "goose",
      providerModelId,
      gateway: "litellm",
      credentialId: OTHER_CREDENTIAL_ID,
      credentialSource: "byo_api_key",
    };
    const fast = {
      items: [
        {
          ...model("acme-model"),
          harborModelName: providerModelId,
          provider: "cheaperinference",
          displayName: "Acme Model",
        },
      ],
      total: 1,
      freshness: "fresh" as const,
    };
    // The second credential's request never settles within the test: the
    // API serialises a principal's listings behind one slot.
    const loadCredentialModels = vi.fn((credentialId: string) =>
      credentialId === OTHER_CREDENTIAL_ID ? Promise.resolve(fast) : new Promise<never>(() => {}),
    );
    const onCredentialListingsChange = vi.fn();

    render(
      <AgentSelector
        {...selectorRoster([routed])}
        targets={[byokTarget]}
        onTargetsChange={vi.fn()}
        loadCredentialModels={loadCredentialModels}
        onCredentialListingsChange={onCredentialListingsChange}
      />,
    );

    await waitFor(() => {
      const reported = onCredentialListingsChange.mock.calls.at(-1)?.[0] as Map<string, unknown>;
      expect(reported.get(OTHER_CREDENTIAL_ID)).toEqual(fast);
    });
    await screen.findByRole("option", { name: /Acme Model.*Personal CI/ });
    // The slow request is still in flight, not restarted by the first result.
    expect(loadCredentialModels).toHaveBeenCalledTimes(2);
  });

  it("asks the selected target's own credential first, then the agent's others (Codex r8)", async () => {
    const providerModelId = "cheaperinference/acme-model";
    const route = {
      provider: "cheaperinference",
      gateway: "litellm" as const,
      catalog: { state: "gateway_proven" as const, choices: [providerModelId], freshness: "fresh" as const },
    };
    // OTHER_CREDENTIAL_ID sorts first; the target routes through CREDENTIAL_ID.
    const routed: AgentRosterEntry = {
      ...openRouterAgent("goose", []),
      credentialProvider: undefined,
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] },
      modelRoutes: [
        { ...route, credentialId: OTHER_CREDENTIAL_ID, credentialLabel: "Personal CI" },
        { ...route, credentialId: CREDENTIAL_ID, credentialLabel: "Work CI" },
      ],
    };
    const byokTarget: RunTargetSelection = {
      harness: "goose",
      providerModelId,
      gateway: "litellm",
      credentialId: CREDENTIAL_ID,
      credentialSource: "byo_api_key",
    };
    const loadCredentialModels = vi.fn().mockResolvedValue({ items: [], total: 0, freshness: "fresh" });

    render(
      <AgentSelector
        {...selectorRoster([routed])}
        targets={[byokTarget]}
        onTargetsChange={vi.fn()}
        loadCredentialModels={loadCredentialModels}
      />,
    );

    await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(2));
    expect(loadCredentialModels.mock.calls.map((call) => call[0])).toEqual([
      CREDENTIAL_ID,
      OTHER_CREDENTIAL_ID,
    ]);
  });

  it("waits the API's Retry-After after a refused listing instead of the default window (Codex r8)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const providerModelId = "cheaperinference/acme-model";
      const routed: AgentRosterEntry = {
        ...openRouterAgent("goose", []),
        credentialProvider: undefined,
        satisfyingCredentialId: undefined,
        satisfyingCredentialSource: undefined,
        modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] },
        modelRoutes: [
          {
            provider: "cheaperinference",
            credentialId: OTHER_CREDENTIAL_ID,
            credentialLabel: "Personal CI",
            gateway: "litellm",
            catalog: { state: "gateway_proven", choices: [providerModelId], freshness: "fresh" },
          },
        ],
      };
      const byokTarget: RunTargetSelection = {
        harness: "goose",
        providerModelId,
        gateway: "litellm",
        credentialId: OTHER_CREDENTIAL_ID,
        credentialSource: "byo_api_key",
      };
      // A refused listing, as `fetchCredentialModels` throws for an HTTP 429.
      const loadCredentialModels = vi
        .fn()
        .mockRejectedValueOnce(
          new ApiRequestError("Too Many Requests", 429, 40_000),
        )
        .mockResolvedValue({ items: [], total: 0, freshness: "fresh" });

      render(
        <AgentSelector
          {...selectorRoster([routed])}
          targets={[byokTarget]}
          onTargetsChange={vi.fn()}
          loadCredentialModels={loadCredentialModels}
        />,
      );

      await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(1));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
      });
      expect(loadCredentialModels).toHaveBeenCalledTimes(1);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(11_000);
      });
      await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(2));
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps a listing fresh at price expiry and rereads it on a live change", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    installFakeEventSource();
    const { Wrapper } = liveWrapper();
    try {
      const providerModelId = "cheaperinference/acme-model";
      const routed: AgentRosterEntry = {
        ...openRouterAgent("goose", []),
        credentialProvider: undefined,
        satisfyingCredentialId: undefined,
        satisfyingCredentialSource: undefined,
        modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] },
        modelRoutes: [
          {
            provider: "cheaperinference",
            credentialId: OTHER_CREDENTIAL_ID,
            credentialLabel: "Personal CI",
            gateway: "litellm",
            catalog: { state: "gateway_proven", choices: [providerModelId], freshness: "fresh" },
          },
        ],
      };
      const byokTarget: RunTargetSelection = {
        harness: "goose",
        providerModelId,
        gateway: "litellm",
        credentialId: OTHER_CREDENTIAL_ID,
        credentialSource: "byo_api_key",
      };
      const base = { ...model("acme-model"), harborModelName: providerModelId, provider: "cheaperinference" };
      const aging = {
        ...base,
        price: { ...base.price, observedAt: new Date(Date.now() - (24 * 60 - 1) * 60_000).toISOString() },
      };
      const fresh = {
        items: [aging],
        total: 1,
        freshness: "fresh" as const,
        freshUntil: new Date(Date.now() + 3_600_000).toISOString(),
      };
      // The refresh never settles within the test.
      const loadCredentialModels = vi
        .fn()
        .mockResolvedValueOnce(fresh)
        .mockReturnValue(new Promise<never>(() => {}));
      const onCredentialListingsChange = vi.fn();

      render(
        <Wrapper>
          <AgentSelector
            {...selectorRoster([routed])}
            targets={[byokTarget]}
            onTargetsChange={vi.fn()}
            devUserId="dev-contributor"
            loadCredentialModels={loadCredentialModels}
            onCredentialListingsChange={onCredentialListingsChange}
          />
        </Wrapper>,
      );

      const reported = () =>
        (onCredentialListingsChange.mock.calls.at(-1)?.[0] as Map<string, { freshness: string; reason?: string }>).get(
          OTHER_CREDENTIAL_ID,
        );
      await waitFor(() => expect(reported()?.freshness).toBe("fresh"));
      await act(async () => markReady());
      await act(async () => {
        await vi.advanceTimersByTimeAsync(61_000);
      });
      expect(loadCredentialModels).toHaveBeenCalledTimes(1);
      expect(reported()?.freshness).toBe("fresh");
      expect(reported()?.reason).toBeUndefined();
      await act(async () => emitChange(["listings:dev-contributor"]));
      await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(2));
    } finally {
      vi.useRealTimers();
    }
  });

  it("asks again after a rejected listing request instead of keeping the fallback for the session (Codex r3)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const providerModelId = "cheaperinference/acme-model";
      const routed: AgentRosterEntry = {
        ...openRouterAgent("goose", []),
        credentialProvider: undefined,
        satisfyingCredentialId: undefined,
        satisfyingCredentialSource: undefined,
        modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] },
        modelRoutes: [
          {
            provider: "cheaperinference",
            credentialId: OTHER_CREDENTIAL_ID,
            credentialLabel: "Personal CI",
            gateway: "litellm",
            catalog: { state: "gateway_proven", choices: [providerModelId], freshness: "fresh" },
          },
        ],
      };
      const byokTarget: RunTargetSelection = {
        harness: "goose",
        providerModelId,
        gateway: "litellm",
        credentialId: OTHER_CREDENTIAL_ID,
        credentialSource: "byo_api_key",
      };
      const loadCredentialModels = vi
        .fn()
        .mockRejectedValueOnce(new Error("502 Bad Gateway"))
        .mockResolvedValue({
          items: [
            {
              ...model("acme-model"),
              harborModelName: providerModelId,
              provider: "cheaperinference",
              displayName: "Acme Model",
            },
          ],
          total: 1,
          freshness: "fresh",
        });

      render(
        <AgentSelector
          {...selectorRoster([routed])}
          targets={[byokTarget]}
          onTargetsChange={vi.fn()}
          loadCredentialModels={loadCredentialModels}
        />,
      );

      await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(1));
      // The id-only fallback stays while the request has failed.
      expect(screen.getByRole("option", { name: /acme-model.*Personal CI/ })).toBeInTheDocument();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(15_000);
      });
      await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(2));
      await waitFor(() =>
        expect(screen.getByRole("option", { name: /Acme Model.*Personal CI/ })).toBeInTheDocument(),
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it("picks the BYOK route's default model from the fresh listing, not the roster (Codex r4)", async () => {
    const rosterModel = "cheaperinference/acme-model";
    const listingModel = "cheaperinference/other-model";
    const routed: AgentRosterEntry = {
      ...openRouterAgent("goose", []),
      credentialProvider: undefined,
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      modelCatalog: { state: "gateway_proven", choices: [rosterModel], freshness: "fresh", models: [] },
      gatewayModels: { state: "gateway_proven", choices: [rosterModel], freshness: "fresh", models: [] },
      modelRoutes: [
        {
          provider: "cheaperinference",
          credentialId: OTHER_CREDENTIAL_ID,
          credentialLabel: "Personal CI",
          gateway: "litellm",
          catalog: { state: "gateway_proven", choices: [rosterModel], freshness: "fresh" },
        },
      ],
    };
    // A card with no model takes the default; a pick is kept across keys (T14b).
    const ownerKeysTarget: RunTargetSelection = {
      harness: "goose",
      gateway: "litellm",
    };
    const loadCredentialModels = vi.fn().mockResolvedValue({
      items: [
        {
          ...model("other-model"),
          harborModelName: listingModel,
          provider: "cheaperinference",
          displayName: "Other Model",
        },
      ],
      total: 1,
      freshness: "fresh",
    });
    const onTargetsChange = vi.fn();

    render(
      <AgentSelector
        {...selectorRoster([routed])}
        targets={[ownerKeysTarget]}
        onTargetsChange={onTargetsChange}
        loadCredentialModels={loadCredentialModels}
      />,
    );
    await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(1));
    const route = screen.getByRole("combobox", { name: "goose route" });
    await waitFor(() =>
      expect(within(route).getByRole("option", { name: /Personal CI/ })).toBeEnabled(),
    );

    await userEvent.selectOptions(route, `byok:${OTHER_CREDENTIAL_ID}`);

    expect(onTargetsChange).toHaveBeenLastCalledWith([
      expect.objectContaining({
        harness: "goose",
        providerModelId: listingModel,
        credentialId: OTHER_CREDENTIAL_ID,
        credentialSource: "byo_api_key",
      }),
    ], [0]);
  });

  it("disables a BYOK route whose fresh listing has no available model (Codex r4)", async () => {
    const rosterModel = "cheaperinference/acme-model";
    const routed: AgentRosterEntry = {
      ...openRouterAgent("goose", []),
      credentialProvider: undefined,
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      modelCatalog: { state: "gateway_proven", choices: [rosterModel], freshness: "fresh", models: [] },
      gatewayModels: { state: "gateway_proven", choices: [rosterModel], freshness: "fresh", models: [] },
      modelRoutes: [
        {
          provider: "cheaperinference",
          credentialId: OTHER_CREDENTIAL_ID,
          credentialLabel: "Personal CI",
          gateway: "litellm",
          catalog: { state: "gateway_proven", choices: [rosterModel], freshness: "fresh" },
        },
      ],
    };
    const loadCredentialModels = vi
      .fn()
      .mockResolvedValue({ items: [], total: 0, freshness: "fresh" });

    // The selected route stays listed (a refused, unselected route is hidden).
    render(
      <AgentSelector
        {...selectorRoster([routed])}
        targets={[
          {
            harness: "goose",
            providerModelId: rosterModel,
            gateway: "litellm",
            credentialId: OTHER_CREDENTIAL_ID,
            credentialSource: "byo_api_key",
          },
        ]}
        onTargetsChange={vi.fn()}
        loadCredentialModels={loadCredentialModels}
      />,
    );

    const route = screen.getByRole("combobox", { name: "goose route" });
    await waitFor(() =>
      expect(
        within(route).getByRole("option", { name: /Personal CI.*no model available/ }),
      ).toBeDisabled(),
    );
  });

  it("refreshes a stale listing on a live change and marks freshUntil expiry (Codex r4)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    installFakeEventSource();
    const { Wrapper } = liveWrapper();
    try {
      const providerModelId = "cheaperinference/acme-model";
      const routed: AgentRosterEntry = {
        ...openRouterAgent("goose", []),
        credentialProvider: undefined,
        satisfyingCredentialId: undefined,
        satisfyingCredentialSource: undefined,
        modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] },
        modelRoutes: [
          {
            provider: "cheaperinference",
            credentialId: OTHER_CREDENTIAL_ID,
            credentialLabel: "Personal CI",
            gateway: "litellm",
            catalog: { state: "gateway_proven", choices: [providerModelId], freshness: "fresh" },
          },
        ],
      };
      const byokTarget: RunTargetSelection = {
        harness: "goose",
        providerModelId,
        gateway: "litellm",
        credentialId: OTHER_CREDENTIAL_ID,
        credentialSource: "byo_api_key",
      };
      const priced = model("acme-model");
      // A fresh listing's prices are current (the API downgrades expired ones to stale).
      const item = {
        ...priced,
        harborModelName: providerModelId,
        provider: "cheaperinference",
        displayName: "Acme Model",
        price: { ...priced.price, observedAt: new Date().toISOString() },
      };
      const loadCredentialModels = vi
        .fn()
        .mockResolvedValueOnce({ items: [item], total: 1, freshness: "stale", reason: "cache_expired" })
        .mockResolvedValueOnce({
          items: [item],
          total: 1,
          freshness: "fresh",
          freshUntil: new Date(Date.now() + 60_000).toISOString(),
        })
        .mockResolvedValue({ items: [item], total: 1, freshness: "fresh" });
      const onCredentialListingsChange = vi.fn();

      render(
        <Wrapper>
          <AgentSelector
            {...selectorRoster([routed])}
            targets={[byokTarget]}
            onTargetsChange={vi.fn()}
            devUserId="dev-contributor"
            loadCredentialModels={loadCredentialModels}
            onCredentialListingsChange={onCredentialListingsChange}
          />
        </Wrapper>,
      );

      await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(1));
      await act(async () => markReady());
      await act(async () => {
        await vi.advanceTimersByTimeAsync(15_000);
      });
      expect(loadCredentialModels).toHaveBeenCalledTimes(1);
      await act(async () => emitChange(["listings:dev-contributor"]));
      await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(2));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
      });
      expect(loadCredentialModels).toHaveBeenCalledTimes(2);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(31_000);
      });
      expect(loadCredentialModels).toHaveBeenCalledTimes(2);
      const listings = onCredentialListingsChange.mock.lastCall?.[0] as Map<
        string,
        { freshness: string; reason?: string }
      >;
      expect(listings.get(OTHER_CREDENTIAL_ID)).toMatchObject({
        freshness: "stale",
        reason: "cache_expired",
      });
      await act(async () => emitChange(["listings:dev-contributor"]));
      await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(3));
    } finally {
      vi.useRealTimers();
    }
  });

  it("refreshes after a fresh listing's price ages out and a live change arrives (Codex r6)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    installFakeEventSource();
    const { Wrapper } = liveWrapper();
    try {
      const providerModelId = "cheaperinference/acme-model";
      const routed: AgentRosterEntry = {
        ...openRouterAgent("goose", []),
        credentialProvider: undefined,
        satisfyingCredentialId: undefined,
        satisfyingCredentialSource: undefined,
        modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] },
        modelRoutes: [
          {
            provider: "cheaperinference",
            credentialId: OTHER_CREDENTIAL_ID,
            credentialLabel: "Personal CI",
            gateway: "litellm",
            catalog: { state: "gateway_proven", choices: [providerModelId], freshness: "fresh" },
          },
        ],
      };
      const byokTarget: RunTargetSelection = {
        harness: "goose",
        providerModelId,
        gateway: "litellm",
        credentialId: OTHER_CREDENTIAL_ID,
        credentialSource: "byo_api_key",
      };
      const base = { ...model("acme-model"), harborModelName: providerModelId, provider: "cheaperinference" };
      // Observed 23 h 59 min ago: the price ages out in one minute, well inside freshUntil.
      const aging = {
        ...base,
        price: { ...base.price, observedAt: new Date(Date.now() - (24 * 60 - 1) * 60_000).toISOString() },
      };
      const loadCredentialModels = vi
        .fn()
        .mockResolvedValueOnce({
          items: [aging],
          total: 1,
          freshness: "fresh",
          freshUntil: new Date(Date.now() + 3_600_000).toISOString(),
        })
        .mockResolvedValue({ items: [base], total: 1, freshness: "fresh" });
      const onCredentialListingsChange = vi.fn();

      render(
        <Wrapper>
          <AgentSelector
            {...selectorRoster([routed])}
            targets={[byokTarget]}
            onTargetsChange={vi.fn()}
            devUserId="dev-contributor"
            loadCredentialModels={loadCredentialModels}
            onCredentialListingsChange={onCredentialListingsChange}
          />
        </Wrapper>,
      );

      await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(1));
      await act(async () => markReady());
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
      });
      expect(loadCredentialModels).toHaveBeenCalledTimes(1);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(31_000);
      });
      expect(loadCredentialModels).toHaveBeenCalledTimes(1);
      const listings = onCredentialListingsChange.mock.lastCall?.[0] as Map<
        string,
        { freshness: string; reason?: string }
      >;
      expect(listings.get(OTHER_CREDENTIAL_ID)?.freshness).toBe("fresh");
      expect(listings.get(OTHER_CREDENTIAL_ID)?.reason).toBeUndefined();
      await act(async () => emitChange(["listings:dev-contributor"]));
      await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(2));
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not ask again for a listing whose prices were already a day old when it loaded (PR 2552)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const providerModelId = "cheaperinference/acme-model";
      const routed: AgentRosterEntry = {
        ...openRouterAgent("goose", []),
        credentialProvider: undefined,
        satisfyingCredentialId: undefined,
        satisfyingCredentialSource: undefined,
        modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] },
        modelRoutes: [
          {
            provider: "cheaperinference",
            credentialId: OTHER_CREDENTIAL_ID,
            credentialLabel: "Personal CI",
            gateway: "litellm",
            catalog: { state: "gateway_proven", choices: [providerModelId], freshness: "fresh" },
          },
        ],
      };
      const byokTarget: RunTargetSelection = {
        harness: "goose",
        providerModelId,
        gateway: "litellm",
        credentialId: OTHER_CREDENTIAL_ID,
        credentialSource: "byo_api_key",
      };
      const base = { ...model("acme-model"), harborModelName: providerModelId, provider: "cheaperinference" };
      // A stored list is read at any age: its price was observed 25 h before it loaded.
      const aged = {
        ...base,
        price: { ...base.price, observedAt: new Date(Date.now() - 25 * 60 * 60_000).toISOString() },
      };
      const loadCredentialModels = vi
        .fn()
        .mockResolvedValue({ items: [aged], total: 1, freshness: "fresh" });

      render(
        <AgentSelector
          {...selectorRoster([routed])}
          targets={[byokTarget]}
          onTargetsChange={vi.fn()}
          loadCredentialModels={loadCredentialModels}
        />,
      );

      await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(1));
      // Asking again returns the same stored row, so no read follows the failure window.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(60_000);
      });
      expect(loadCredentialModels).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("asks a held listing again once the roster is read after it, once per roster read (PR 2552)", async () => {
    const providerModelId = "cheaperinference/acme-model";
    /** A goose roster whose own-key route the roster read at `observedAt`. */
    const routedAt = (observedAt: string): AgentRosterEntry => ({
      ...openRouterAgent("goose", []),
      credentialProvider: undefined,
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] },
      modelRoutes: [
        {
          provider: "cheaperinference",
          credentialId: OTHER_CREDENTIAL_ID,
          credentialLabel: "Personal CI",
          gateway: "litellm",
          catalog: {
            state: "gateway_proven",
            choices: [providerModelId],
            freshness: "fresh",
            observedAt,
          },
        },
      ],
    });
    const byokTarget: RunTargetSelection = {
      harness: "goose",
      providerModelId,
      gateway: "litellm",
      credentialId: OTHER_CREDENTIAL_ID,
      credentialSource: "byo_api_key",
    };
    const listed = { ...model("acme-model"), harborModelName: providerModelId, provider: "cheaperinference" };
    const loadCredentialModels = vi
      .fn()
      .mockResolvedValueOnce({
        items: [listed],
        total: 1,
        freshness: "fresh",
        observedAt: "2026-11-21T10:00:00Z",
      })
      .mockResolvedValue({
        items: [listed],
        total: 1,
        freshness: "fresh",
        // Still older than the roster read, so only the once-per-read guard stops a loop.
        observedAt: "2026-11-21T11:00:00Z",
      });
    /** The picker over that roster, as read at `observedAt`. */
    const selector = (observedAt: string) => (
      <AgentSelector
        {...selectorRoster([routedAt(observedAt)])}
        targets={[byokTarget]}
        onTargetsChange={vi.fn()}
        loadCredentialModels={loadCredentialModels}
      />
    );

    const view = render(selector("2026-11-21T10:00:00Z"));
    await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(1));

    // A refresh lands: the roster is read again, after the listing the page holds.
    view.rerender(selector("2026-11-21T12:00:00Z"));
    await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(2));

    // The answer is still older than that roster read, yet the same read asks only once.
    await act(async () => {
      await Promise.resolve();
    });
    expect(loadCredentialModels).toHaveBeenCalledTimes(2);

    // A later roster read is a new reason to ask.
    view.rerender(selector("2026-11-21T13:00:00Z"));
    await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(3));
  });

  it("asks a held credential listing again when the viewer's listings change (PR 2552)", async () => {
    installFakeEventSource();
    // The clock stands still, so every event below lands in one millisecond: each is still a change.
    vi.useFakeTimers({ toFake: ["Date"] });
    const { Wrapper } = liveWrapper();
    const providerModelId = "cheaperinference/acme-model";
    const routed: AgentRosterEntry = {
      ...openRouterAgent("goose", []),
      credentialProvider: undefined,
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] },
      modelRoutes: [
        {
          provider: "cheaperinference",
          credentialId: OTHER_CREDENTIAL_ID,
          credentialLabel: "Personal CI",
          gateway: "litellm",
          catalog: { state: "gateway_proven", choices: [providerModelId], freshness: "fresh" },
        },
      ],
    };
    const byokTarget: RunTargetSelection = {
      harness: "goose",
      providerModelId,
      gateway: "litellm",
      credentialId: OTHER_CREDENTIAL_ID,
      credentialSource: "byo_api_key",
    };
    const listed = { ...model("acme-model"), harborModelName: providerModelId, provider: "cheaperinference" };
    // A stored list is read at any age: its price was observed 25 h before it loaded.
    const aged = {
      ...listed,
      price: { ...listed.price, observedAt: new Date(Date.now() - 25 * 60 * 60_000).toISOString() },
    };
    const loadCredentialModels = vi.fn().mockResolvedValue({ items: [aged], total: 1, freshness: "fresh" });
    const onCredentialListingsChange = vi.fn();

    render(
      <Wrapper>
        <AgentSelector
          {...selectorRoster([routed])}
          targets={[byokTarget]}
          onTargetsChange={vi.fn()}
          devUserId="dev-contributor"
          loadCredentialModels={loadCredentialModels}
          onCredentialListingsChange={onCredentialListingsChange}
        />
      </Wrapper>,
    );
    await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(1));
    // The API reports a stored list as fresh at any age; the picker shows it as reported.
    await waitFor(() =>
      expect(onCredentialListingsChange).toHaveBeenLastCalledWith(
        new Map([[OTHER_CREDENTIAL_ID, expect.objectContaining({ freshness: "fresh" })]]),
      ),
    );

    // The stream confirming it listens is no change: no listing is asked again.
    await act(async () => {
      markReady();
    });
    expect(loadCredentialModels).toHaveBeenCalledTimes(1);

    // A sweep or Refresh models stores a new group list; the held record is asked again.
    await act(async () => {
      emitChange(["listings:dev-contributor"]);
    });
    await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(2));

    // A resync, or a reconnect after a gap, may have missed a stored list: asked again too.
    await act(async () => {
      FakeSource.instances.at(-1)?.emit("resync");
    });
    await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(3));
    await act(async () => {
      FakeSource.instances.at(-1)?.onerror?.();
      markReady();
    });
    await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(4));
  });

  it("offers another harness after the first target is selected", async () => {
    const agents = [openRouterAgent("aider")];
    const onTargetsChange = vi.fn();
    const user = userEvent.setup();
    const view = renderSelector(agents, [], onTargetsChange);

    expect(
      screen.getByRole("option", { name: "add harness…" }),
    ).toBeVisible();
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );
    view.rerender(
      <AgentSelector
        {...selectorRoster(agents)}
        targets={[initialTarget]}
        onTargetsChange={onTargetsChange}
      />,
    );

    expect(
      screen.getByRole("option", { name: "add another harness…" }),
    ).toBeVisible();
  });

  it("keeps native and gateway routes explicit when their model ids overlap", async () => {
    const sharedModel = "inclusionai/ling-3.0-flash-fin:free";
    const claude: AgentRosterEntry = {
      name: "claude-code",
      state: "available",
      credentialProvider: "anthropic",
      credentialKinds: ["oauth_subscription", "api_key"],
      satisfyingCredentialId: CREDENTIAL_ID,
      satisfyingCredentialSource: "byo_oauth",
      routing: {
        classification: "subscription-cli",
        routingMechanism: "external_cli",
        acceptedProviders: ["anthropic"],
        modelNameSeparator: "/",
        credentialChannel: "model_connection",
        sourceSha256: "claude-proof",
        gatewaySmokeProven: true,
        gatewaySmokeModel: `openrouter/${sharedModel}`,
        evidenceFreshness: "fresh",
      },
      modelCatalog: { state: "credential_derived", choices: [sharedModel] },
    };
    const nativeTarget: RunTargetSelection = {
      harness: claude.name,
      providerModelId: sharedModel,
      credentialId: CREDENTIAL_ID,
      credentialSource: "byo_oauth",
    };
    const onTargetsChange = vi.fn();
    const user = userEvent.setup();
    const view = renderSelector([claude], [nativeTarget], onTargetsChange);

    const route = screen.getByRole("combobox", { name: "claude-code route" });
    const model = screen.getByRole("combobox", { name: "claude-code model" });
    // The route dropdown sits above the model list (Dave, 2026-09-16).
    expect(
      route.compareDocumentPosition(model) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(route.closest('[data-launch-step="credential"]')).not.toBeNull();
    expect(
      within(route).getByRole("option", { name: "Anthropic OAuth subscription" }),
    ).toBeVisible();
    expect(
      within(route).getByRole("option", { name: "OpenRouter · owner's key" }),
    ).toBeVisible();

    await user.selectOptions(route, "owner_keys:openrouter");

    expect(onTargetsChange).toHaveBeenCalledWith([
      {
        harness: "claude-code",
        providerModelId: sharedModel,
        gateway: "litellm",
      },
    ]);
    view.rerender(
      <AgentSelector
        {...selectorRoster([claude])}
        targets={[
          {
            harness: "claude-code",
            providerModelId: sharedModel,
            gateway: "litellm",
          },
        ]}
        onTargetsChange={onTargetsChange}
      />,
    );
    expect(screen.getByText("Credential / route")).toBeVisible();
    expect(
      screen
        .getByRole("combobox", { name: "claude-code route" })
        .closest('[data-launch-step="credential"]'),
    ).not.toBeNull();
  });

  it("labels the native route with the codex OAuth credential, not Anthropic", () => {
    const codex: AgentRosterEntry = {
      name: "codex",
      state: "available",
      credentialProvider: "openai",
      credentialKinds: ["oauth_subscription", "api_key"],
      satisfyingCredentialId: CREDENTIAL_ID,
      satisfyingCredentialSource: "byo_oauth",
      routing: {
        classification: "subscription-cli",
        routingMechanism: "external_cli",
        acceptedProviders: ["openai"],
        modelNameSeparator: "/",
        credentialChannel: "model_connection",
        sourceSha256: "codex-proof",
        gatewaySmokeProven: true,
        gatewaySmokeModel: "openrouter/openai/gpt-5.4",
        evidenceFreshness: "fresh",
      },
      modelCatalog: { state: "credential_derived", choices: ["openai/gpt-5.4"] },
    };
    renderSelector(
      [codex],
      [
        {
          harness: "codex",
          providerModelId: "openai/gpt-5.4",
          credentialId: CREDENTIAL_ID,
          credentialSource: "byo_oauth",
        },
      ],
      vi.fn(),
    );

    const route = screen.getByRole("combobox", { name: "codex route" });
    expect(
      within(route).getByRole("option", { name: "OpenAI OAuth subscription" }),
    ).toBeVisible();
    expect(
      within(route).queryByRole("option", { name: "Anthropic credential" }),
    ).toBeNull();
  });

  it("offers every live gateway model after one transport smoke", async () => {
    const canary = "inclusionai/ling-3.0-flash-fin:free";
    const second = "openai/gpt-oss-120b:free";
    const goose: AgentRosterEntry = {
      ...openRouterAgent("goose", []),
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      routing: {
        ...openRouterAgent("goose").routing,
        gatewaySmokeProven: true,
        gatewaySmokeModel: `openrouter/${canary}`,
      },
      modelCatalog: { state: "gateway_proven", choices: [canary, second] },
      gatewayModels: {
        state: "credential_derived",
        choices: [canary, second],
        freshness: "fresh",
        models: [model(canary, { free: true }), model(second, { free: true })],
      },
    };
    const onTargetsChange = vi.fn();
    const user = userEvent.setup();
    renderSelector([goose], [], onTargetsChange);

    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "goose",
    );
    expect(onTargetsChange).toHaveBeenLastCalledWith([{ harness: "goose" }]);
  });

  it("does not carry a live-only pick onto the platform route (Codex P1, PR 413 r12; regression guard, the reported path was not reachable)", async () => {
    const live = "openai/live-only";
    vi.mocked(fetchOpenRouterModelSearch).mockResolvedValueOnce({
      items: [model(live)],
      total: 1,
      limit: 20,
      offset: 0,
      providerTotal: 1,
      freshness: "fresh",
    } as Awaited<ReturnType<typeof fetchOpenRouterModelSearch>>);
    const base = openRouterAgent("aider");
    const agent: AgentRosterEntry = {
      ...base,
      routing: { ...base.routing, gatewaySmokeProven: true, gatewaySmokeModel: "openrouter/vendor/free" },
    };
    const onTargetsChange = vi.fn();
    const user = userEvent.setup();
    const view = renderSelector([agent], [initialTarget], onTargetsChange, "dev-contributor");

    const liveRow = await screen.findByRole("option", { name: new RegExp(live) });
    await user.click(liveRow);
    const picked = onTargetsChange.mock.lastCall?.[0]?.[0];
    expect(picked).toEqual(expect.objectContaining({ providerModelId: live, credentialId: CREDENTIAL_ID }));

    view.rerender(
      <AgentSelector {...selectorRoster([agent])} targets={[picked]} onTargetsChange={onTargetsChange} devUserId="dev-contributor" />,
    );
    await user.selectOptions(screen.getByRole("combobox", { name: "aider route" }), "owner_keys:openrouter");
    // The gateway cannot vouch for a page-absent id: the platform route takes its proven smoke model.
    expect(onTargetsChange).toHaveBeenLastCalledWith([
      { harness: "aider", providerModelId: "vendor/free", gateway: "litellm" },
    ]);
  });

  it("keeps platform-only rows off the native route and native-only rows off the platform route (Codex P1, PR 413 r4)", async () => {
    const native = "anthropic/claude-sonnet-4.6";
    const gateway = "openai/gpt-oss-120b:free";
    const base = openRouterAgent("claude-code", [model(native)]);
    // The API emits a row-less gateway catalog only for the retained smoke
    // model (services/agents.py), so that is the shape used here.
    const agent: AgentRosterEntry = {
      ...base,
      routing: {
        ...base.routing,
        gatewaySmokeProven: true,
        gatewaySmokeModel: `openrouter/${gateway}`,
      },
      gatewayModels: {
        state: "gateway_proven",
        choices: [gateway],
        freshness: "fresh",
      },
    };
    const target: RunTargetSelection = {
      harness: agent.name,
      providerModelId: native,
      credentialId: CREDENTIAL_ID,
      credentialSource: "byo_api_key",
    };
    const onTargetsChange = vi.fn();
    const user = userEvent.setup();
    const view = renderSelector([agent], [target], onTargetsChange);
    const results = () =>
      screen.getByRole("listbox", { name: "claude-code model results" });

    // On the native credential the platform-only smoke row is not offered.
    expect(within(results()).getByRole("option", { name: new RegExp(native) })).toBeVisible();
    expect(within(results()).queryByRole("option", { name: new RegExp(gateway) })).toBeNull();

    await user.selectOptions(
      screen.getByRole("combobox", { name: "claude-code route" }),
      "owner_keys:openrouter",
    );
    const gatewayTarget = { harness: "claude-code", providerModelId: gateway, gateway: "litellm" as const };
    expect(onTargetsChange).toHaveBeenLastCalledWith([gatewayTarget]);

    view.rerender(
      <AgentSelector {...selectorRoster([agent])} targets={[gatewayTarget]} onTargetsChange={onTargetsChange} />,
    );
    // On the platform route the native-only row is gone and the smoke row shows its badge.
    expect(within(results()).queryByRole("option", { name: new RegExp(native) })).toBeNull();
    const gatewayOption = within(results()).getByRole("option", {
      name: new RegExp(`${gateway}.*OpenRouter · owner's key`),
    });
    await user.click(gatewayOption);
    expect(onTargetsChange).toHaveBeenLastCalledWith([gatewayTarget]);
  });

  it("uses the live-search combobox for a gateway-only row with no BYO credential path (193)", () => {
    const ling = "inclusionai/ling-3.0-flash-sante:free";
    const goose: AgentRosterEntry = {
      name: "goose",
      state: "available",
      credentialProvider: undefined,
      credentialKinds: [],
      routing: {
        classification: "shared-routing",
        acceptedProviders: ["openai"],
        credentialChannel: "model_connection",
        evidenceFreshness: "fresh",
        gatewaySmokeProven: true,
        gatewaySmokeModel: `openrouter/${ling}`,
      },
      modelCatalog: {
        state: "gateway_proven",
        choices: [`openrouter/${ling}`],
        freshness: "fresh",
        models: [model(ling, { free: true })],
      },
      gatewayModels: {
        state: "gateway_proven",
        choices: [`openrouter/${ling}`],
        freshness: "fresh",
        models: [model(ling, { free: true })],
      },
    };
    const target: RunTargetSelection = {
      harness: "goose",
      providerModelId: ling,
      gateway: "litellm",
    };

    renderSelector([goose], [target]);

    // Present only when `OpenRouterModelCombobox` renders (agent-selector's
    // multi-select fallback carries no results listbox at all).
    expect(
      screen.getByRole("listbox", { name: "goose model results" }),
    ).toBeInTheDocument();
  });

  it("uses the live-search combobox for a native-credential agent whose OpenRouter route is the platform gateway (193)", () => {
    const ling = "inclusionai/ling-3.0-flash-sante:free";
    const claude: AgentRosterEntry = {
      name: "claude-code",
      state: "available",
      credentialProvider: "anthropic",
      credentialKinds: ["api_key", "oauth_subscription"],
      routing: {
        classification: "shared-routing",
        acceptedProviders: ["anthropic"],
        credentialChannel: "model_connection",
        evidenceFreshness: "fresh",
        gatewaySmokeProven: true,
        gatewaySmokeModel: `openrouter/${ling}`,
      },
      modelCatalog: {
        state: "credential_derived",
        choices: ["claude-sonnet-5"],
        freshness: "fresh",
        models: [model("claude-sonnet-5")],
      },
      gatewayModels: {
        state: "gateway_proven",
        choices: [ling],
        freshness: "fresh",
        models: [model(ling, { free: true })],
      },
    };
    const target: RunTargetSelection = {
      harness: "claude-code",
      providerModelId: ling,
      gateway: "litellm",
    };

    renderSelector([claude], [target]);

    expect(
      screen.getByRole("listbox", { name: "claude-code model results" }),
    ).toBeInTheDocument();
  });

  it("adds a second dual-route harness on the selected gateway model", async () => {
    const shared = "openai/gpt-oss-120b:free";
    const gatewayCatalog = {
      state: "gateway_proven" as const,
      choices: [shared],
      freshness: "fresh" as const,
    };
    const first: AgentRosterEntry = {
      ...openRouterAgent("aider", [model("native/aider")]),
      gatewayModels: gatewayCatalog,
    };
    const second: AgentRosterEntry = {
      ...openRouterAgent("goose", [model("native/goose")]),
      gatewayModels: gatewayCatalog,
    };
    const selected: RunTargetSelection = {
      harness: "aider",
      providerModelId: shared,
      gateway: "litellm",
    };

    const onTargetsChange = vi.fn();
    const user = userEvent.setup();
    renderSelector([first, second], [selected], onTargetsChange);

    expect(enabledHarnessOptions()).toContain("goose");
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "goose",
    );
    expect(onTargetsChange).toHaveBeenLastCalledWith([
      selected,
      {
        harness: "goose",
        providerModelId: shared,
        gateway: "litellm",
      },
    ]);
  });

  it("derives the first model from the harness-first choice", async () => {
    const user = userEvent.setup();
    const ling = "inclusionai/ling-3.0-flash-fin:free";
    const onTargetsChange = vi.fn();
    renderSelector(
      [
        openRouterAgent("goose", [model(ling, { free: true })]),
        openRouterAgent("deerflow", [model(ling, { free: true })]),
        openRouterAgent("aider", [model("vendor/other")]),
      ],
      [],
      onTargetsChange,
    );

    expect(
      screen.queryByRole("combobox", { name: /model/i }),
    ).not.toBeInTheDocument();
    expect(enabledHarnessOptions()).toEqual(["goose", "deerflow", "aider"]);
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "goose",
    );

    expect(onTargetsChange).toHaveBeenCalledWith([
      expect.objectContaining({ harness: "goose", providerModelId: ling }),
    ]);
  });

  it("labels free and paid choices only from server price metadata", async () => {
    const user = userEvent.setup();
    renderSelector([openRouterAgent("aider")]);

    const choices = within(
      screen.getByRole("listbox", { name: "aider model results" }),
    ).getAllByRole("option");
    expect(choices[0]).toHaveTextContent("Free");
    expect(choices[0]).toHaveTextContent("$0 input · $0 output / 1M tokens");
    expect(choices[1]).toHaveTextContent("Paid");
    expect(choices[1]).toHaveTextContent(
      "$1.25 input · $10 output / 1M tokens",
    );
    const capabilities = screen.getByText(
      /131,072 context · text → text · tools/,
    );
    expect(capabilities).not.toBeVisible();
    await user.click(screen.getByText("Model capabilities"));
    expect(capabilities).toBeVisible();
  });

  it("keeps stale and unavailable models visible, disabled, with a readable reason", () => {
    const staleReason = "cache_expired" as const;
    const fresh = openRouterAgent("aider", [
      model("vendor/stale", { available: false, reason: staleReason }),
    ]);
    const stale: AgentRosterEntry = {
      ...fresh,
      modelCatalog: {
        ...fresh.modelCatalog,
        freshness: "stale",
        reason: staleReason,
        choices: [],
      },
    };

    renderSelector(
      [stale],
      [{ ...initialTarget, providerModelId: "vendor/stale" }],
    );

    const option = screen.getByRole("option", {
      name: /vendor\/stale.*cached catalog expired before it could refresh/i,
    });
    expect(option).toBeDisabled();
    expect(option).toHaveAttribute(
      "title",
      "The cached catalog expired before it could refresh.",
    );
    expect(option).not.toHaveTextContent(staleReason);
    expect(option).not.toHaveAttribute("title", staleReason);
    expect(screen.getByRole("status", { name: "" })).toHaveTextContent(
      "The cached catalog expired before it could refresh.",
    );
  });

  it("renders a server-only model canary without a frontend or fixture fallback", () => {
    // The combobox's own search input is expected now (ticket 169); the
    // invariant under test is that a server-invented id needs no matching
    // frontend enum or fixture entry to render and stay selectable.
    const serverOnlyModel = `server-only/${crypto.randomUUID()}`;
    renderSelector(
      [openRouterAgent("aider", [model(serverOnlyModel)])],
      [{ ...initialTarget, providerModelId: serverOnlyModel }],
    );

    expect(
      within(
        screen.getByRole("listbox", { name: "aider model results" }),
      ).getByRole("option", { name: new RegExp(serverOnlyModel) }),
    ).toBeVisible();
  });

  it("adds compatible harnesses in user-selected order and announces credential identity", async () => {
    const user = userEvent.setup();
    const onTargetsChange = vi.fn();
    renderSelector(
      [openRouterAgent("aider"), openRouterAgent("goose")],
      [initialTarget],
      onTargetsChange,
    );

    await user.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "goose",
    );

    expect(onTargetsChange).toHaveBeenCalledWith([
      initialTarget,
      {
        harness: "goose",
        providerModelId: "vendor/free",
        credentialId: CREDENTIAL_ID,
        credentialSource: "byo_api_key",
      },
    ]);
    // The chip is humanized (source only); the full id survives as a title.
    expect(screen.getByText("byo_api_key credential")).toBeVisible();
    expect(screen.getByTitle(`Credential ${CREDENTIAL_ID}`)).toBeVisible();
  });

  it("disables a mixed-credential harness before it can join the action", () => {
    renderSelector([
      openRouterAgent("aider"),
      openRouterAgent("goose", undefined, OTHER_CREDENTIAL_ID),
    ]);

    const incompatible = screen.getByRole("option", {
      name: /goose.*different satisfying credential/,
    });
    expect(incompatible).toBeDisabled();
  });

  it("joins a BYOK fanout despite an unrelated native credential", async () => {
    const providerModelId = "cheaperinference/acme/model";
    const upstream = model(providerModelId);
    const byokRoute = {
      provider: "cheaperinference" as const,
      credentialId: CREDENTIAL_ID,
      gateway: "litellm" as const,
      catalog: {
        state: "gateway_proven" as const,
        choices: [providerModelId],
        freshness: "fresh" as const,
        models: [upstream],
      },
    };
    const aider = { ...openRouterAgent("aider"), modelRoutes: [byokRoute] };
    const goose = {
      ...openRouterAgent("goose", undefined, OTHER_CREDENTIAL_ID),
      modelRoutes: [byokRoute],
    };
    const onTargetsChange = vi.fn();
    renderSelector(
      [aider, goose],
      [
        {
          harness: "aider",
          providerModelId,
          gateway: "litellm",
          credentialId: CREDENTIAL_ID,
          credentialSource: "byo_api_key",
        },
      ],
      onTargetsChange,
    );

    const option = screen.getByRole("option", { name: "goose" });
    expect(option).toBeEnabled();
    await userEvent.selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "goose",
    );
    expect(onTargetsChange).toHaveBeenCalledWith([
      expect.objectContaining({
        harness: "aider",
        credentialId: CREDENTIAL_ID,
      }),
      expect.objectContaining({
        harness: "goose",
        credentialId: CREDENTIAL_ID,
        credentialSource: "byo_api_key",
      }),
    ]);
  });

  it("keeps unavailable harnesses compact and puts their exact reason in accessible help", async () => {
    const user = userEvent.setup();
    const reason =
      "Add a usable openrouter api_key credential to run this agent.";
    renderSelector([
      openRouterAgent("aider"),
      {
        name: "qwen-coder",
        state: "unavailable",
        credentialProvider: "openrouter",
        credentialKinds: ["api_key"],
        reason,
        routing: {
          classification: "unproven",
          acceptedProviders: ["openrouter"],
          modelNameSeparator: "/",
          credentialChannel: "undetermined",
          evidenceFreshness: "fresh",
        },
        modelCatalog: { state: "unknown", choices: [] },
      },
    ]);

    const unavailable = screen.getByRole("option", {
      name: "qwen-coder — unavailable",
    });
    expect(unavailable).toBeDisabled();
    expect(unavailable).toHaveAttribute("title", reason);
    await user.click(screen.getByText("Harness compatibility"));
    expect(screen.getByText(new RegExp(`qwen-coder.*${reason}`))).toBeVisible();
  });

  it("keeps server-owned harness routing facts in keyboard-accessible help", async () => {
    const user = userEvent.setup();
    renderSelector([openRouterAgent("aider")], []);

    expect(screen.getByRole("option", { name: "aider" })).not.toHaveAttribute(
      "title",
    );
    const facts = screen.getByText(
      "aider — source accepts openrouter; smoke unproven · shared routing",
    );
    expect(facts).not.toBeVisible();
    await user.click(screen.getByText("Harness compatibility"));
    expect(facts).toBeVisible();
  });

  it("names the Codex gateway blocker without disabling its native route", () => {
    const codex: AgentRosterEntry = {
      name: "codex",
      state: "available",
      credentialProvider: "openai",
      credentialKinds: ["oauth_subscription", "api_key"],
      satisfyingCredentialId: CREDENTIAL_ID,
      satisfyingCredentialSource: "byo_oauth",
      routing: {
        classification: "subscription-cli",
        routingMechanism: "external_cli",
        acceptedProviders: ["openai"],
        modelNameSeparator: "/",
        credentialChannel: "model_connection",
        sourceSha256: "codex-proof",
        gatewayBlocker:
          "Pinned Harbor Codex keeps only the final model segment before --model.",
        evidenceFreshness: "fresh",
      },
      modelCatalog: {
        state: "credential_derived",
        choices: ["openai/gpt-5.4"],
      },
    };

    renderSelector([codex], []);

    const option = screen.getByRole("option", { name: "codex" });
    expect(
      screen.getByText(
        /codex.*gateway blocked: Pinned Harbor Codex keeps only the final model segment/,
      ),
    ).toBeInTheDocument();
    expect(option).toBeEnabled();
  });

  it("labels a retained gateway proof with its exact canary model", () => {
    const agent = openRouterAgent("goose");
    renderSelector(
      [
        {
          ...agent,
          routing: {
            ...agent.routing,
            gatewaySmokeProven: true,
            gatewaySmokeModel: "openrouter/inclusionai/ling-3.0-flash-fin:free",
          },
        },
      ],
      [],
    );

    expect(
      screen.getByText(
        "goose — source accepts openrouter; gateway proven via openrouter/inclusionai/ling-3.0-flash-fin:free · shared routing",
      ),
    ).toBeInTheDocument();
  });

  it("keeps routing classification and mechanism visible as separate facts", () => {
    const agent = openRouterAgent("terminus-2");
    renderSelector(
      [
        {
          ...agent,
          routing: {
            ...agent.routing,
            classification: "unproven",
            routingMechanism: "direct_litellm",
          },
        },
      ],
      [],
    );

    expect(
      screen.getByText(
        "terminus-2 — source accepts openrouter; smoke unproven · unproven · direct LiteLLM",
      ),
    ).toBeInTheDocument();
  });

  it("labels stale retained routing evidence", () => {
    const agent = openRouterAgent("aider");
    renderSelector(
      [
        {
          ...agent,
          routing: {
            ...agent.routing,
            evidenceFreshness: "stale",
            evidenceError: "RuntimeError: Harbor unavailable",
          },
        },
      ],
      [],
    );

    expect(
      screen.getByText(
        "aider — source accepts openrouter; smoke unproven · shared routing · stale evidence: RuntimeError: Harbor unavailable",
      ),
    ).toBeInTheDocument();
  });

  it("renders the exact initial registry failure", () => {
    const agent = openRouterAgent("aider");
    renderSelector(
      [
        {
          ...agent,
          routing: {
            ...agent.routing,
            evidenceFreshness: "unavailable",
            evidenceError: "RuntimeError: pinned Harbor package is unavailable",
          },
        },
      ],
      [],
    );

    expect(
      screen.getByText(
        /evidence unavailable: RuntimeError: pinned Harbor package is unavailable/,
      ),
    ).toBeInTheDocument();
  });

  it("leaves a harness addable behind the target the roster derives for itself", () => {
    const agents = [
      runtimeDefaultAgent("oracle"),
      openRouterAgent("aider"),
      openRouterAgent("goose"),
    ];
    const derived = selectAvailableTargets(agents, []);

    renderSelector(agents, derived);

    expect(derived.map((item) => item.harness)).toEqual(["aider"]);
    expect(enabledHarnessOptions()).toEqual(["goose"]);
  });

  it("removes the only selected target so a derived default is never a dead end", async () => {
    const user = userEvent.setup();
    const onTargetsChange = vi.fn();
    renderSelector(
      [runtimeDefaultAgent("oracle"), openRouterAgent("aider")],
      [
        {
          harness: "oracle",
          credentialId: CREDENTIAL_ID,
          credentialSource: "byo_api_key",
        },
      ],
      onTargetsChange,
    );

    await user.click(
      screen.getByRole("button", { name: "Remove oracle target" }),
    );

    expect(onTargetsChange).toHaveBeenCalledWith([]);
  });

  it("offers every compatible harness once the target list is empty", () => {
    // "oracle" is a gate probe now (ticket 135): it runs through the task's
    // Run-gate button and is never offered as a harness.
    renderSelector(
      [runtimeDefaultAgent("oracle"), openRouterAgent("aider")],
      [],
    );

    expect(enabledHarnessOptions()).toEqual(["aider"]);
  });

  it("replaces the selection when the pick cannot join an ordered run", async () => {
    // A static-catalog default used to grey out every other agent with no
    // path forward but the remove link (principal hit this live, 2026-08-26).
    const onTargetsChange = vi.fn();
    renderSelector(
      [runtimeDefaultAgent("codex"), runtimeDefaultAgent("antigravity-cli")],
      [
        {
          harness: "codex",
          providerModelId: undefined,
          credentialId: undefined,
        },
      ],
      onTargetsChange,
    );
    await userEvent.selectOptions(
      screen.getByRole("combobox", { name: /harness/i }),
      "antigravity-cli",
    );
    expect(onTargetsChange).toHaveBeenCalledWith([
      expect.objectContaining({ harness: "antigravity-cli" }),
    ]);
  });
});

describe("self-hosted models beside a stale native catalog", () => {
  const ALIAS = "sh-0123abcd-qwen";
  const selfHosted = {
    state: "gateway_proven" as const,
    freshness: "fresh" as const,
    choices: [ALIAS],
    models: [
      {
        providerModelId: ALIAS,
        harborModelName: `openai/${ALIAS}`,
        displayName: "Qwen · workstation",
        contextLength: 40_553,
        inputModalities: ["text"],
        outputModalities: ["text"],
        supportedParameters: ["tools"],
        price: null,
        efforts: [],
        isFree: true,
        available: true,
      },
    ],
  };

  it("keeps fresh self-hosted models selectable when the native catalog is stale", () => {
    const fresh = openRouterAgent("goose", [model("vendor/native")]);
    const agent: AgentRosterEntry = {
      ...fresh,
      modelCatalog: {
        ...fresh.modelCatalog,
        freshness: "stale",
        reason: "cache_expired",
        choices: [],
      },
      routing: { ...fresh.routing, selfHostedSmokeProven: true },
      selfHostedModels: selfHosted,
    };

    renderSelector(
      [agent],
      [{ ...initialTarget, harness: "goose", providerModelId: ALIAS }],
    );

    const select = screen.getByLabelText("goose model");
    expect(select).not.toBeDisabled();
    expect(
      screen.getByRole("option", { name: new RegExp(ALIAS) }),
    ).not.toBeDisabled();
    expect(screen.queryByRole("status", { name: "" })).toBeNull();
  });

  it("keeps a heartbeat-live but stale relay catalog selectable", () => {
    const fresh = openRouterAgent("goose", [model("vendor/native")]);
    const agent: AgentRosterEntry = {
      ...fresh,
      routing: { ...fresh.routing, selfHostedSmokeProven: true },
      selfHostedModels: { ...selfHosted, freshness: "stale" },
    };

    renderSelector(
      [agent],
      [{ ...initialTarget, harness: "goose", providerModelId: ALIAS }],
    );

    expect(
      screen.getByRole("option", { name: new RegExp(ALIAS) }),
    ).not.toBeDisabled();
  });

  it("shows the compaction switch, off, for a self-hosted model on an agent that takes a setting", async () => {
    const fresh = openRouterAgent("goose", [model("vendor/native")]);
    const agent: AgentRosterEntry = {
      ...fresh,
      compaction: true,
      routing: { ...fresh.routing, selfHostedSmokeProven: true },
      selfHostedModels: selfHosted,
    };
    const target = { harness: "goose", providerModelId: ALIAS, gateway: "litellm" as const };
    const other = { ...target, harness: "aider" };
    const onTargetsChange = vi.fn();
    renderSelector([agent, { ...agent, name: "aider" }], [target, other], onTargetsChange);

    const box = screen.getByRole("checkbox", { name: "goose compaction" });
    expect(box).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "aider compaction" })).not.toBeChecked();
    await userEvent.click(box);

    // Each card's switch stands alone: the other card keeps its own choice.
    expect(onTargetsChange).toHaveBeenLastCalledWith([
      { ...target, compaction: true },
      other,
    ]);
  });

  it("ticks every card of the same harness, since the launch sends one choice per harness", async () => {
    const fresh = openRouterAgent("goose", [model("vendor/native")]);
    const agent: AgentRosterEntry = {
      ...fresh,
      compaction: true,
      routing: { ...fresh.routing, selfHostedSmokeProven: true },
      selfHostedModels: selfHosted,
    };
    const target = { harness: "goose", providerModelId: ALIAS, gateway: "litellm" as const };
    const onTargetsChange = vi.fn();
    renderSelector([agent], [target, { ...target }], onTargetsChange);

    await userEvent.click(screen.getAllByRole("checkbox", { name: "goose compaction" })[0]);

    expect(onTargetsChange).toHaveBeenLastCalledWith([
      { ...target, compaction: true },
      { ...target, compaction: true },
    ]);
  });

  it("offers no compaction switch where the caller turns it off, as a team seat does", () => {
    const fresh = openRouterAgent("goose", [model("vendor/native")]);
    const agent: AgentRosterEntry = {
      ...fresh,
      compaction: true,
      routing: { ...fresh.routing, selfHostedSmokeProven: true },
      selfHostedModels: selfHosted,
    };
    render(
      <AgentSelector
        {...selectorRoster([agent])}
        targets={[{ harness: "goose", providerModelId: ALIAS, gateway: "litellm" }]}
        onTargetsChange={vi.fn()}
        maxTargets={1}
        offerCompaction={false}
      />,
    );

    expect(screen.queryByRole("checkbox", { name: "goose compaction" })).toBeNull();
  });

  it("shows two cards holding different compaction choices", () => {
    const fresh = openRouterAgent("goose", [model("vendor/native")]);
    const agent: AgentRosterEntry = {
      ...fresh,
      compaction: true,
      routing: { ...fresh.routing, selfHostedSmokeProven: true },
      selfHostedModels: selfHosted,
    };
    const target = { harness: "goose", providerModelId: ALIAS, gateway: "litellm" as const };
    renderSelector(
      [agent, { ...agent, name: "aider" }],
      [
        { ...target, compaction: true },
        { ...target, harness: "aider" },
      ],
    );

    expect(screen.getByRole("checkbox", { name: "goose compaction" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "aider compaction" })).not.toBeChecked();
  });

  it("hides the compaction switch on an agent that takes no setting, and on a native pick", () => {
    const fresh = openRouterAgent("goose", [model("vendor/native")]);
    const plain: AgentRosterEntry = {
      ...fresh,
      routing: { ...fresh.routing, selfHostedSmokeProven: true },
      selfHostedModels: selfHosted,
    };
    const { unmount } = renderSelector(
      [plain],
      [{ harness: "goose", providerModelId: ALIAS, gateway: "litellm" }],
    );
    expect(screen.queryByRole("checkbox", { name: "goose compaction" })).toBeNull();
    unmount();

    renderSelector(
      [{ ...plain, compaction: true }],
      [{ ...initialTarget, harness: "goose", providerModelId: "vendor/native" }],
    );
    expect(screen.queryByRole("checkbox", { name: "goose compaction" })).toBeNull();
  });

  it("disables self-hosted models only when the API says their catalog is unavailable", () => {
    const fresh = openRouterAgent("goose", [model("vendor/native")]);
    const agent: AgentRosterEntry = {
      ...fresh,
      routing: { ...fresh.routing, selfHostedSmokeProven: true },
      selfHostedModels: {
        ...selfHosted,
        freshness: "unavailable",
        reason: "provider_unavailable",
      },
    };

    renderSelector(
      [agent],
      [{ harness: "goose", providerModelId: ALIAS, gateway: "litellm" }],
    );

    expect(
      screen.getByRole("option", { name: new RegExp(ALIAS) }),
    ).toBeDisabled();
    expect(screen.getByRole("option", { name: new RegExp(ALIAS) })).toHaveAccessibleName(
      expect.stringContaining("the server could not be reached"),
    );
    expect(screen.getByRole("option", { name: new RegExp(ALIAS) })).toHaveAttribute(
      "title",
      "the server could not be reached",
    );
  });

  it("hides a self-hosted route entry whose server has nothing selectable (Codex P2, PR 413 r7)", () => {
    const fresh = openRouterAgent("goose", [model("vendor/native")]);
    const agent: AgentRosterEntry = {
      ...fresh,
      routing: { ...fresh.routing, selfHostedSmokeProven: true },
      selfHostedModels: {
        ...selfHosted,
        freshness: "unavailable",
        reason: "provider_unavailable",
      },
    };
    const onTargetsChange = vi.fn();
    renderSelector(
      [agent],
      [{ ...initialTarget, harness: "goose", providerModelId: "vendor/native" }],
      onTargetsChange,
    );
    const route = screen.getByRole("combobox", { name: "goose route" });
    expect(within(route).queryByRole("option", { name: /Self-hosted/ })).toBeNull();
    expect(onTargetsChange).not.toHaveBeenCalled();
  });

  it("keeps the live-search picker enabled when only the embedded snapshot has nothing selectable (CodeRabbit major, PR 236)", () => {
    const fresh = openRouterAgent("aider");
    const unavailable: AgentRosterEntry = {
      ...fresh,
      modelCatalog: {
        ...fresh.modelCatalog,
        freshness: "unavailable",
        reason: "provider_unavailable",
      },
    };

    renderSelector(
      [unavailable],
      [{ ...initialTarget, providerModelId: "vendor/free" }],
      vi.fn(),
      "dev-contributor",
    );

    const input = screen.getByRole("combobox", { name: "aider model" });
    expect(input).not.toBeDisabled();
    expect(screen.getByRole("checkbox", { name: "Free only" })).not.toBeDisabled();
  });
});

describe("unpriced models (191)", () => {
  function claudeWithUnpricedModel(
    source: "byo_api_key" | "byo_oauth",
  ): { agent: AgentRosterEntry; target: RunTargetSelection } {
    const agent: AgentRosterEntry = {
      name: "claude-code",
      state: "available",
      credentialProvider: "anthropic",
      credentialKinds: ["oauth_subscription", "api_key"],
      satisfyingCredentialId: CREDENTIAL_ID,
      satisfyingCredentialSource: source,
      routing: {
        classification: "subscription-cli",
        routingMechanism: "external_cli",
        acceptedProviders: ["anthropic"],
        modelNameSeparator: "/",
        credentialChannel: "model_connection",
        sourceSha256: "claude-proof",
        gatewaySmokeProven: false,
        evidenceFreshness: "fresh",
      },
      modelCatalog: {
        state: "credential_derived",
        choices: ["claude-sonnet-5"],
        models: [
          {
            ...model("claude-sonnet-5"),
            harborModelName: "anthropic/claude-sonnet-5",
            price: null,
          },
        ],
      },
    };
    return {
      agent,
      target: {
        harness: agent.name,
        providerModelId: "claude-sonnet-5",
        credentialId: CREDENTIAL_ID,
        credentialSource: source,
      },
    };
  }

  it("labels a null price by who pays: an API key is metered, a subscription is not", () => {
    const metered = claudeWithUnpricedModel("byo_api_key");
    renderSelector([metered.agent], [metered.target]);
    expect(
      within(screen.getByRole("combobox", { name: "claude-code model" })).getByRole(
        "option",
        { name: /Paid · metered by the provider/ },
      ),
    ).toBeInTheDocument();
    cleanup();

    const subscription = claudeWithUnpricedModel("byo_oauth");
    renderSelector([subscription.agent], [subscription.target]);
    expect(
      within(screen.getByRole("combobox", { name: "claude-code model" })).getByRole(
        "option",
        { name: /Paid · subscription/ },
      ),
    ).toBeInTheDocument();
  });
});


describe("native route credential choice", () => {
  const { claude, credential, target, two, route } = nativeRouteFixtures();
  const API_KEY_ID = "33333333-3333-4333-8333-333333333333";

  /** The selector is controlled; this wrapper keeps the targets it hands back. */
  function Stateful({
    credentials,
    initial = [target],
    agents = [claude],
    onChange,
  }: {
    credentials: readonly Credential[];
    initial?: readonly RunTargetSelection[];
    agents?: readonly AgentRosterEntry[];
    onChange?: (targets: readonly RunTargetSelection[]) => void;
  }) {
    const [targets, setTargets] = useState<readonly RunTargetSelection[]>(initial);
    return (
      <AgentSelector
        {...selectorRoster(agents)}
        targets={targets}
        onTargetsChange={(next) => {
          onChange?.(next);
          setTargets(next);
        }}
        credentials={credentials}
      />
    );
  }

  it("offers one option per vault credential plus the platform gateway", () => {
    render(<Stateful credentials={two} />);
    expect(
      within(route()).getByRole("option", {
        name: "Anthropic 2 — Anthropic OAuth subscription",
      }),
    ).toBeVisible();
    expect(
      within(route()).getByRole("option", {
        name: "Main — Anthropic OAuth subscription",
      }),
    ).toBeVisible();
    expect(
      within(route()).getByRole("option", { name: "OpenRouter · owner's key" }),
    ).toBeVisible();
    expect(route()).toHaveValue(CREDENTIAL_ID);
  });

  it("puts the picked credential on the target and names it in the caption", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<Stateful credentials={two} onChange={onChange} />);
    await user.selectOptions(route(), OTHER_CREDENTIAL_ID);
    expect(onChange).toHaveBeenLastCalledWith([
      {
        harness: "claude-code",
        credentialId: OTHER_CREDENTIAL_ID,
        credentialSource: "byo_oauth",
      },
    ]);
    expect(route()).toHaveValue(OTHER_CREDENTIAL_ID);
    expect(screen.getByText(/Main · byo_oauth credential/)).toBeVisible();
  });

  it("keeps the picked credential when the model changes (Copilot/Codex, PR 346)", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<Stateful credentials={two} onChange={onChange} />);
    await user.selectOptions(route(), OTHER_CREDENTIAL_ID);
    await user.selectOptions(
      screen.getByRole("combobox", { name: "claude-code model" }),
      "claude-opus-5",
    );
    expect(onChange).toHaveBeenLastCalledWith([
      expect.objectContaining({
        providerModelId: "claude-opus-5",
        credentialId: OTHER_CREDENTIAL_ID,
        credentialSource: "byo_oauth",
      }),
    ]);
  });

  it("carries the pick to every native target because a run has one credential (Copilot, PR 346)", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const codexLike: AgentRosterEntry = {
      ...claude,
      name: "claude-cli-2",
      modelCatalog: { state: "credential_derived", choices: ["claude-sonnet-5"] },
    };
    render(
      <Stateful
        credentials={two}
        agents={[claude, codexLike]}
        initial={[
          target,
          { ...target, harness: "claude-cli-2" },
        ]}
        onChange={onChange}
      />,
    );
    await user.selectOptions(route(), OTHER_CREDENTIAL_ID);
    const [next] = onChange.mock.lastCall as [readonly RunTargetSelection[]];
    expect(next.map((item) => item.credentialId)).toEqual([
      OTHER_CREDENTIAL_ID,
      OTHER_CREDENTIAL_ID,
    ]);
  });

  it("moves every ordered native target to a compatible platform route (Codex, PR 346)", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const gatewayModel = "vendor/free";
    const first = {
      ...openRouterAgent("aider"),
      routing: {
        ...openRouterAgent("aider").routing,
        gatewaySmokeProven: true,
        gatewaySmokeModel: `openrouter/${gatewayModel}`,
      },
    } satisfies AgentRosterEntry;
    const second = {
      ...openRouterAgent("goose"),
      routing: {
        ...openRouterAgent("goose").routing,
        gatewaySmokeProven: true,
        gatewaySmokeModel: `openrouter/${gatewayModel}`,
      },
    } satisfies AgentRosterEntry;
    const openRouterCredentials = two.map((item) => ({
      ...item,
      provider: "openrouter" as const,
      kind: "api_key" as const,
      credentialSource: "byo_api_key" as const,
    }));
    render(
      <Stateful
        credentials={openRouterCredentials}
        agents={[first, second]}
        initial={[
          {
            harness: "aider",
            providerModelId: gatewayModel,
            credentialId: CREDENTIAL_ID,
            credentialSource: "byo_api_key",
          },
          {
            harness: "goose",
            providerModelId: gatewayModel,
            credentialId: CREDENTIAL_ID,
            credentialSource: "byo_api_key",
          },
        ]}
        onChange={onChange}
      />,
    );

    await user.selectOptions(
      screen.getByRole("combobox", { name: "aider route" }),
      "owner_keys:openrouter",
    );
    expect(onChange).toHaveBeenLastCalledWith([
      { harness: "aider", providerModelId: gatewayModel, gateway: "litellm" },
      { harness: "goose", providerModelId: gatewayModel, gateway: "litellm" },
    ]);
  });

  it("hides a platform route that another ordered target cannot use (Codex, PR 346; Dave, 2026-09-16: only available sources are offered)", () => {
    const gatewayModel = "vendor/free";
    const first = {
      ...openRouterAgent("aider"),
      routing: {
        ...openRouterAgent("aider").routing,
        gatewaySmokeProven: true,
        gatewaySmokeModel: `openrouter/${gatewayModel}`,
      },
    } satisfies AgentRosterEntry;
    const second = openRouterAgent("goose");
    const openRouterCredentials = two.map((item) => ({
      ...item,
      provider: "openrouter" as const,
      kind: "api_key" as const,
      credentialSource: "byo_api_key" as const,
    }));
    render(
      <Stateful
        credentials={openRouterCredentials}
        agents={[first, second]}
        initial={[
          {
            harness: "aider",
            providerModelId: gatewayModel,
            credentialId: CREDENTIAL_ID,
            credentialSource: "byo_api_key",
          },
          {
            harness: "goose",
            providerModelId: gatewayModel,
            credentialId: CREDENTIAL_ID,
            credentialSource: "byo_api_key",
          },
        ]}
      />,
    );

    expect(
      within(
        screen.getByRole("combobox", { name: "aider route" }),
      ).queryByRole("option", { name: /OpenRouter · owner's key/ }),
    ).toBeNull();
  });

  it("labels each option and the model price from that credential's kind, not the default's (Codex, PR 346)", async () => {
    const user = userEvent.setup();
    const priced: AgentRosterEntry = {
      ...claude,
      modelCatalog: {
        state: "credential_derived",
        choices: ["claude-sonnet-5"],
        models: [
          {
            providerModelId: "claude-sonnet-5",
            harborModelName: "anthropic/claude-sonnet-5",
            displayName: "claude-sonnet-5",
            contextLength: 200_000,
            inputModalities: ["text"],
            outputModalities: ["text"],
            supportedParameters: [],
            price: null,
            efforts: [],
            isFree: false,
            available: true,
          },
        ],
      },
    };
    render(
      <Stateful
        agents={[priced]}
        credentials={[
          ...two,
          credential(API_KEY_ID, "Anthropic key", {
            kind: "api_key",
            credentialSource: "byo_api_key",
          }),
        ]}
      />,
    );
    expect(
      within(route()).getByRole("option", {
        name: "Anthropic key — Anthropic API key",
      }),
    ).toBeVisible();
    await user.selectOptions(route(), API_KEY_ID);
    const model = screen.getByRole("combobox", { name: "claude-code model" });
    expect(
      within(model).getByRole("option", { name: /metered by the provider/ }),
    ).toBeVisible();
    expect(
      within(model).queryByRole("option", { name: /subscription$/ }),
    ).toBeNull();
  });

  it("lists an unusable credential disabled with its reason (SPEC §8.4a)", () => {
    render(
      <Stateful
        credentials={[
          ...two,
          credential("11111111-1111-4111-8111-111111111111", "Old", {
            usable: false,
            health: "revoked",
            unusableReason: "revoked",
          }),
          credential("22222222-2222-4222-8222-222222222222", "OpenAI", {
            provider: "openai",
          }),
        ]}
      />,
    );
    const revoked = within(route()).getByRole("option", {
      name: "Old — Anthropic OAuth subscription (revoked)",
    });
    expect(revoked).toBeDisabled();
    expect(within(route()).getAllByRole("option")).toHaveLength(4);
  });

  it("reuses the picked run credential when a compatible harness joins (Codex, PR 346)", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const first = openRouterAgent("aider", [model("vendor/free")]);
    const second = openRouterAgent(
      "goose",
      [model("vendor/free")],
      CREDENTIAL_ID,
    );
    const openRouterCredentials = two.map((item) => ({
      ...item,
      provider: "openrouter" as const,
      kind: "api_key" as const,
      credentialSource: "byo_api_key" as const,
    }));
    render(
      <Stateful
        credentials={openRouterCredentials}
        agents={[first, second]}
        initial={[
          {
            harness: "aider",
            providerModelId: "vendor/free",
            credentialId: OTHER_CREDENTIAL_ID,
            credentialSource: "byo_api_key",
          },
        ]}
        onChange={onChange}
      />,
    );
    const harness = screen.getByRole("combobox", { name: "Harness" });
    const option = within(harness).getByRole("option", {
      name: /goose/,
    });
    expect(option).not.toBeDisabled();
    await user.selectOptions(harness, "goose");
    expect(onChange).toHaveBeenLastCalledWith([
      expect.objectContaining({
        harness: "aider",
        credentialId: OTHER_CREDENTIAL_ID,
      }),
      expect.objectContaining({
        harness: "goose",
        credentialId: OTHER_CREDENTIAL_ID,
        credentialSource: "byo_api_key",
      }),
    ]);
  });

  it("disables a credential that cannot run every selected native harness (Codex, PR 346)", () => {
    const apiKey = credential(API_KEY_ID, "Anthropic key", {
      kind: "api_key",
      credentialSource: "byo_api_key",
    });
    const apiOnly: AgentRosterEntry = {
      ...claude,
      name: "api-key-only",
      credentialKinds: ["api_key"],
      satisfyingCredentialId: API_KEY_ID,
      satisfyingCredentialSource: "byo_api_key",
    };
    render(
      <Stateful
        credentials={[...two, apiKey]}
        agents={[claude, apiOnly]}
        initial={[
          {
            ...target,
            credentialId: API_KEY_ID,
            credentialSource: "byo_api_key",
          },
          {
            ...target,
            harness: "api-key-only",
            credentialId: API_KEY_ID,
            credentialSource: "byo_api_key",
          },
        ]}
      />,
    );

    expect(
      within(route()).getByRole("option", {
        name: "Anthropic 2 — Anthropic OAuth subscription (cannot run api-key-only)",
      }),
    ).toBeDisabled();
  });

  it("keeps a live-searched model when only the native credential changes (Codex, PR 346)", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const openRouter = openRouterAgent("aider");
    const openRouterCredentials = two.map((item) => ({
      ...item,
      provider: "openrouter" as const,
      kind: "api_key" as const,
      credentialSource: "byo_api_key" as const,
    }));
    render(
      <Stateful
        agents={[openRouter]}
        credentials={openRouterCredentials}
        initial={[
          {
            harness: "aider",
            providerModelId: "vendor/page-absent-live-model",
            modelFreshness: "fresh",
            credentialId: CREDENTIAL_ID,
            credentialSource: "byo_api_key",
          },
        ]}
        onChange={onChange}
      />,
    );

    await user.selectOptions(
      screen.getByRole("combobox", { name: "aider route" }),
      OTHER_CREDENTIAL_ID,
    );
    expect(onChange).toHaveBeenLastCalledWith([
      expect.objectContaining({
        providerModelId: "vendor/page-absent-live-model",
        modelFreshness: "fresh",
        credentialId: OTHER_CREDENTIAL_ID,
      }),
    ]);
  });

  it("clears an account-scoped model when the subscription account changes (Codex, PR 346)", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<Stateful credentials={two} onChange={onChange} />);

    await user.selectOptions(route(), OTHER_CREDENTIAL_ID);
    expect(onChange).toHaveBeenLastCalledWith([
      {
        harness: "claude-code",
        credentialId: OTHER_CREDENTIAL_ID,
        credentialSource: "byo_oauth",
      },
    ]);
    expect(
      screen.getByRole("option", { name: "choose a model…" }),
    ).toBeDisabled();
  });

  it("keeps a confirmed model when returning to the preferred account (Codex, PR 346)", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <Stateful
        credentials={two}
        initial={[
          {
            harness: "claude-code",
            providerModelId: "claude-opus-5",
            credentialId: OTHER_CREDENTIAL_ID,
            credentialSource: "byo_oauth",
          },
        ]}
        onChange={onChange}
      />,
    );

    await user.selectOptions(route(), CREDENTIAL_ID);
    expect(onChange).toHaveBeenLastCalledWith([
      {
        harness: "claude-code",
        providerModelId: "claude-opus-5",
        credentialId: CREDENTIAL_ID,
        credentialSource: "byo_oauth",
      },
    ]);
  });

  it("shows the active self-hosted platform route without ordinary gateway smoke (Codex, PR 346)", () => {
    const alias = "sh-0123abcd-qwen";
    const goose: AgentRosterEntry = {
      ...claude,
      name: "goose",
      routing: {
        ...claude.routing,
        gatewaySmokeProven: false,
        gatewaySmokeModel: undefined,
        selfHostedSmokeProven: true,
        selfHostedSmokeModel: alias,
      },
      selfHostedModels: {
        state: "gateway_proven",
        freshness: "fresh",
        choices: [alias],
        models: [
          {
            ...model(alias, { free: true }),
            harborModelName: `openai/${alias}`,
          },
        ],
      },
    };
    render(
      <Stateful
        credentials={two}
        agents={[goose]}
        initial={[
          {
            harness: "goose",
            providerModelId: alias,
            gateway: "litellm",
          },
        ]}
      />,
    );

    const selfHostedRoute = screen.getByRole("combobox", {
      name: "goose route",
    });
    expect(selfHostedRoute).toHaveValue("self-hosted:unknown");
    expect(
      within(selfHostedRoute).getByRole("option", {
        name: "Self-hosted",
      }),
    ).toBeVisible();
  });

  it("filters the fallback model select by the chosen route source (Codex P2, PR 413 r8)", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const alias = "sh-0123abcd-qwen";
    const goose: AgentRosterEntry = {
      ...claude,
      name: "goose",
      routing: {
        ...claude.routing,
        gatewaySmokeProven: false,
        gatewaySmokeModel: undefined,
        selfHostedSmokeProven: true,
        selfHostedSmokeModel: alias,
      },
      selfHostedModels: {
        state: "gateway_proven",
        freshness: "fresh",
        choices: [alias],
        models: [{ ...model(alias, { free: true }), harborModelName: `openai/${alias}` }],
      },
    };
    render(
      <Stateful
        credentials={two}
        agents={[goose]}
        initial={[
          {
            harness: "goose",
            providerModelId: "claude-sonnet-5",
            credentialId: CREDENTIAL_ID,
            credentialSource: "byo_oauth",
          },
        ]}
        onChange={onChange}
      />,
    );
    const modelValues = () =>
      within(screen.getByRole("combobox", { name: "goose model" }))
        .getAllByRole("option")
        .map((option) => (option as HTMLOptionElement).value);
    expect(modelValues()).toEqual(["claude-sonnet-5", "claude-opus-5"]);

    await user.selectOptions(
      screen.getByRole("combobox", { name: "goose route" }),
      "self-hosted:unknown",
    );
    expect(onChange).toHaveBeenLastCalledWith([
      { harness: "goose", providerModelId: alias, gateway: "litellm" },
    ]);
    expect(modelValues()).toEqual([alias]);
  });

  it("moves every ordered target to the chosen server's alias, or hides it when a peer cannot run it (Codex P1, PR 413 r10)", async () => {
    const user = userEvent.setup();
    const alias = "sh-0123abcd-qwen";
    const served = (name: string): AgentRosterEntry => ({
      ...claude,
      name,
      routing: {
        ...claude.routing,
        gatewaySmokeProven: false,
        gatewaySmokeModel: undefined,
        selfHostedSmokeProven: true,
        selfHostedSmokeModel: alias,
      },
      selfHostedModels: {
        state: "gateway_proven",
        freshness: "fresh",
        choices: [alias],
        models: [{ ...model(alias, { free: true }), harborModelName: `openai/${alias}` }],
      },
    });
    const native = (harness: string) => ({
      harness,
      providerModelId: "claude-sonnet-5",
      credentialId: CREDENTIAL_ID,
      credentialSource: "byo_oauth" as const,
    });
    const onChange = vi.fn();
    const view = render(
      <Stateful
        credentials={two}
        agents={[served("goose"), served("aider")]}
        initial={[native("goose"), native("aider")]}
        onChange={onChange}
      />,
    );
    await user.selectOptions(screen.getByRole("combobox", { name: "goose route" }), "self-hosted:unknown");
    expect(onChange).toHaveBeenLastCalledWith([
      { harness: "goose", providerModelId: alias, gateway: "litellm" },
      { harness: "aider", providerModelId: alias, gateway: "litellm" },
    ]);

    view.unmount();
    render(
      <Stateful
        credentials={two}
        agents={[served("goose"), claude]}
        initial={[native("goose"), native("claude-code")]}
      />,
    );
    expect(
      within(screen.getByRole("combobox", { name: "goose route" })).queryByRole("option", {
        name: /Self-hosted/,
      }),
    ).toBeNull();
  });

  it("replaces a self-hosted model when the run moves to a native credential (Codex, PR 346)", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const alias = "sh-0123abcd-qwen";
    const goose: AgentRosterEntry = {
      ...claude,
      name: "goose",
      routing: {
        ...claude.routing,
        gatewaySmokeProven: false,
        gatewaySmokeModel: undefined,
        selfHostedSmokeProven: true,
        selfHostedSmokeModel: alias,
      },
      selfHostedModels: {
        state: "gateway_proven",
        freshness: "fresh",
        choices: [alias],
        models: [
          {
            ...model(alias, { free: true }),
            harborModelName: `openai/${alias}`,
          },
        ],
      },
    };
    render(
      <Stateful
        credentials={two}
        agents={[goose]}
        initial={[
          {
            harness: "goose",
            providerModelId: alias,
            gateway: "litellm",
          },
        ]}
        onChange={onChange}
      />,
    );

    await user.selectOptions(
      screen.getByRole("combobox", { name: "goose route" }),
      CREDENTIAL_ID,
    );
    expect(onChange).toHaveBeenLastCalledWith([
      {
        harness: "goose",
        providerModelId: "claude-sonnet-5",
        credentialId: CREDENTIAL_ID,
        credentialSource: "byo_oauth",
      },
    ]);
  });

  it("refuses a credential that would turn an ordered gateway run into unordered native targets (Codex, PR 346)", () => {
    const second: AgentRosterEntry = {
      ...claude,
      name: "claude-cli-2",
    };
    render(
      <Stateful
        credentials={two}
        agents={[claude, second]}
        initial={[
          {
            harness: "claude-code",
            providerModelId: "openrouter/anthropic/claude-sonnet-5",
            gateway: "litellm",
          },
          {
            harness: "claude-cli-2",
            providerModelId: "openrouter/anthropic/claude-sonnet-5",
            gateway: "litellm",
          },
        ]}
      />,
    );

    // Converting both to native would immediately fail runTargetRefusal's
    // "Ordered multi-harness runs require live server models", so the
    // option says so instead of offering a selection that cannot launch.
    const option = within(route()).getByRole("option", {
      name: /Anthropic 2 — Anthropic OAuth subscription \(ordered runs need live server models/,
    });
    expect(option).toBeDisabled();
  });

  it("falls back to the server's satisfying credential while the vault loads", () => {
    render(<Stateful credentials={[]} />);
    expect(
      within(route()).getByRole("option", {
        name: "Anthropic OAuth subscription",
      }),
    ).toBeVisible();
    expect(route()).toHaveValue("credential");
  });
});

describe("credential picker repair (Codex, PR 346)", () => {
  function credentialRow(id: string, label: string): Credential {
    return {
      id,
      provider: "anthropic",
      kind: "oauth_subscription",
      label,
      fingerprint: `fp-${id.slice(0, 8)}`,
      hint: "sk-ant-…4wAA",
      credentialSource: "byo_oauth",
      health: "valid",
      usable: true,
      isDefault: false,
      createdAt: "2026-09-11T16:25:35Z",
    };
  }
  function nativeAgent(name: string, gatewaySmokeProven: boolean): AgentRosterEntry {
    return {
      name,
      state: "available",
      credentialProvider: "anthropic",
      credentialKinds: ["oauth_subscription", "api_key"],
      satisfyingCredentialId: CREDENTIAL_ID,
      satisfyingCredentialSource: "byo_oauth",
      routing: {
        classification: "subscription-cli",
        routingMechanism: "external_cli",
        acceptedProviders: ["anthropic"],
        modelNameSeparator: "/",
        credentialChannel: "model_connection",
        sourceSha256: `${name}-proof`,
        gatewaySmokeProven,
        ...(gatewaySmokeProven
          ? { gatewaySmokeModel: "openrouter/anthropic/claude-sonnet-5" }
          : {}),
        evidenceFreshness: "fresh",
      },
      modelCatalog: { state: "credential_derived", choices: ["claude-sonnet-5"] },
    };
  }

  it("lets the user replace a deleted credential when only one choice remains", async () => {
    const user = userEvent.setup();
    const agent = nativeAgent("claude-code", false);
    const onTargetsChange = vi.fn();
    render(
      <AgentSelector
        {...selectorRoster([agent])}
        targets={[
          {
            harness: agent.name,
            providerModelId: "claude-sonnet-5",
            credentialId: CREDENTIAL_ID,
            credentialSource: "byo_oauth",
          },
        ]}
        onTargetsChange={onTargetsChange}
        credentials={[credentialRow(OTHER_CREDENTIAL_ID, "Main")]}
      />,
    );
    const route = screen.getByRole("combobox", { name: "claude-code route" });
    expect(route).toHaveValue("credential");
    expect(
      within(route).getByRole("option", { name: "choose a credential…" }),
    ).toBeDisabled();
    expect(
      within(route).getByRole("option", {
        name: "Main — Anthropic OAuth subscription",
      }),
    ).toBeVisible();
    await user.selectOptions(route, OTHER_CREDENTIAL_ID);
    expect(onTargetsChange).toHaveBeenCalledWith([
      {
        harness: "claude-code",
        credentialId: OTHER_CREDENTIAL_ID,
        credentialSource: "byo_oauth",
      },
    ], [0]);
  });

  it("keeps the picker hidden for a single, still-valid credential with no gateway route", () => {
    const agent = nativeAgent("claude-code", false);
    render(
      <AgentSelector
        {...selectorRoster([agent])}
        targets={[
          {
            harness: agent.name,
            providerModelId: "claude-sonnet-5",
            credentialId: CREDENTIAL_ID,
            credentialSource: "byo_oauth",
          },
        ]}
        onTargetsChange={vi.fn()}
        credentials={[credentialRow(CREDENTIAL_ID, "Anthropic 2")]}
      />,
    );
    expect(
      screen.queryByRole("combobox", { name: "claude-code route" }),
    ).toBeNull();
  });
});

describe("AgentSelector with several usable credentials and no default (2026-09-14)", () => {
  const SUB_ID = "44444444-4444-4444-8444-444444444444";
  const KEY_ID = "55555555-5555-4555-8555-555555555555";
  const CHEAPER_ID = "66666666-6666-4666-8666-666666666666";
  const codex: AgentRosterEntry = {
    name: "codex",
    state: "available",
    credentialProvider: "openai",
    credentialKinds: ["oauth_subscription", "api_key"],
    credentialChoiceRequired: true,
    credentialChoices: [
      {
        credentialId: SUB_ID,
        kind: "oauth_subscription",
        source: "byo_oauth",
        label: "Main Sub",
        preferred: false,
        modelCatalog: { state: "credential_derived", choices: ["gpt-6-astra"] },
      },
      {
        credentialId: KEY_ID,
        kind: "api_key",
        source: "byo_api_key",
        label: "openai_api_key",
        preferred: false,
        modelCatalog: { state: "credential_derived", choices: ["gpt-6-key"] },
      },
    ],
    routing: {
      classification: "subscription-cli",
      routingMechanism: "external_cli",
      acceptedProviders: ["openai"],
      modelNameSeparator: "/",
      credentialChannel: "model_connection",
      gatewaySmokeProven: true,
      gatewaySmokeModel: "openrouter/inclusionai/ling-3.0-flash-fin:free",
      evidenceFreshness: "fresh",
    },
    // The server's agent-level catalog stays empty: nothing was picked for the caller.
    modelCatalog: { state: "runtime_default", choices: [] },
    gatewayModels: {
      state: "gateway_proven",
      choices: [],
      freshness: "fresh",
      models: [model("inclusionai/ling-3.0-flash-fin:free", { free: true })],
    },
    modelRoutes: [
      {
        provider: "cheaperinference",
        credentialId: CHEAPER_ID,
        credentialLabel: "main key",
        gateway: "litellm",
        catalog: {
          state: "gateway_proven",
          choices: ["cheaperinference/claude-fable-5"],
          freshness: "fresh",
        },
      },
    ],
  };
  /** A fresh native list of `ids`, as a proxy or a sign-in sends it. */
  function modelCatalogOf(...ids: string[]) {
    return {
      state: "credential_derived" as const,
      choices: ids,
      freshness: "fresh" as const,
      models: ids.map((id) => model(id)),
    };
  }
  const vault: Credential[] = [
    {
      id: SUB_ID,
      provider: "openai",
      kind: "oauth_subscription",
      label: "Main Sub",
      fingerprint: "fp-sub",
      hint: "auth.json",
      credentialSource: "byo_oauth",
      health: "valid",
      usable: true,
      isDefault: false,
      createdAt: "2026-08-26T00:00:00Z",
    },
    {
      id: KEY_ID,
      provider: "openai",
      kind: "api_key",
      label: "openai_api_key",
      fingerprint: "fp-key",
      hint: "sk-…",
      credentialSource: "byo_api_key",
      health: "unknown",
      usable: true,
      isDefault: false,
      createdAt: "2026-08-26T00:00:00Z",
    },
  ];
  function Stateful({
    onChange,
    initial = [{ harness: "codex" }],
  }: {
    onChange?: (targets: readonly RunTargetSelection[]) => void;
    initial?: readonly RunTargetSelection[];
  }) {
    const [targets, setTargets] = useState<readonly RunTargetSelection[]>(initial);
    return (
      <AgentSelector
        {...selectorRoster([codex])}
        targets={targets}
        onTargetsChange={(next) => {
          onChange?.(next);
          setTargets(next);
        }}
        credentials={vault}
      />
    );
  }
  const route = () => screen.getByRole("combobox", { name: "codex route" });

  it("lists only the credentials the roster offered (PR 379 r5)", () => {
    const EXTRA_ID = "77777777-7777-4777-8777-777777777777";
    const extra: Credential = {
      ...vault[1],
      id: EXTRA_ID,
      label: "ninth_key",
      fingerprint: "fp-extra",
    };
    render(
      <AgentSelector
        {...selectorRoster([codex])}
        targets={[{ harness: "codex" }]}
        onTargetsChange={() => {}}
        credentials={[...vault, extra]}
      />,
    );
    expect(
      within(route()).queryByRole("option", { name: /ninth_key/ }),
    ).toBeNull();
    expect(
      within(route()).getByRole("option", {
        name: "openai_api_key — OpenAI API key",
      }),
    ).toBeVisible();
  });

  /** Picks `row` in the Harness menu of an empty picker and returns the card it makes. */
  async function cardFor(row: AgentRosterEntry, keys: readonly Credential[] = vault, endpoints?: ModelEndpoint[]) {
    const onTargetsChange = vi.fn();
    render(
      <AgentSelector
        {...selectorRoster([row])}
        targets={[]}
        onTargetsChange={onTargetsChange}
        credentials={keys}
        endpoints={endpoints}
      />,
    );
    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), row.name);
    return onTargetsChange.mock.lastCall?.[0];
  }

  it("starts a CLI that asks on nothing, not on the owner's key", async () => {
    expect(await cardFor(codex)).toEqual([{ harness: "codex" }]);
  });

  /** The owner with nothing of codex's maker saved: only own-key routes and the owner's key. */
  const keyless: AgentRosterEntry = { ...codex, credentialChoiceRequired: false, credentialChoices: [] };
  const oneKey = codex.modelRoutes![0];
  const twoKeys = [oneKey, { ...oneKey, credentialId: KEY_ID, credentialLabel: "second key" }];

  it("opens on the only own key, or the one marked default, and asks between two", async () => {
    const onKey = (credentialId: string) => [
      expect.objectContaining({ gateway: "litellm", credentialId }),
    ];
    expect(await cardFor(keyless)).toEqual(onKey(CHEAPER_ID));
    cleanup();
    expect(await cardFor({ ...keyless, modelRoutes: twoKeys })).toEqual([{ harness: "codex" }]);
    cleanup();
    const marked = [{ ...vault[1], id: KEY_ID, isDefault: true }];
    expect(await cardFor({ ...keyless, modelRoutes: twoKeys }, marked)).toEqual(onKey(KEY_ID));
  });

  it("takes the only server once the server list is read, and none before", async () => {
    const ALIAS = "sh-0123abcd-qwen";
    const serverOnly: AgentRosterEntry = {
      ...keyless,
      modelRoutes: [],
      selfHostedModels: {
        state: "gateway_proven",
        freshness: "fresh",
        choices: [ALIAS],
        models: [{ ...modelCatalogOf(ALIAS).models![0]!, providerModelId: ALIAS }],
      },
    };
    const box = { id: "box", label: "box", models: [{ gatewayAlias: ALIAS }] } as unknown as ModelEndpoint;
    expect(await cardFor(serverOnly)).toEqual([{ harness: "codex" }]);
    cleanup();
    expect(await cardFor(serverOnly, vault, [box])).toEqual([
      expect.objectContaining({ providerModelId: ALIAS }),
    ]);
  });

  it("puts a proxy's card on the proxy with no model picked from its sorted list", async () => {
    const listed = modelCatalogOf("codex-auto-review", "gpt-6-astra");
    const proxied: AgentRosterEntry = {
      ...keyless,
      modelRoutes: [],
      satisfyingCredentialId: SUB_ID,
      satisfyingCredentialSource: "byo_api_key",
      credentialChoices: [
        {
          credentialId: SUB_ID,
          kind: "api_proxy",
          source: "byo_api_key",
          label: "Proxy",
          preferred: true,
          modelCatalog: listed,
        },
      ],
      modelCatalog: listed,
    };
    expect(await cardFor(proxied)).toEqual([
      { harness: "codex", credentialId: SUB_ID, credentialSource: "byo_api_key" },
    ]);
  });

  it("offers both credentials and asks for a pick instead of hiding the native route", () => {
    render(<Stateful />);
    expect(route()).toHaveValue("credential");
    expect(
      within(route()).getByRole("option", { name: "choose a credential…" }),
    ).toBeDisabled();
    expect(
      within(route()).getByRole("option", {
        name: "Main Sub — OpenAI OAuth subscription",
      }),
    ).toBeVisible();
    expect(
      within(route()).getByRole("option", {
        name: "openai_api_key — OpenAI API key",
      }),
    ).toBeVisible();
    expect(
      within(route()).getByRole("option", { name: "OpenRouter · owner's key" }),
    ).toBeVisible();
  });

  it("picking the subscription puts it on the target with that credential's models", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<Stateful onChange={onChange} />);
    await user.selectOptions(route(), SUB_ID);
    expect(onChange).toHaveBeenLastCalledWith([
      {
        harness: "codex",
        providerModelId: "gpt-6-astra",
        credentialId: SUB_ID,
        credentialSource: "byo_oauth",
      },
    ]);
    expect(route()).toHaveValue(SUB_ID);
    expect(screen.getByText(/Main Sub · byo_oauth credential/)).toBeVisible();
  });

  it("keeps stored key models selectable and shows a refresh failure after the parent merges listings", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const warned: AgentRosterEntry = {
      ...codex,
      modelRoutes: [{
        ...codex.modelRoutes![0],
        catalog: {
          ...codex.modelRoutes![0].catalog,
          freshness: "fresh",
          reason: "provider_rate_limited",
        },
      }],
    };
    const loadCredentialModels = vi.fn(async (): Promise<CredentialModelListing> => ({
      items: [{
        ...model("claude-fable-5"),
        provider: "cheaperinference",
        harborModelName: "cheaperinference/claude-fable-5",
      }],
      total: 1,
      freshness: "fresh",
      reason: "provider_rate_limited",
    }));
    /** Mirrors the launchers' listing callback and merged roster fed back to the picker. */
    function ListingParent() {
      const [listings, setListings] = useState<ReadonlyMap<string, CredentialModelListing>>(new Map());
      return (
        <AgentSelector
          {...selectorRoster(rosterWithListings([warned], listings))}
          targets={[{ harness: "codex" }]}
          onTargetsChange={onChange}
          credentials={vault}
          loadCredentialModels={loadCredentialModels}
          onCredentialListingsChange={setListings}
        />
      );
    }
    render(<ListingParent />);
    await waitFor(() => expect(loadCredentialModels).toHaveBeenCalledTimes(1));
    const option = within(route()).getByRole("option", { name: /CheaperInference · main key/ });
    expect(option).not.toBeDisabled();
    await user.selectOptions(route(), option);
    expect(onChange).toHaveBeenLastCalledWith([{
      harness: "codex",
      providerModelId: "cheaperinference/claude-fable-5",
      gateway: "litellm",
      credentialId: CHEAPER_ID,
      credentialSource: "byo_api_key",
    }], [0]);
    expect(screen.getByText(/main key:.*rate/i)).toHaveAttribute("role", "status");
  });

  it("shows the failure beside a selectable saved CLI list", () => {
    const warned: AgentRosterEntry = {
      ...codex,
      modelCatalog: {
        state: "credential_derived",
        choices: ["gpt-6-astra"],
        freshness: "fresh",
        reason: "provider_timeout",
        userListed: true,
        models: [model("gpt-6-astra")],
      },
    };
    render(
      <AgentSelector
        {...selectorRoster([warned])}
        targets={[{ harness: "codex", providerModelId: "gpt-6-astra" }]}
        onTargetsChange={() => {}}
        credentials={vault}
      />,
    );
    expect(screen.getByText(/provider timed out/i)).toBeVisible();
    expect(screen.getByRole("combobox", { name: "codex model" })).not.toBeDisabled();
  });

  it("shows a failed BYO route as disabled with its reason", () => {
    const dead: AgentRosterEntry = {
      ...codex,
      modelRoutes: [
        {
          ...codex.modelRoutes![0],
          catalog: {
            state: "gateway_proven",
            choices: [],
            freshness: "unavailable",
            reason: "credential_unusable",
          },
        },
      ],
    };
    render(
      <AgentSelector
        {...selectorRoster([dead])}
        targets={[{ harness: "codex" }]}
        onTargetsChange={() => {}}
        credentials={vault}
      />,
    );
    const failed = within(route()).getByRole("option", { name: /CheaperInference · main key/ });
    expect(failed).toBeDisabled();
    expect(failed).toHaveTextContent("No usable credential to list models");
    expect(screen.getByText(/main key: No usable credential to list models/)).toHaveAttribute("role", "status");
  });

  it("lists a CheaperInference BYO route as an explicit pick that funds the gateway", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<Stateful onChange={onChange} />);
    const option = within(route()).getByRole("option", {
      name: /CheaperInference · main key/,
    });
    await user.selectOptions(route(), option);
    expect(onChange).toHaveBeenLastCalledWith([
      {
        harness: "codex",
        providerModelId: "cheaperinference/claude-fable-5",
        gateway: "litellm",
        credentialId: CHEAPER_ID,
        credentialSource: "byo_api_key",
      },
    ]);
    expect(route()).toHaveValue(`byok:${CHEAPER_ID}`);
  });
});

describe("AgentSelector fixed single effort encoded by model ID", () => {
  const effort = {
    name: "reasoning_effort",
    kind: "enum" as const,
    choices: ["high", "low", "medium"],
    source: "cli_flag" as const,
    catalogField: "efforts",
    required: true,
  };
  const flashBase = {
    ...model("gemini-3.8-flash"),
    harborModelName: "antigravity/gemini-3.8-flash",
    efforts: ["high", "medium", "low"],
  };
  const flashLow = {
    ...model("gemini-3.8-flash-low"),
    harborModelName: "antigravity/gemini-3.8-flash-low",
    efforts: ["low"],
  };
  const agy = (models: (typeof flashLow)[]): AgentRosterEntry => ({
    ...openRouterAgent("antigravity-cli", []),
    credentialProvider: "antigravity",
    credentialKinds: ["api_proxy"],
    satisfyingCredentialId: CREDENTIAL_ID,
    satisfyingCredentialSource: "byo_api_key",
    routing: {
      classification: "subscription-cli",
      acceptedProviders: ["antigravity"],
      credentialChannel: "harbor_env",
      evidenceFreshness: "fresh",
    },
    modelCatalog: {
      state: "credential_derived",
      freshness: "fresh",
      models,
      choices: models.map((item) => item.providerModelId),
    },
    launchOptions: [effort],
  });

  it("derives fixed low on model switch, hides the second Low prompt, and clears on switch-away", async () => {
    const user = userEvent.setup();
    const onTargetsChange = vi.fn();
    const roster = selectorRoster([agy([flashBase, flashLow])]);
    const initial: RunTargetSelection = {
      harness: "antigravity-cli",
      providerModelId: flashBase.providerModelId,
      credentialId: CREDENTIAL_ID,
      credentialSource: "byo_api_key",
      options: { reasoning_effort: "high" },
    };
    const { rerender } = render(
      <AgentSelector {...roster} targets={[initial]} onTargetsChange={handleChange} />,
    );
    /** Keep the controlled targets updated across both model switches. */
    function handleChange(next: readonly RunTargetSelection[]) {
      onTargetsChange(next);
      rerender(<AgentSelector {...roster} targets={next} onTargetsChange={handleChange} />);
    }
    const modelSelect = await screen.findByRole("combobox", { name: "antigravity-cli model" });
    await user.selectOptions(modelSelect, flashLow.providerModelId);

    const switched = onTargetsChange.mock.lastCall?.[0] as RunTargetSelection[];
    expect(switched[0]).toMatchObject({
      harness: "antigravity-cli",
      providerModelId: "gemini-3.8-flash-low",
      options: { reasoning_effort: "low" },
    });
    expect(screen.queryByRole("combobox", { name: "antigravity-cli reasoning effort" })).toBeNull();

    await user.selectOptions(modelSelect, flashBase.providerModelId);
    const back = onTargetsChange.mock.lastCall?.[0] as RunTargetSelection[];
    expect(back[0]).not.toHaveProperty("options");
    const effortSelect = screen.getByRole("combobox", { name: "antigravity-cli reasoning effort" });
    expect(within(effortSelect).getByRole("option", { name: "select reasoning effort" })).toBeDisabled();
  });

  it("derives fixed low on initial selection through targetFor", async () => {
    const user = userEvent.setup();
    const onTargetsChange = vi.fn();
    render(
      <AgentSelector
        {...selectorRoster([agy([flashLow, flashBase])])}
        targets={[]}
        onTargetsChange={onTargetsChange}
      />,
    );
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "antigravity-cli");
    const initial = onTargetsChange.mock.lastCall?.[0] as RunTargetSelection[];
    expect(initial[0]?.options).toEqual({ reasoning_effort: "low" });
  });

  it("derives fixed low once when a late fresh catalog arrives for a selected model, with no repeat", async () => {
    const target: RunTargetSelection = {
      harness: "antigravity-cli",
      providerModelId: flashLow.providerModelId,
      credentialId: CREDENTIAL_ID,
      credentialSource: "byo_api_key",
    };
    const onTargetsChange = vi.fn();
    const emptyRoster = selectorRoster([agy([])]);
    const loadedRoster = selectorRoster([agy([flashLow])]);
    /** Update controlled targets on emit so a second emit would show in the call count. */
    function handleChange(next: readonly RunTargetSelection[]) {
      onTargetsChange(next);
      rerender(<AgentSelector {...loadedRoster} targets={next} onTargetsChange={handleChange} />);
    }
    const { rerender } = render(
      <AgentSelector {...emptyRoster} targets={[target]} onTargetsChange={handleChange} />,
    );
    expect(onTargetsChange).not.toHaveBeenCalled();

    rerender(<AgentSelector {...loadedRoster} targets={[target]} onTargetsChange={handleChange} />);
    await waitFor(() => expect(onTargetsChange).toHaveBeenCalledTimes(1));
    expect(onTargetsChange).toHaveBeenLastCalledWith([
      expect.objectContaining({
        harness: "antigravity-cli",
        providerModelId: "gemini-3.8-flash-low",
        options: { reasoning_effort: "low" },
      }),
    ]);
    expect(screen.queryByRole("combobox", { name: "antigravity-cli reasoning effort" })).toBeNull();
  });

  it("derives fixed low for a fallback model from a late fresh user-listed catalog, with no repeat", async () => {
    const target: RunTargetSelection = {
      harness: "antigravity-cli",
      credentialId: CREDENTIAL_ID,
      credentialSource: "byo_api_key",
    };
    const userListedRow: AgentRosterEntry = {
      ...agy([flashLow]),
      modelCatalog: {
        state: "credential_derived",
        freshness: "fresh",
        userListed: true,
        models: [flashLow],
        choices: [flashLow.providerModelId],
      },
    };
    const onTargetsChange = vi.fn();
    const loadedRoster = selectorRoster([userListedRow]);
    /** Update controlled targets on emit so a repeat emit would increment the spy. */
    function handleChange(next: readonly RunTargetSelection[]) {
      onTargetsChange(next);
      rerender(<AgentSelector {...loadedRoster} targets={next} onTargetsChange={handleChange} />);
    }
    const { rerender } = render(
      <AgentSelector {...selectorRoster([agy([])])} targets={[target]} onTargetsChange={handleChange} />,
    );
    rerender(<AgentSelector {...loadedRoster} targets={[target]} onTargetsChange={handleChange} />);
    await waitFor(() => expect(onTargetsChange).toHaveBeenCalledTimes(1));
    expect(onTargetsChange).toHaveBeenLastCalledWith([
      expect.objectContaining({
        providerModelId: "gemini-3.8-flash-low",
        options: { reasoning_effort: "low" },
      }),
    ]);
    expect(screen.queryByRole("combobox", { name: "antigravity-cli reasoning effort" })).toBeNull();
  });

  it("skips late fixed-effort derivation when locked, stale, explicit, or keepsDefaultEffort", () => {
    const base: RunTargetSelection = {
      harness: "antigravity-cli",
      providerModelId: flashLow.providerModelId,
      credentialId: CREDENTIAL_ID,
      credentialSource: "byo_api_key",
    };
    const loadedRoster = selectorRoster([agy([flashLow])]);
    const staleRow: AgentRosterEntry = {
      ...agy([flashLow]),
      modelCatalog: { ...agy([flashLow]).modelCatalog, freshness: "stale" },
    };
    const onTargetsChange = vi.fn();

    const { rerender } = render(
      <AgentSelector {...loadedRoster} targets={[base]} onTargetsChange={onTargetsChange} targetLocked />,
    );
    rerender(
      <AgentSelector {...selectorRoster([staleRow])} targets={[base]} onTargetsChange={onTargetsChange} />,
    );
    rerender(
      <AgentSelector
        {...loadedRoster}
        targets={[{ ...base, options: { reasoning_effort: "high" } }]}
        onTargetsChange={onTargetsChange}
      />,
    );
    rerender(
      <AgentSelector
        {...loadedRoster}
        targets={[{ ...base, keepsDefaultEffort: true }]}
        onTargetsChange={onTargetsChange}
      />,
    );
    expect(onTargetsChange).not.toHaveBeenCalled();
  });
});

describe("AgentSelector launch options (layer 3)", () => {
  const astra: AgentCatalogModel = {
    ...model("gpt-6-astra"),
    efforts: ["low", "high", "xhigh"],
    defaultEffort: "high",
  };
  const plain = model("gpt-5.5");
  const base = openRouterAgent("codex");
  const codex: AgentRosterEntry = {
    ...base,
    launchOptions: [
      {
        name: "reasoning_effort",
        kind: "enum",
        choices: ["low", "medium", "high", "xhigh"],
        source: "cli_flag",
        catalogField: "efforts",
        required: true,
      },
      {
        name: "web_search",
        kind: "enum",
        choices: ["disabled", "cached", "live"],
        source: "cli_flag",
      },
      { name: "max_turns", kind: "int", choices: [], source: "cli_flag" },
    ],
    modelCatalog: {
      ...base.modelCatalog,
      choices: ["gpt-6-astra", "gpt-5.5"],
      models: [astra, plain],
      providerTotal: 2,
    },
  };
  const effort = () =>
    screen.queryByRole("combobox", { name: "codex reasoning effort" });
  const webSearch = () =>
    screen.queryByRole("combobox", { name: "codex web search" });
  const maxTurns = () =>
    screen.queryByRole("spinbutton", { name: "codex max turns" });

  it("labels the proxy and sends its listed Codex effort with the review pick", async () => {
    const user = userEvent.setup();
    const onTargetsChange = vi.fn();
    const id = "openai/gpt-6-luna";
    const { credential } = nativeRouteFixtures();
    const proxy = credential(OTHER_CREDENTIAL_ID, "work", {
      provider: "openai", kind: "api_proxy", credentialSource: "byo_api_key",
    });
    const listed: AgentCatalogModel = {
      ...astra, providerModelId: "gpt-6-luna", harborModelName: id, provider: "openai",
      efforts: ["low", "medium", "high", "xhigh", "max"], contextLength: 272000,
      inputModalities: ["text", "image"], outputModalities: ["text"],
      supportedParameters: ["reasoning_effort"], price: null,
    };
    const routed: AgentRosterEntry = {
      ...codex, credentialProvider: "openai", credentialKinds: ["api_key", "api_proxy"],
      credentialChoices: [{
        provider: "openai", credentialId: proxy.id, label: proxy.label, kind: "api_proxy", source: "byo_api_key", preferred: false,
        modelCatalog: { state: "credential_derived", freshness: "fresh", choices: [id], models: [listed] },
      }],
    };
    render(<AgentSelector {...selectorRoster([routed])} credentials={[proxy]}
      targets={[{ harness: "codex", providerModelId: listed.providerModelId,
        credentialId: proxy.id, credentialSource: "byo_api_key" }]} onTargetsChange={onTargetsChange} />);
    expect(screen.getByText("work · CLI API proxy")).toBeInTheDocument();
    expect(screen.getByText("272,000 context · text, image → text · reasoning_effort")).toBeInTheDocument();
    expect(within(effort()!).queryByRole("option", { name: "ultra" })).toBeNull();
    await user.selectOptions(effort()!, "xhigh");
    expect(onTargetsChange).toHaveBeenLastCalledWith([expect.objectContaining({
      credentialId: proxy.id, options: { reasoning_effort: "xhigh" },
    })]);
    expect(onTargetsChange.mock.lastCall![0][0]).not.toHaveProperty("gateway");
  });

  /** The selected supported effort reaches the gateway target callback. */
  it("offers supported OpenRouter effort and submits the selection", async () => {
    const user = userEvent.setup();
    const onTargetsChange = vi.fn();
    const routedModel: AgentCatalogModel = { ...astra, providerModelId: "anthropic/claude-haiku-5.5", harborModelName: "openrouter/anthropic/claude-haiku-5.5", provider: "openrouter", supportedParameters: ["reasoning_effort"], defaultEffort: undefined };
    const routedAgent: AgentRosterEntry = {
      ...codex,
      routing: { ...codex.routing!, gatewaySmokeProven: true, gatewaySmokeModel: routedModel.harborModelName },
      launchOptions: codex.launchOptions!.map((option) => option.name === "reasoning_effort" ? { ...option, gatewayProviders: ["openrouter"] } : option),
      gatewayModels: { state: "gateway_proven", freshness: "fresh", choices: [routedModel.providerModelId], models: [routedModel] },
    };
    render(<AgentSelector {...selectorRoster([routedAgent])} targets={[{ harness: "codex", providerModelId: routedModel.providerModelId, gateway: "litellm" }]} onTargetsChange={onTargetsChange} />);
    expect(effort()).toHaveValue("");
    expect(webSearch()).toBeNull();
    await user.selectOptions(effort()!, "high");
    expect(onTargetsChange).toHaveBeenLastCalledWith([expect.objectContaining({ gateway: "litellm", options: { reasoning_effort: "high" } })]);
  });

  /** An empty refreshed capability list replaces the selected model's old effort. */
  it("retains refreshed gateway metadata when effort choices become empty", async () => {
    const user = userEvent.setup();
    const onTargetsChange = vi.fn();
    const previous: AgentCatalogModel = { ...astra, provider: "openrouter", efforts: ["high"], supportedParameters: ["reasoning_effort"] };
    const fresh = { ...previous, efforts: [] };
    const routedAgent: AgentRosterEntry = {
      ...codex,
      routing: { ...codex.routing!, gatewaySmokeProven: true, gatewaySmokeModel: previous.harborModelName },
      launchOptions: codex.launchOptions!.map((option) => option.name === "reasoning_effort" ? { ...option, gatewayProviders: ["openrouter"] } : option),
      modelCatalog: { state: "unknown", choices: [], models: [] },
      gatewayModels: { state: "gateway_proven", freshness: "fresh", choices: [fresh.providerModelId], models: [fresh] },
    };
    render(<AgentSelector {...selectorRoster([routedAgent])} targets={[{ harness: "codex", providerModelId: previous.providerModelId, gateway: "litellm", gatewayCatalogModel: previous, options: { reasoning_effort: "high" } }]} onTargetsChange={onTargetsChange} />);
    await user.click(screen.getByRole("option", { name: new RegExp(fresh.providerModelId) }));
    const selected = onTargetsChange.mock.lastCall?.[0]?.[0];
    expect(selected.gatewayCatalogModel.efforts).toEqual([]);
    expect(selected.options).toBeUndefined();
  });

  it("offers the picked model's effort tiers with no model default among them", async () => {
    const user = userEvent.setup();
    const onTargetsChange = vi.fn();
    render(
      <AgentSelector
        {...selectorRoster([codex])}
        targets={[
          { harness: "codex", providerModelId: "gpt-6-astra", credentialId: CREDENTIAL_ID },
        ]}
        onTargetsChange={onTargetsChange}
      />,
    );
    const select = effort();
    expect(select).not.toBeNull();
    expect(select).toHaveValue("");
    expect(within(select!).queryByRole("option", { name: /model default/ })).toBeNull();
    expect(within(select!).getByRole("option", { name: "select reasoning effort" })).toBeDisabled();
    await user.selectOptions(select!, "xhigh");
    expect(onTargetsChange).toHaveBeenLastCalledWith([
      {
        harness: "codex",
        providerModelId: "gpt-6-astra",
        credentialId: CREDENTIAL_ID,
        options: { reasoning_effort: "xhigh" },
      },
    ]);
  });

  it("renders one control per declared kind and clears back to the default", async () => {
    const user = userEvent.setup();
    const onTargetsChange = vi.fn();
    render(
      <AgentSelector
        {...selectorRoster([codex])}
        targets={[
          {
            harness: "codex",
            providerModelId: "gpt-6-astra",
            credentialId: CREDENTIAL_ID,
            options: { reasoning_effort: "xhigh" },
          },
        ]}
        onTargetsChange={onTargetsChange}
      />,
    );
    expect(effort()).toHaveValue("xhigh");
    expect(
      within(webSearch()!).getByRole("option", { name: "default" }),
    ).toBeVisible();
    await user.selectOptions(webSearch()!, "live");
    expect(onTargetsChange).toHaveBeenLastCalledWith([
      {
        harness: "codex",
        providerModelId: "gpt-6-astra",
        credentialId: CREDENTIAL_ID,
        options: { reasoning_effort: "xhigh", web_search: "live" },
      },
    ]);
    // A controlled input under a mocked parent keeps its prop value, so set
    // the whole number in one change rather than keystroke by keystroke.
    fireEvent.change(maxTurns()!, { target: { value: "12" } });
    expect(onTargetsChange).toHaveBeenLastCalledWith([
      expect.objectContaining({ options: { reasoning_effort: "xhigh", max_turns: 12 } }),
    ]);
    await user.selectOptions(webSearch()!, "");
    expect(onTargetsChange).toHaveBeenLastCalledWith([
      {
        harness: "codex",
        providerModelId: "gpt-6-astra",
        credentialId: CREDENTIAL_ID,
        options: { reasoning_effort: "xhigh" },
      },
    ]);
  });

  it("hides a catalog-bound option for a model without tiers and everything for an option-less agent", () => {
    render(
      <AgentSelector
        {...selectorRoster([codex])}
        targets={[
          { harness: "codex", providerModelId: "gpt-5.5", credentialId: CREDENTIAL_ID },
        ]}
        onTargetsChange={vi.fn()}
      />,
    );
    expect(effort()).toBeNull();
    expect(webSearch()).not.toBeNull();
    cleanup();
    const { launchOptions, ...optionless } = codex;
    void launchOptions;
    render(
      <AgentSelector
        {...selectorRoster([optionless])}
        targets={[
          { harness: "codex", providerModelId: "gpt-6-astra", credentialId: CREDENTIAL_ID },
        ]}
        onTargetsChange={vi.fn()}
      />,
    );
    expect(effort()).toBeNull();
    expect(webSearch()).toBeNull();
  });
});

describe("Studio load form (studio-load layer 2)", () => {
  const ALIAS = "sh-1a2b3c4d-qwen-qwen3.8-27b";

  function studioAgent(): AgentRosterEntry {
    return {
      ...openRouterAgent("goose", []),
      selfHostedModels: {
        state: "gateway_proven",
        freshness: "fresh",
        choices: [ALIAS],
        models: [
          {
            providerModelId: ALIAS,
            harborModelName: `openai/${ALIAS}`,
            displayName: "Qwen · studio box",
            contextLength: 40_553,
            inputModalities: ["text"],
            outputModalities: ["text"],
            supportedParameters: [],
            price: null,
            efforts: [],
            isFree: true,
            available: true,
          },
        ],
      },
    };
  }

  function studioEndpoint(loadOptions: StudioLoadOptions | null): ModelEndpoint {
    return {
      id: "1a2b3c4d-0000-4000-8000-000000000001",
      label: "studio box",
      access: "relay",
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
          loaded: false,
          modelFormat: "gguf",
          quantization: "UD-IQ1_M",
          declaredQuantization: null,
          quantizationSource: "probed",
          trainingContextLength: 262144,
          parameterCount: null,
          sizeBytes: null,
          parallelSlots: null,
          speculativeDecoding: null,
          serverBuild: null,
          judgeCertified: false,
          seenAt: "2026-09-02T10:00:00Z",
          loadOptions,
        },
      ],
    };
  }

  it("names the self-hosted route by server kind and endpoint, never by the gateway (principal, 2026-09-16)", () => {
    render(
      <AgentSelector
        {...selectorRoster([studioAgent()])}
        targets={[{ harness: "goose", providerModelId: ALIAS, gateway: "litellm" }]}
        onTargetsChange={vi.fn()}
        endpoints={[{ ...studioEndpoint(null), serverKind: "unsloth_studio" }]}
      />,
    );
    const route = screen.getByRole("combobox", { name: "goose route" });
    expect(route).toHaveValue(`self-hosted:endpoint:${studioEndpoint(null).id}`);
    expect(
      within(route).getByRole("option", { name: "Unsloth Studio · studio box" }),
    ).toBeVisible();
    expect(within(route).queryByRole("option", { name: /LiteLLM/ })).toBeNull();
    expect(
      screen.getByRole("group", { name: "Unsloth Studio · studio box" }),
    ).toBeInTheDocument();
  });

  it("lists every source in the route dropdown and filters the picker to the chosen one (Dave, 2026-09-16)", async () => {
    const user = userEvent.setup();
    const onTargetsChange = vi.fn();
    const viaOwnerKeys = "qwen/qwen3-coder";
    const viaCheaper = "cheaperinference/gpt-4.1-nano";
    const agent: AgentRosterEntry = {
      ...studioAgent(),
      credentialProvider: undefined,
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh" },
      gatewayModels: {
        state: "gateway_proven",
        choices: [],
        freshness: "fresh",
        models: [
          model(viaOwnerKeys),
          {
            ...model(viaCheaper),
            provider: "cheaperinference",
            harborModelName: `openai/${viaCheaper}`,
          },
        ],
      },
    };
    render(
      <AgentSelector
        {...selectorRoster([agent])}
        targets={[{ harness: "goose", providerModelId: viaOwnerKeys, gateway: "litellm" }]}
        onTargetsChange={onTargetsChange}
        endpoints={[{ ...studioEndpoint(null), serverKind: "unsloth_studio" }]}
      />,
    );

    const route = screen.getByRole("combobox", { name: "goose route" });
    expect(
      within(route).getAllByRole("option").map((option) => option.textContent),
    ).toEqual([
      "CheaperInference · owner's key",
      "OpenRouter · owner's key",
      "Unsloth Studio · studio box",
    ]);
    expect(route).toHaveValue("owner_keys:openrouter");
    const results = screen.getByRole("listbox", { name: "goose model results" });
    expect(
      route.compareDocumentPosition(results) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      within(results).getAllByRole("option").map((option) => option.textContent),
    ).toEqual([expect.stringContaining(viaOwnerKeys)]);

    await user.selectOptions(route, "owner_keys:cheaperinference");
    expect(onTargetsChange).toHaveBeenLastCalledWith([{ harness: "goose", gateway: "litellm" }]);
    await user.selectOptions(route, `self-hosted:endpoint:${studioEndpoint(null).id}`);
    expect(onTargetsChange).toHaveBeenLastCalledWith([
      { harness: "goose", providerModelId: ALIAS, gateway: "litellm" },
    ]);
  });

  function twoProviderAgent(name: string, cheaperAvailable = true): AgentRosterEntry {
    const base = openRouterAgent(name, []);
    return {
      ...base,
      credentialProvider: undefined,
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      routing: {
        ...base.routing,
        gatewaySmokeProven: true,
        gatewaySmokeModel: "openrouter/vendor/smoke",
      },
      modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh" },
      gatewayModels: {
        state: "gateway_proven",
        choices: [],
        freshness: "fresh",
        models: [
          model("vendor/smoke", { free: true }),
          {
            ...model("cheaperinference/gpt-4.1-nano", { available: cheaperAvailable }),
            provider: "cheaperinference",
            harborModelName: "openai/cheaperinference/gpt-4.1-nano",
          },
        ],
      },
    };
  }

  it("keeps only the run's current route listed, disabled with its reason, when it is unavailable (Codex P2, PR 413 r10; Dave, 2026-09-16)", () => {
    // The current CheaperInference pick is the provider's only row and it is
    // unavailable; re-selecting the provider must not reuse it.
    render(
      <AgentSelector
        {...selectorRoster([twoProviderAgent("goose", false)])}
        targets={[{ harness: "goose", providerModelId: "cheaperinference/gpt-4.1-nano", gateway: "litellm" }]}
        onTargetsChange={vi.fn()}
      />,
    );
    expect(
      within(screen.getByRole("combobox", { name: "goose route" })).getByRole("option", {
        name: "CheaperInference · owner's key (no selectable model)",
      }),
    ).toBeDisabled();
  });

  it("tells two same-labelled keys apart in the route dropdown (Codex P2, PR 413 r10)", () => {
    const THIRD = "c0ffee00-0000-4000-8000-000000000003";
    const route = (credentialId: string) => ({
      provider: "cheaperinference" as const,
      credentialId,
      credentialLabel: "main key",
      gateway: "litellm" as const,
      catalog: {
        state: "gateway_proven" as const,
        choices: [],
        freshness: "fresh" as const,
        models: [model("cheaperinference/acme/model")],
      },
    });
    render(
      <AgentSelector
        {...selectorRoster([{ ...twoProviderAgent("goose"), modelRoutes: [route(OTHER_CREDENTIAL_ID), route(THIRD)] }])}
        targets={[{ harness: "goose", providerModelId: "vendor/smoke", gateway: "litellm" }]}
        onTargetsChange={vi.fn()}
      />,
    );
    const names = within(screen.getByRole("combobox", { name: "goose route" }))
      .getAllByRole("option")
      .map((option) => option.textContent);
    expect(names).toEqual(
      expect.arrayContaining(["CheaperInference · main key · 9a9e3327", "CheaperInference · main key · c0ffee00"]),
    );
  });

  it("keeps a live OpenRouter pick outside the embedded page on the OpenRouter route (Codex P1, PR 413 r3)", () => {
    render(
      <AgentSelector
        {...selectorRoster([twoProviderAgent("goose")])}
        targets={[{ harness: "goose", providerModelId: "openai/live-pick", gateway: "litellm" }]}
        onTargetsChange={vi.fn()}
      />,
    );
    expect(screen.getByRole("combobox", { name: "goose route" })).toHaveValue(
      "owner_keys:openrouter",
    );
  });

  it("moves every ordered target to the chosen provider's model (Codex P1, PR 413 r3)", async () => {
    const user = userEvent.setup();
    const onTargetsChange = vi.fn();
    render(
      <AgentSelector
        {...selectorRoster([twoProviderAgent("aider"), twoProviderAgent("goose")])}
        targets={[
          { harness: "aider", providerModelId: "vendor/smoke", gateway: "litellm" },
          { harness: "goose", providerModelId: "vendor/smoke", gateway: "litellm" },
        ]}
        onTargetsChange={onTargetsChange}
      />,
    );
    await user.selectOptions(
      screen.getByRole("combobox", { name: "aider route" }),
      "owner_keys:cheaperinference",
    );
    expect(onTargetsChange).toHaveBeenLastCalledWith([
      { harness: "aider", gateway: "litellm" },
      { harness: "goose", gateway: "litellm" },
    ]);
  });

  it("moves a card with no route onto the model its peer already has on that provider (2026-12-24)", async () => {
    const user = userEvent.setup();
    const onTargetsChange = vi.fn();
    const picked = "cheaperinference/gpt-4.1-nano";
    render(
      <AgentSelector
        {...selectorRoster([twoProviderAgent("aider"), twoProviderAgent("goose")])}
        targets={[{ harness: "aider" }, { harness: "goose", providerModelId: picked, gateway: "litellm" }]}
        onTargetsChange={onTargetsChange}
      />,
    );
    await user.selectOptions(screen.getByRole("combobox", { name: "aider route" }), "owner_keys:cheaperinference");
    expect(onTargetsChange).toHaveBeenLastCalledWith([
      { harness: "aider", providerModelId: picked, gateway: "litellm" },
      { harness: "goose", providerModelId: picked, gateway: "litellm" },
    ]);
  });

  it("hides a provider entry an ordered peer cannot run, judged by that provider's model (Codex P1, PR 413 r3)", () => {
    const gooseWithoutCheaper: AgentRosterEntry = {
      ...twoProviderAgent("goose"),
      gatewayModels: {
        state: "gateway_proven",
        choices: [],
        freshness: "fresh",
        models: [model("vendor/smoke", { free: true })],
      },
    };
    render(
      <AgentSelector
        {...selectorRoster([twoProviderAgent("aider"), gooseWithoutCheaper])}
        targets={[
          { harness: "aider", providerModelId: "vendor/smoke", gateway: "litellm" },
          { harness: "goose", providerModelId: "vendor/smoke", gateway: "litellm" },
        ]}
        onTargetsChange={vi.fn()}
      />,
    );
    const route = screen.getByRole("combobox", { name: "aider route" });
    expect(within(route).queryByRole("option", { name: /CheaperInference/ })).toBeNull();
    expect(
      within(route).getByRole("option", { name: "OpenRouter · owner's key" }),
    ).toBeEnabled();
  });

  it("hides a provider entry with no selectable model (Codex P2, PR 413 r3)", () => {
    render(
      <AgentSelector
        {...selectorRoster([twoProviderAgent("goose", false)])}
        targets={[{ harness: "goose", providerModelId: "vendor/smoke", gateway: "litellm" }]}
        onTargetsChange={vi.fn()}
      />,
    );
    expect(
      within(screen.getByRole("combobox", { name: "goose route" })).queryByRole("option", {
        name: /CheaperInference/,
      }),
    ).toBeNull();
  });

  it("tells two same-labelled servers apart in the route dropdown (Codex P2, PR 413 r4)", () => {
    const OTHER = "sh-89abcdef-qwen-other";
    const base = studioAgent();
    const first = { ...studioEndpoint(null), serverKind: "unsloth_studio" as const };
    const twin: ModelEndpoint = {
      ...first,
      id: "89abcdef-0000-4000-8000-000000000002",
      models: [{ ...first.models[0]!, gatewayAlias: OTHER, harborModelName: `openai/${OTHER}` }],
    };
    render(
      <AgentSelector
        {...selectorRoster([
          {
            ...base,
            selfHostedModels: {
              ...base.selfHostedModels!,
              choices: [ALIAS, OTHER],
              models: [
                ...base.selfHostedModels!.models!,
                { ...base.selfHostedModels!.models![0]!, providerModelId: OTHER, harborModelName: `openai/${OTHER}` },
              ],
            },
          },
        ])}
        targets={[{ harness: "goose", providerModelId: ALIAS, gateway: "litellm" }]}
        onTargetsChange={vi.fn()}
        endpoints={[first, twin]}
      />,
    );
    const route = screen.getByRole("combobox", { name: "goose route" });
    expect(
      within(route).getAllByRole("option").map((option) => option.textContent),
    ).toEqual([
      "OpenRouter API key",
      "Unsloth Studio · studio box · 1a2b3c4d",
      "Unsloth Studio · studio box · 89abcdef",
    ]);
  });

  it("shares one settings editor across duplicate Studio targets", () => {
    const register = vi.fn();
    const endpoint = studioEndpoint({nativeContextLength: 262144, contextLength: 40553,
      parallelSlots: 4, ggufVariant: "UD-IQ1_M", speculativeDecoding: null, serverBuild: null});
    render(<AgentSelector {...selectorRoster([studioAgent()])}
      targets={[{harness: "goose", providerModelId: ALIAS, gateway: "litellm"},
        {harness: "goose", providerModelId: ALIAS, gateway: "litellm"}]}
      onTargetsChange={vi.fn()} endpoints={[endpoint]} onSetModelSampling={vi.fn()}
      onLoadStudioModel={vi.fn()} onUnloadStudioModel={vi.fn()}
      onLoadStudioProgress={vi.fn()} onStudioLoadSettled={vi.fn()} onModelSettingsReady={register} />);
    expect(screen.getAllByLabelText("Context length")).toHaveLength(1);
    expect(register).toHaveBeenCalledWith({endpointId: endpoint.id, gatewayAlias: ALIAS}, expect.any(Function));
  });

  it("renders the load form for a Studio model", () => {
    render(
      <AgentSelector
        {...selectorRoster([studioAgent()])}
        targets={[{ harness: "goose", providerModelId: ALIAS }]}
        onTargetsChange={vi.fn()}
        endpoints={[
          studioEndpoint({
            nativeContextLength: 262144,
            contextLength: 40553,
            parallelSlots: 4,
            ggufVariant: "UD-IQ1_M",
            speculativeDecoding: true,
            serverBuild: "b10840-58670d128",
          }),
        ]}
        onLoadStudioModel={vi.fn()}
        onUnloadStudioModel={vi.fn()}
        onLoadStudioProgress={vi.fn()}
        onStudioLoadSettled={vi.fn()}
      />,
    );
    expect(screen.getByLabelText(/context length/i)).toBeInTheDocument();
  });

  it("shows the sampling fields for any self-hosted model and saves through the action", async () => {
    const user = userEvent.setup();
    const onSetModelSampling = vi.fn(async () => {});
    const pending = vi.fn();
    // `loadOptions` null: a server kind with no load form still gets sampling.
    const endpoint = studioEndpoint(null);
    const withSampling: ModelEndpoint = {
      ...endpoint,
      models: endpoint.models.map((row) => ({
        ...row,
        sampling: { temperature: 0.6 },
        samplingFields: [
          {
            name: "temperature",
            label: "Temperature",
            description: "Randomness of each token choice.",
            kind: "float" as const,
            minimum: 0,
            maximum: 2,
            exclusiveMinimum: false,
            protocols: ["openai_compatible", "anthropic_compatible"],
          },
        ],
      })),
    };
    render(
      <AgentSelector
        {...selectorRoster([studioAgent()])}
        targets={[{ harness: "goose", providerModelId: ALIAS }]}
        onTargetsChange={vi.fn()}
        endpoints={[withSampling]}
        onSetModelSampling={onSetModelSampling}
        onModelSamplingPending={pending}
      />,
    );
    const form = screen.getByRole("form", { name: /^Sampling for / });
    const temperature = within(form).getByLabelText(/Temperature/);
    expect(temperature).toHaveValue("0.6");
    expect(screen.queryByLabelText(/context length/i)).toBeNull();
    await user.clear(temperature);
    await user.type(temperature, "1");
    expect(pending).toHaveBeenLastCalledWith(ALIAS, true, expect.any(String));
    await user.click(within(form).getByRole("button", { name: "Save sampling" }));
    expect(onSetModelSampling).toHaveBeenCalledWith(endpoint.id, ALIAS, {
      temperature: 1,
    });
  });

  it("re-checks endpoint state through onStudioLoadSettled when progress reads give up (PR 409 round 3)", async () => {
    vi.useFakeTimers();
    installFakeEventSource();
    const { Wrapper } = liveWrapper();
    const settled = vi.fn(async () => {});
    const onLoadStudioProgress = vi.fn(async () => {
      throw new Error("network blip");
    });
    render(
      <AgentSelector
        {...selectorRoster([studioAgent()])}
        targets={[{ harness: "goose", providerModelId: ALIAS }]}
        onTargetsChange={vi.fn()}
        endpoints={[
          studioEndpoint({
            nativeContextLength: 262144,
            contextLength: 40553,
            parallelSlots: 4,
            ggufVariant: "UD-IQ1_M",
            speculativeDecoding: true,
            serverBuild: null,
          }),
        ]}
        onLoadStudioModel={vi.fn(async () => ({
          state: "loading" as const,
          phase: null,
          fraction: null,
          bytesLoaded: null,
          bytesTotal: null,
          error: null,
          startedAt: null,
        }))}
        onUnloadStudioModel={vi.fn()}
        onLoadStudioProgress={onLoadStudioProgress}
        onStudioLoadSettled={settled}
      />,
      { wrapper: Wrapper },
    );
    fireEvent.click(screen.getByRole("button", { name: /^load$/i }));
    await vi.advanceTimersByTimeAsync(0);
    const [subject] = streamSubjects();
    expect(subject).toMatch(/^endpoints:/);
    // One change's read fails, and its retries after 1, 2 and 4 s fail too.
    await act(async () => { emitChange([subject!]); await vi.advanceTimersByTimeAsync(7_000); });
    expect(onLoadStudioProgress).toHaveBeenCalledTimes(4);
    expect(settled).toHaveBeenCalledWith("1a2b3c4d-0000-4000-8000-000000000001", expect.objectContaining({gatewayAlias: ALIAS}));
  });

  it("shows a Studio verification failure after terminal progress and stops following", async () => {
    vi.useFakeTimers();
    installFakeEventSource();
    const { Wrapper } = liveWrapper();
    const endpointId = "1a2b3c4d-0000-4000-8000-000000000001";
    const verificationError = "Could not read the Studio endpoint.";
    const onLoadStudioModel = vi.fn(async () => ({
      state: "loading" as const,
      phase: null,
      fraction: null,
      bytesLoaded: null,
      bytesTotal: null,
      error: null,
      startedAt: null,
    }));
    const onLoadStudioProgress = vi.fn(async () => ({
      state: "loaded" as const,
      phase: null,
      fraction: null,
      bytesLoaded: null,
      bytesTotal: null,
      error: null,
      startedAt: null,
    }));
    const onStudioLoadSettled = vi.fn(async () => {
      throw new Error(verificationError);
    });
    render(
      <AgentSelector
        {...selectorRoster([studioAgent()])}
        targets={[{ harness: "goose", providerModelId: ALIAS }]}
        onTargetsChange={vi.fn()}
        endpoints={[studioEndpoint({
          nativeContextLength: 262144,
          contextLength: 40553,
          parallelSlots: 4,
          ggufVariant: "UD-IQ1_M",
          speculativeDecoding: true,
          serverBuild: null,
        })]}
        onLoadStudioModel={onLoadStudioModel}
        onUnloadStudioModel={vi.fn()}
        onLoadStudioProgress={onLoadStudioProgress}
        onStudioLoadSettled={onStudioLoadSettled}
      />,
      { wrapper: Wrapper },
    );

    fireEvent.click(screen.getByRole("button", { name: /^load$/i }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(onLoadStudioModel).toHaveBeenCalledOnce();
    const [subject] = streamSubjects();
    expect(subject).toMatch(/^endpoints:/);
    await act(async () => {
      emitChange([subject!]);
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(onLoadStudioProgress).toHaveBeenCalledOnce();
    expect(onStudioLoadSettled).toHaveBeenCalledWith(endpointId, expect.objectContaining({gatewayAlias: ALIAS}));
    expect(screen.getByText(verificationError)).toBeVisible();
    expect(streamSubjects()).not.toContain(subject);
  });

  it("reports reload activity through onStudioLoadActive (PR 409 round 4)", async () => {
    vi.useFakeTimers();
    const active = vi.fn();
    render(
      <AgentSelector
        {...selectorRoster([studioAgent()])}
        targets={[{ harness: "goose", providerModelId: ALIAS }]}
        onTargetsChange={vi.fn()}
        endpoints={[
          studioEndpoint({
            nativeContextLength: 262144,
            contextLength: 40553,
            parallelSlots: 4,
            ggufVariant: "UD-IQ1_M",
            speculativeDecoding: true,
            serverBuild: null,
          }),
        ]}
        onLoadStudioModel={vi.fn(async () => ({
          state: "loading" as const,
          phase: null,
          fraction: null,
          bytesLoaded: null,
          bytesTotal: null,
          error: null,
          startedAt: null,
        }))}
        onUnloadStudioModel={vi.fn()}
        onLoadStudioProgress={vi.fn(async () => ({
          state: "loading" as const,
          phase: null,
          fraction: null,
          bytesLoaded: null,
          bytesTotal: null,
          error: null,
          startedAt: null,
        }))}
        onStudioLoadSettled={vi.fn()}
        onStudioLoadActive={active}
      />,
    );
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^load$/i }));
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(active).toHaveBeenCalledWith(ALIAS, true);
  });

  it("renders nothing for a plain (non-Studio) self-hosted model", () => {
    render(
      <AgentSelector
        {...selectorRoster([studioAgent()])}
        targets={[{ harness: "goose", providerModelId: ALIAS }]}
        onTargetsChange={vi.fn()}
        endpoints={[studioEndpoint(null)]}
        onLoadStudioModel={vi.fn()}
        onUnloadStudioModel={vi.fn()}
        onLoadStudioProgress={vi.fn()}
        onStudioLoadSettled={vi.fn()}
      />,
    );
    expect(screen.queryByLabelText(/context length/i)).toBeNull();
  });

  it("renders nothing when the endpoints prop or actions are omitted", () => {
    render(
      <AgentSelector
        {...selectorRoster([studioAgent()])}
        targets={[{ harness: "goose", providerModelId: ALIAS }]}
        onTargetsChange={vi.fn()}
      />,
    );
    expect(screen.queryByLabelText(/context length/i)).toBeNull();
  });
  it("keeps a providerless platform row listed under the platform key's source (Codex P2, PR 413 r14)", () => {
    const providerModelId = "vendor/unstamped";
    const unstamped = { ...model(providerModelId), provider: undefined };
    const agent: AgentRosterEntry = {
      ...openRouterAgent("goose", []),
      credentialProvider: undefined,
      satisfyingCredentialId: undefined,
      satisfyingCredentialSource: undefined,
      credentialChoices: undefined,
      modelCatalog: { state: "gateway_proven", choices: [] },
      gatewayModels: {
        state: "gateway_proven",
        choices: [],
        freshness: "fresh",
        models: [model("vendor/stamped"), unstamped],
      },
    };
    renderSelector([agent], [{ harness: "goose", providerModelId, gateway: "litellm" }]);

    // The selected row must not vanish behind the platform-key filter.
    expect(
      screen.getByRole("option", { name: new RegExp(`Display ${providerModelId}`) }),
    ).toBeVisible();
    expect(screen.queryByRole("option", { name: "Owner's key" })).toBeNull();
  });
});

describe("AgentSelector gateway-only harnesses (Codex, PR 421 r1)", () => {
  it("offers a harness whose native catalog expired when its gateway catalog is fresh", async () => {
    const base = openRouterAgent("aider");
    const agent: AgentRosterEntry = {
      ...base,
      routing: { ...base.routing, gatewaySmokeProven: true, gatewaySmokeModel: "openrouter/vendor/free" },
      modelCatalog: { state: "credential_derived", choices: [], models: [], freshness: "unavailable", reason: "cache_expired" },
      gatewayModels: { state: "gateway_proven", choices: [], freshness: "fresh", models: [model("vendor/free", { free: true })] },
    };
    const onTargetsChange = vi.fn();
    renderSelector([agent], [], onTargetsChange);
    expect(screen.getByRole("option", { name: "aider" })).not.toBeDisabled();

    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "aider");

    // Its own key stays on the card; the owner's list is there to pick, never taken for the person.
    expect(onTargetsChange).toHaveBeenCalledWith([
      { harness: "aider", credentialId: CREDENTIAL_ID, credentialSource: "byo_api_key" },
    ]);
  });
});

describe("AgentSelector maxTargets (ticket 421)", () => {
  it("maxTargets=1 replaces the target instead of adding a second", async () => {
    const onTargetsChange = vi.fn();
    renderSelector(
      [openRouterAgent("aider"), openRouterAgent("goose")],
      [initialTarget],
      onTargetsChange,
      undefined,
      1,
    );
    const harness = screen.getByRole("combobox", { name: "Harness" });
    expect((harness as HTMLSelectElement).value).toBe("aider");
    expect(screen.queryByText("Harness compatibility")).toBeNull();

    await userEvent.selectOptions(harness, "goose");

    expect(onTargetsChange).toHaveBeenCalledTimes(1);
    const next = onTargetsChange.mock.calls[0][0] as RunTargetSelection[];
    expect(next).toHaveLength(1);
    expect(next[0].harness).toBe("goose");
  });

  it("shows the empty harness picker once a capped target is removed", async () => {
    /** The selector is controlled; this wrapper keeps the targets it hands back. */
    function Stateful() {
      const [targets, setTargets] = useState<readonly RunTargetSelection[]>([
        initialTarget,
      ]);
      return (
        <AgentSelector
          {...selectorRoster([openRouterAgent("aider"), openRouterAgent("goose")])}
          targets={targets}
          onTargetsChange={setTargets}
          maxTargets={1}
        />
      );
    }
    render(<Stateful />);
    expect(
      (screen.getByRole("combobox", { name: "Harness" }) as HTMLSelectElement).value,
    ).toBe("aider");

    await userEvent.click(
      screen.getByRole("button", { name: "Remove aider target" }),
    );

    expect(
      (screen.getByRole("combobox", { name: "Harness" }) as HTMLSelectElement).value,
    ).toBe("");
  });

  it("judges a capped replacement against the peers, not the target it replaces (Codex, PR 421 r1)", async () => {
    const onTargetsChange = vi.fn();
    renderSelector(
      [openRouterAgent("aider"), openRouterAgent("goose", undefined, OTHER_CREDENTIAL_ID)],
      [initialTarget],
      onTargetsChange,
      undefined,
      1,
    );
    const goose = screen.getByRole("option", { name: "goose" });
    expect(goose).not.toBeDisabled();

    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "goose");

    expect(onTargetsChange).toHaveBeenCalledTimes(1);
    expect(onTargetsChange.mock.calls[0][0]).toEqual([
      expect.objectContaining({ harness: "goose", credentialId: OTHER_CREDENTIAL_ID }),
    ]);
  });

  it("replaces an incompatible loaded harness even when its refresh fails", async () => {
    const rows = [openRouterAgent("aider"), openRouterAgent("goose", undefined, OTHER_CREDENTIAL_ID)];
    const onTargetsChange = vi.fn();
    render(<AgentSelector
      {...selectorRoster(rows)}
      targets={[initialTarget]}
      onTargetsChange={onTargetsChange}
      onLoadAgentModels={vi.fn().mockRejectedValue(new Error("offline"))}
      maxTargets={1}
    />);

    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "goose");

    expect(onTargetsChange).toHaveBeenCalledWith([
      expect.objectContaining({ harness: "goose", credentialId: OTHER_CREDENTIAL_ID }),
    ]);
  });

  it("leaves the picker unlimited when maxTargets is omitted", () => {
    renderSelector([openRouterAgent("aider"), openRouterAgent("goose")], [
      initialTarget,
    ]);

    expect(screen.getByRole("combobox", { name: "Harness" })).toBeInTheDocument();
  });
});

describe("harness versions", () => {
  const versions = {
    versions: ["2.1.280", "2.1.279", "2.1.270"],
    newestVersion: "2.1.280",
    syncedAt: "2026-09-23T20:00:00Z",
  };
  const pickable = { ...openRouterAgent("claude-code"), harnessVersions: versions };
  const fixed = openRouterAgent("antigravity-cli");
  const card = { harness: "claude-code", providerModelId: "vendor/paid" };
  const renderSelector = (
    agents: readonly AgentRosterEntry[],
    targets: readonly RunTargetSelection[],
    onTargetsChange = vi.fn(),
  ) =>
    render(
      <AgentSelector
        {...selectorRoster(agents, targets)}
        targets={targets}
        onTargetsChange={onTargetsChange}
        pickHarnessVersions
      />,
    );

  it("shows no picker and no second card where picks are not forwarded (Codex, PR 491)", () => {
    render(<AgentSelector {...selectorRoster([pickable])} targets={[card]} onTargetsChange={vi.fn()} />);
    expect(screen.queryByRole("combobox", { name: /version/ })).toBeNull();
    expect(
      within(screen.getByRole("combobox", { name: "Harness" })).getByRole("option", {
        name: /claude-code — already selected/,
      }),
    ).toBeDisabled();
  });

  it("keeps one card while the release list is empty (Codex, PR 491)", () => {
    renderSelector(
      [{ ...pickable, harnessVersions: { versions: [], newestVersion: null, syncedAt: null } }],
      [card],
    );
    expect(
      within(screen.getByRole("combobox", { name: "Harness" })).getByRole("option", {
        name: /claude-code — already selected/,
      }),
    ).toBeDisabled();
  });

  it("opens a version field for a usable sign-in with no live release to list models for", async () => {
    const onTargetsChange = vi.fn();
    const native: AgentRosterEntry = {
      ...pickable,
      name: "codex",
      credentialProvider: "openai",
      credentialKinds: ["oauth_subscription"],
      satisfyingCredentialSource: "byo_oauth",
      harnessVersions: { versions: [], newestVersion: null, syncedAt: null },
      modelCatalog: {
        state: "credential_derived",
        userListed: true,
        freshness: "unavailable",
        reason: "listing_unsupported",
        choices: [],
        models: [],
      },
    };
    const user = userEvent.setup();
    const { rerender } = renderSelector([native], [], onTargetsChange);
    await user.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
    expect(onTargetsChange).toHaveBeenLastCalledWith([
      { harness: "codex", credentialId: native.satisfyingCredentialId, credentialSource: "byo_oauth" },
    ]);
    const next = onTargetsChange.mock.lastCall![0];
    rerender(<AgentSelector {...selectorRoster([native], next)} targets={next} onTargetsChange={onTargetsChange} pickHarnessVersions />);
    const picker = screen.getByRole("combobox", { name: "codex version" });
    expect(picker).toHaveValue("");
    await user.type(picker, "0.155.0");
    await user.keyboard("{Enter}");
    expect(onTargetsChange).toHaveBeenLastCalledWith([expect.objectContaining({ harnessVersion: "0.155.0" })]);
  });

  it("stops offering cards at the four versions a comparison holds (code review 834a36f00)", () => {
    const many = {
      ...pickable,
      harnessVersions: {
        ...versions,
        versions: ["2.1.280", "2.1.279", "2.1.278", "2.1.277", "2.1.276"],
      },
    };
    const four = ["2.1.280", "2.1.279", "2.1.278", "2.1.277"].map((harnessVersion) => ({
      ...card,
      harnessVersion,
    }));
    renderSelector([many], four);
    expect(
      within(screen.getByRole("combobox", { name: "Harness" })).getByRole("option", {
        name: /claude-code — already selected/,
      }),
    ).toBeDisabled();
  });

  it("counts a kept pick that aged out of the window as a release to compare (Codex, PR 499)", () => {
    const windowOfOne = { ...pickable, harnessVersions: { ...versions, versions: ["2.1.280"] } };
    renderSelector([windowOfOne], [{ ...card, harnessVersion: "2.1.279" }]);
    expect(
      within(screen.getByRole("combobox", { name: "Harness" })).getByRole("option", {
        name: /^claude-code/,
      }),
    ).toBeEnabled();
  });

  it("offers another card only while an unused release remains (Codex, PR 491 r3)", () => {
    const one = { ...pickable, harnessVersions: { ...versions, versions: ["2.1.280"] } };
    const { unmount } = renderSelector([one], [card]);
    expect(
      within(screen.getByRole("combobox", { name: "Harness" })).getByRole("option", {
        name: /claude-code — already selected/,
      }),
    ).toBeDisabled();
    unmount();

    const two = { ...pickable, harnessVersions: { ...versions, versions: ["2.1.280", "2.1.279"] } };
    renderSelector([two], [card, { ...card, harnessVersion: "2.1.279" }]);
    expect(
      within(screen.getByRole("combobox", { name: "Harness" })).getByRole("option", {
        name: /claude-code — already selected/,
      }),
    ).toBeDisabled();
  });

  it("leaves the surviving card on its own release after a removal (Codex, PR 491)", async () => {
    const onTargetsChange = vi.fn();
    renderSelector([pickable], [{ ...card, harnessVersion: "2.1.270" }, card], onTargetsChange);

    await userEvent.click(
      screen.getAllByRole("button", { name: "Remove claude-code target" })[0]!,
    );
    expect(onTargetsChange).toHaveBeenLastCalledWith([card]);
  });


  it("offers the harness's releases, newest first and shown by default", () => {
    renderSelector([pickable], [card]);
    const input = screen.getByRole<HTMLInputElement>("combobox", { name: "claude-code version" });
    const options = Array.from(input.list!.options, (option) => option.value);
    expect(options).toEqual(["2.1.280", "2.1.279", "2.1.270"]);
    expect(input).toHaveValue("2.1.280");
    expect(screen.getByText(/releases as of/)).toBeVisible();
  });

  it("puts a typed release on its card after editing the field", async () => {
    const onTargetsChange = vi.fn();
    const user = userEvent.setup();
    renderSelector([pickable], [card], onTargetsChange);
    const input = screen.getByRole("combobox", { name: "claude-code version" });

    await user.clear(input);
    await user.type(input, "2.1.270");
    expect(onTargetsChange).not.toHaveBeenCalled();
    await user.tab();
    expect(onTargetsChange).toHaveBeenLastCalledWith([
      { ...card, harnessVersion: "2.1.270" },
    ]);
  });

  it("shows no picker for a harness whose installer ignores the version", () => {
    renderSelector([fixed], [{ harness: "antigravity-cli", providerModelId: "vendor/paid" }]);
    expect(screen.queryByRole("combobox", { name: /version/ })).toBeNull();
  });

  it("says the list is unavailable when the catalog has no releases yet", () => {
    renderSelector(
      [{ ...pickable, harnessVersions: { versions: [], newestVersion: null, syncedAt: null } }],
      [card],
    );
    expect(screen.getByText(/Release list unavailable/)).toBeVisible();
  });

  it("adds a second card of a pickable harness for an A/B", async () => {
    const onTargetsChange = vi.fn();
    renderSelector([pickable, fixed], [{ ...card, harnessVersion: "2.1.279" }], onTargetsChange);
    const harness = screen.getByRole("combobox", { name: "Harness" });
    expect(
      within(harness).getByRole("option", { name: "claude-code" }),
    ).not.toBeDisabled();

    await userEvent.selectOptions(harness, "claude-code");
    expect(onTargetsChange).toHaveBeenLastCalledWith([
      { ...card, harnessVersion: "2.1.279" },
      card,
    ]);
  });

  it("keeps a harness that cannot pick a version to one card", () => {
    renderSelector([fixed], [{ harness: "antigravity-cli", providerModelId: "vendor/paid" }]);
    const harness = screen.getByRole("combobox", { name: "Harness" });
    expect(
      within(harness).getByRole("option", { name: /antigravity-cli — already selected/ }),
    ).toBeDisabled();
  });
});

describe("AgentSelector with a deferred roster", () => {
  // The list read's verdicts; only `loaded` agents have their full row yet.
  function renderLazy(
    agents: readonly AgentRosterEntry[],
    onLoadAgentModels: (name: string) => Promise<AgentRosterEntry>,
    loaded: readonly AgentRosterEntry[] = [],
  ) {
    const onTargetsChange = vi.fn();
    render(
      <AgentSelector
        agents={agents.map(verdictOf)}
        rows={new Map(loaded.map((agent) => [agent.name, agent]))}
        targets={[]}
        onTargetsChange={onTargetsChange}
        onLoadAgentModels={onLoadAgentModels}
      />,
    );
    return onTargetsChange;
  }

  it("adds a picked harness only once its full row arrives, with that row's default model", async () => {
    let resolve!: (agent: AgentRosterEntry) => void;
    const onLoadAgentModels = vi.fn(
      () => new Promise<AgentRosterEntry>((settle) => (resolve = settle)),
    );
    const onTargetsChange = renderLazy(
      [openRouterAgent("aider")],
      onLoadAgentModels,
    );

    await userEvent.setup().selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );

    expect(onLoadAgentModels).toHaveBeenCalledWith("aider", undefined);
    expect(screen.getByRole("status")).toHaveTextContent("loading aider models…");
    expect(onTargetsChange).not.toHaveBeenCalled();

    await act(async () => resolve(openRouterAgent("aider")));

    expect(onTargetsChange).toHaveBeenCalledTimes(1);
    expect(onTargetsChange.mock.calls[0]![0]).toEqual([
      expect.objectContaining({ harness: "aider", providerModelId: "vendor/free" }),
    ]);
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("names a failed plugin key when the full row has no selectable model", async () => {
    const failed: AgentRosterEntry = {
      ...openRouterAgent("langgraph", []),
      state: "unavailable",
      reason: "None of your API keys lists its models right now.",
      modelRoutes: [{
        provider: "anthropic",
        credentialId: OTHER_CREDENTIAL_ID,
        credentialLabel: "Work key",
        gateway: "litellm",
        catalog: { state: "gateway_proven", choices: [], freshness: "unavailable", reason: "credential_unusable" },
      }],
    };
    const onTargetsChange = renderLazy([openRouterAgent("langgraph")], vi.fn(async () => failed));
    await userEvent.setup().selectOptions(screen.getByRole("combobox", { name: "Harness" }), "langgraph");
    expect(await screen.findByRole("alert")).toHaveTextContent(/Work key.*No usable credential to list models/i);
    expect(onTargetsChange).not.toHaveBeenCalled();
  });

  it("says why a pick failed instead of adding a harness with no models", async () => {
    const onTargetsChange = renderLazy(
      [openRouterAgent("aider")],
      vi.fn(() => Promise.reject(new Error("roster unavailable"))),
    );

    await userEvent.setup().selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "aider: roster unavailable",
    );
    expect(onTargetsChange).not.toHaveBeenCalled();
  });

  it("adds both of two different harnesses picked before either row arrives", async () => {
    const pending = new Map<string, (agent: AgentRosterEntry) => void>();
    const onTargetsChange = vi.fn();
    function Harness() {
      const [targets, setTargets] = useState<readonly RunTargetSelection[]>([]);
      return (
        <AgentSelector
          agents={[openRouterAgent("aider"), openRouterAgent("trae-agent")].map(verdictOf)}
          rows={NO_ROWS}
          targets={targets}
          onTargetsChange={(next) => {
            onTargetsChange(next);
            setTargets(next);
          }}
          onLoadAgentModels={(name) =>
            new Promise<AgentRosterEntry>((settle) => pending.set(name, settle))
          }
        />
      );
    }
    render(<Harness />);
    const user = userEvent.setup();
    const harness = screen.getByRole("combobox", { name: "Harness" });

    await user.selectOptions(harness, "aider");
    await user.selectOptions(harness, "trae-agent");
    await act(async () => {
      pending.get("trae-agent")!(openRouterAgent("trae-agent"));
      pending.get("aider")!(openRouterAgent("aider"));
    });

    expect(onTargetsChange.mock.lastCall![0].map((t: RunTargetSelection) => t.harness)).toEqual(
      ["trae-agent", "aider"],
    );
  });

  it("keeps only the latest pick of a single-target selector", async () => {
    const pending = new Map<string, (agent: AgentRosterEntry) => void>();
    const onTargetsChange = vi.fn();
    render(
      <AgentSelector
        agents={[openRouterAgent("aider"), openRouterAgent("trae-agent")].map(verdictOf)}
          rows={NO_ROWS}
        targets={[]}
        onTargetsChange={onTargetsChange}
        maxTargets={1}
        onLoadAgentModels={(name) =>
          new Promise<AgentRosterEntry>((settle) => pending.set(name, settle))
        }
      />,
    );
    const user = userEvent.setup();
    const harness = screen.getByRole("combobox", { name: "Harness" });

    await user.selectOptions(harness, "aider");
    await user.selectOptions(harness, "trae-agent");
    await act(async () => pending.get("trae-agent")!(openRouterAgent("trae-agent")));
    await act(async () => pending.get("aider")!(openRouterAgent("aider")));

    expect(onTargetsChange).toHaveBeenCalledTimes(1);
    expect(onTargetsChange.mock.calls[0]![0]).toEqual([
      expect.objectContaining({ harness: "trae-agent" }),
    ]);
  });

  it("offers a deferred harness, then shows the refusal its full row carries", async () => {
    const onTargetsChange = renderLazy(
      [openRouterAgent("aider")],
      vi.fn(() =>
        Promise.resolve(
          openRouterAgent("aider", [
            model("vendor/gone", { available: false, reason: "provider_unavailable" }),
          ]),
        ),
      ),
    );
    expect(enabledHarnessOptions()).toEqual(["aider"]);

    await userEvent.setup().selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );

    expect(await screen.findByRole("alert")).toHaveTextContent(/^aider: /);
    expect(onTargetsChange).not.toHaveBeenCalled();
  });

  it("says a picked target's full read failed instead of rendering no model control", () => {
    render(
      <AgentSelector
        agents={[openRouterAgent("aider")].map(verdictOf)}
        rows={NO_ROWS}
        rowErrors={new Map([["aider", new Error("roster unavailable")]])}
        targets={[{ harness: "aider", providerModelId: "vendor/free" }]}
        onTargetsChange={vi.fn()}
        onLoadAgentModels={vi.fn()}
      />,
    );

    const card = within(screen.getByRole("list", { name: "Selected run targets" }));
    expect(card.getByRole("alert")).toHaveTextContent("aider: roster unavailable");
    expect(card.getByRole("button", { name: "Remove aider target" })).toBeEnabled();
  });

  it("lists a roster row this bundle cannot read, disabled, with its reason", () => {
    render(
      <AgentSelector
        agents={[openRouterAgent("aider")].map(verdictOf)}
        rows={NO_ROWS}
        unreadable={[
          { name: "future-agent", error: "routing.classification: Invalid option" },
        ]}
        targets={[]}
        onTargetsChange={vi.fn()}
        onLoadAgentModels={vi.fn()}
      />,
    );

    expect(
      screen.getByRole("option", {
        name: "future-agent — roster row unreadable: routing.classification: Invalid option",
      }),
    ).toBeDisabled();
    expect(enabledHarnessOptions()).toEqual(["aider"]);
  });

  it("re-reads a harness whose full row is already loaded, and adds it at once", async () => {
    const onLoadAgentModels = vi.fn(() => Promise.resolve(openRouterAgent("aider")));
    const onTargetsChange = renderLazy(
      [openRouterAgent("aider")],
      onLoadAgentModels,
      [openRouterAgent("aider")],
    );

    await userEvent.setup().selectOptions(
      screen.getByRole("combobox", { name: "Harness" }),
      "aider",
    );

    expect(onTargetsChange).toHaveBeenCalledTimes(1);
    expect(onLoadAgentModels).toHaveBeenCalledWith("aider", undefined);
  });
});

describe("stored CLI lists (main VM)", () => {
  const listed = (providerModelId: string) => ({
    ...model(providerModelId),
    harborModelName: `openai/${providerModelId}`,
    provider: "openai",
  });
  // The row `_native_catalog_for` sends for a codex sign-in's stored list.
  const codex = (
    catalog: Partial<AgentRosterEntry["modelCatalog"]>,
    extra: Partial<AgentRosterEntry> = {},
  ): AgentRosterEntry => ({
    name: "codex",
    state: "available",
    credentialProvider: "openai",
    credentialKinds: ["oauth_subscription", "api_key"],
    satisfyingCredentialId: CREDENTIAL_ID,
    satisfyingCredentialSource: "byo_oauth",
    routing: {
      classification: "subscription-cli",
      acceptedProviders: ["openai"],
      modelNameSeparator: "/",
      credentialChannel: "model_connection",
      evidenceFreshness: "fresh",
    },
    harnessVersions: {
      versions: ["0.159.3", "0.158.0"],
      newestVersion: "0.159.3",
      syncedAt: "2026-10-01T20:00:00Z",
    },
    modelCatalog: { state: "credential_derived", choices: [], userListed: true, ...catalog },
    ...extra,
  });
  const card: RunTargetSelection = {
    harness: "codex",
    providerModelId: "gpt-6.1-sol",
    credentialId: CREDENTIAL_ID,
    credentialSource: "byo_oauth",
  };
  const renderCard = (
    row: AgentRosterEntry,
    target: RunTargetSelection = card,
    onTargetsChange = vi.fn<(targets: readonly RunTargetSelection[]) => void>(),
  ) => {
    render(
      <AgentSelector
        agents={[verdictOf(row)]}
        rows={new Map([[cardRowKey(target), row]])}
        onLoadAgentModels={modelsFrom([row])}
        targets={[target]}
        onTargetsChange={onTargetsChange}
        pickHarnessVersions
      />,
    );
    return { onTargetsChange };
  };

  it("gives a card left with no model its sign-in's first model once the stored list lands (#1784 review)", () => {
    // What a switch onto a sign-in whose list is still being made leaves.
    const bare: RunTargetSelection = {
      harness: "codex", credentialId: CREDENTIAL_ID, credentialSource: "byo_oauth",
    };
    const onTargetsChange = vi.fn();
    /** The selector holding `bare` over `row`. */
    const view = (row: AgentRosterEntry) => (
      <AgentSelector
        agents={[verdictOf(row)]}
        rows={new Map([[cardRowKey(bare), row]])}
        onLoadAgentModels={modelsFrom([row])}
        targets={[bare]}
        onTargetsChange={onTargetsChange}
        pickHarnessVersions
      />
    );
    const { rerender } = render(view(codex({ freshness: "unavailable", reason: "listing", models: [] })));
    expect(onTargetsChange).not.toHaveBeenCalled();

    rerender(view(codex({ freshness: "fresh", models: [listed("gpt-6.1-sol"), listed("gpt-5.4")] })));

    expect(onTargetsChange).toHaveBeenLastCalledWith([{ ...bare, providerModelId: "gpt-6.1-sol" }]);
  });

  it("gives a card with no model the first model of a fresh list from another release (PR 2688 r4)", () => {
    const pinned: RunTargetSelection = {
      harness: "codex", harnessVersion: "0.158.0", credentialId: CREDENTIAL_ID, credentialSource: "byo_oauth",
    };
    const row = codex(
      {
        freshness: "fresh",
        listedRelease: "0.159.3",
        models: [listed("gpt-6.1-sol"), listed("gpt-5.4")],
        choices: ["gpt-6.1-sol", "gpt-5.4"],
      },
      { listedVersion: "0.158.0" },
    );
    const onTargetsChange = vi.fn();
    render(
      <AgentSelector
        agents={[verdictOf(row)]}
        rows={new Map([[cardRowKey(pinned), row]])}
        onLoadAgentModels={modelsFrom([row])}
        targets={[pinned]}
        onTargetsChange={onTargetsChange}
        pickHarnessVersions
      />,
    );

    expect(onTargetsChange).toHaveBeenLastCalledWith([{ ...pinned, providerModelId: "gpt-6.1-sol" }]);
  });

  it("keeps a pick the fresh stored list lacks instead of swapping in its first model (T14b)", () => {
    const { onTargetsChange } = renderCard(
      codex({ freshness: "fresh", models: [listed("gpt-5.4")], choices: ["gpt-5.4"] }),
    );
    const picks = onTargetsChange.mock.calls.flatMap(([targets]) =>
      targets.map((target) => target.providerModelId),
    );
    expect(picks).not.toContain("gpt-5.4");
  });

  it("shows a list being produced as listing, with no refresh until the deadline passes", () => {
    renderCard(
      codex(
        { freshness: "unavailable", reason: "listing", models: [] },
        { listingWait: { since: 0, stalled: false } },
      ),
    );

    expect(screen.getByText(/main VM is listing this sign-in's models/)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Refresh codex models" })).toBeNull();
  });

  it("offers no refresh models control on a good stored list", () => {
    renderCard(
      codex({ freshness: "fresh", models: [listed("gpt-6.1-sol")], choices: ["gpt-6.1-sol"] }),
    );
    expect(screen.queryByRole("button", { name: /refresh .*models/i })).toBeNull();
    expect(screen.queryByText("refresh models")).toBeNull();
  });

  it("says the main VM has not listed the sign-in once polling gives up", () => {
    renderCard(
      codex(
        { freshness: "unavailable", reason: "listing", models: [] },
        { listingWait: { since: 0, stalled: true } },
      ),
    );

    // The VM lists only its baked CLI, so the wait is the sign-in's, not a release's.
    expect(
      screen.getByText("The main VM has not listed this credential's codex models yet."),
    ).toBeVisible();
    expect(screen.queryByRole("button", { name: /refresh .*models/i })).toBeNull();
    expect(screen.queryByText("refresh models")).toBeNull();
  });

  it("shows no stall on a card whose own list is fresh while another sign-in waits (L5 review #2)", () => {
    renderCard(
      codex(
        { freshness: "fresh", models: [listed("gpt-6.1-sol")], choices: ["gpt-6.1-sol"] },
        { listingWait: { since: 0, stalled: true } },
      ),
    );

    expect(screen.queryByText(/has not listed this credential/)).toBeNull();
  });

  it("offers no refresh on a gateway-routed card", () => {
    renderCard(
      codex({ freshness: "fresh", models: [listed("gpt-6.1-sol")], choices: ["gpt-6.1-sol"] }),
      { ...card, gateway: "litellm", credentialId: "openai-api-key" },
    );

    expect(screen.queryByRole("button", { name: /refresh .*models/i })).toBeNull();
    expect(screen.queryByText("refresh models")).toBeNull();
  });

  it("shows a failed list's reason without a refresh action", () => {
    renderCard(
      codex({ freshness: "unavailable", reason: "listing_timed_out", models: [] }),
    );

    expect(screen.getByText(/could not list this sign-in's models/)).toBeVisible();
    expect(screen.queryByRole("button", { name: /refresh .*models/i })).toBeNull();
  });

  const pickWhileListing = (loads: AgentRosterEntry[]) => {
    const onLoadAgentModels = vi.fn();
    for (const row of loads) onLoadAgentModels.mockResolvedValueOnce(row);
    onLoadAgentModels.mockResolvedValue(loads.at(-1));
    const onTargetsChange = vi.fn();
    installFakeEventSource();
    const { Wrapper } = liveWrapper();
    const view = render(
      <Wrapper>
        <AgentSelector
          agents={[verdictOf(loads[0]!)]}
          rows={new Map()}
          onLoadAgentModels={onLoadAgentModels}
          targets={[]}
          onTargetsChange={onTargetsChange}
          pickHarnessVersions
        />
      </Wrapper>,
    );
    /** Unmount the selector and keep the tab's live stream mounted. */
    const unmountSelector = () => view.rerender(<Wrapper>{null}</Wrapper>);
    return { onLoadAgentModels, onTargetsChange, unmountSelector };
  };
  const listingRow = codex({ freshness: "unavailable", reason: "listing", models: [] });

  it("waits on a first-time sign-in's listing and adds the card once it lands", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const listedRow = codex({
        freshness: "fresh",
        models: [listed("gpt-6.1-sol")],
        choices: ["gpt-6.1-sol"],
      });
      const view = pickWhileListing([listingRow, listingRow, listedRow]);

      await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
      expect(await screen.findByText(/main VM is listing this sign-in's models/)).toBeVisible();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(60_000);
      });
      // The wait reads nothing until the sign-in's listing is stored.
      expect(view.onLoadAgentModels).toHaveBeenCalledTimes(1);
      const subjects = streamSubjects();
      expect(subjects).toEqual([expect.stringMatching(/^listings:/)]);
      await act(async () => {
        emitChange(subjects);
        await vi.advanceTimersByTimeAsync(1);
      });
      expect(view.onLoadAgentModels).toHaveBeenCalledTimes(2);
      await act(async () => {
        emitChange(subjects);
        await vi.advanceTimersByTimeAsync(1);
      });

      await waitFor(() =>
        expect(view.onTargetsChange).toHaveBeenLastCalledWith([
          expect.objectContaining({ harness: "codex", providerModelId: "gpt-6.1-sol" }),
        ]),
      );
      expect(view.onLoadAgentModels).toHaveBeenCalledTimes(3);
      expect(screen.queryByText(/main VM is listing/)).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("drops a pick's listing wait when the selector unmounts", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const view = pickWhileListing([listingRow]);

      await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
      expect(await screen.findByText(/main VM is listing this sign-in's models/)).toBeVisible();
      expect(streamSubjects()).toEqual([expect.stringMatching(/^listings:/)]);
      view.unmountSelector();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1);
      });
      expect(streamSubjects()).toEqual([]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("starts no listing wait when the selector unmounts during the pick's first read", async () => {
    let answer: (row: AgentRosterEntry) => void = () => undefined;
    const view = pickWhileListing([listingRow]);
    view.onLoadAgentModels.mockReset();
    view.onLoadAgentModels.mockReturnValueOnce(new Promise<AgentRosterEntry>((resolve) => { answer = resolve; }));
    view.onLoadAgentModels.mockResolvedValue(listingRow);

    await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
    view.unmountSelector();
    const reads = view.onLoadAgentModels.mock.calls.length;
    await act(async () => {
      answer(listingRow);
      await new Promise((resolve) => setTimeout(resolve, 10));
    });
    expect(streamSubjects()).toEqual([]);
    expect(view.onLoadAgentModels).toHaveBeenCalledTimes(reads);
  });

  it("says the main VM has not listed a first-time sign-in once the pick's wait runs out", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const view = pickWhileListing([listingRow]);

      await userEvent.selectOptions(screen.getByRole("combobox", { name: "Harness" }), "codex");
      await act(async () => {
        await vi.advanceTimersByTimeAsync(LISTING_DEADLINE_MS + 1);
      });

      expect(
        await screen.findByText(
          "codex: The main VM has not listed this credential's codex models yet.",
        ),
      ).toBeVisible();
      expect(view.onLoadAgentModels).toHaveBeenCalledTimes(1);
      expect(streamSubjects()).toEqual([]);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(60_000);
      });
      expect(view.onLoadAgentModels).toHaveBeenCalledTimes(1);
      expect(view.onTargetsChange).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("names the release a past pick's models were listed at", () => {
    const target = { ...card, harnessVersion: "0.158.0" };
    renderCard(
      codex(
        {
          freshness: "fresh",
          models: [listed("gpt-6.1-sol")],
          choices: ["gpt-6.1-sol"],
          listedRelease: "0.159.3",
        },
        { listedVersion: "0.158.0" },
      ),
      target,
    );

    expect(screen.getByText("models listed at codex 0.159.3")).toBeVisible();
  });

  it("leaves a required tier unset until one is picked", async () => {
    const user = userEvent.setup();
    const effort = {
      name: "reasoning_effort",
      kind: "enum" as const,
      choices: ["high", "low", "medium"],
      source: "cli_flag" as const,
      catalogField: "efforts",
      required: true,
    };
    const flash = { ...listed("gemini-3.8-flash"), efforts: ["high", "medium", "low"] };
    const target = { ...card, providerModelId: "gemini-3.8-flash" };
    const { onTargetsChange } = renderCard(
      codex(
        { freshness: "fresh", models: [flash], choices: ["gemini-3.8-flash"] },
        { launchOptions: [effort] },
      ),
      target,
    );

    const select = await screen.findByRole("combobox", { name: "codex reasoning effort" });
    expect(within(select).queryByRole("option", { name: /model default/ })).toBeNull();
    expect(select).toHaveValue("");
    expect(onTargetsChange).not.toHaveBeenCalledWith([
      expect.objectContaining({ options: expect.anything() }),
    ]);
    await user.selectOptions(select, "low");
    expect(onTargetsChange).toHaveBeenLastCalledWith([
      expect.objectContaining({ options: { reasoning_effort: "low" } }),
    ]);
  });

  it("names no release when the list is the pick's own", () => {
    renderCard(
      codex({
        freshness: "fresh",
        models: [listed("gpt-6.1-sol")],
        choices: ["gpt-6.1-sol"],
        listedRelease: "0.159.3",
      }),
    );

    expect(screen.queryByText(/models listed at/)).toBeNull();
  });

  it("offers no refresh for a catalog the main VM does not store", () => {
    renderCard({
      ...openRouterAgent("aider"),
      modelCatalog: { state: "credential_derived", choices: [], freshness: "unavailable", reason: "provider_unavailable" },
    }, initialTarget);

    expect(screen.queryByRole("button", { name: /Refresh .* models/ })).toBeNull();
  });

  it("keeps a model the picked release does not list, and Run names it (T14b)", async () => {
    const target = { ...card, harnessVersion: "0.158.0" };
    const row = codex(
      { freshness: "fresh", models: [listed("gpt-5.4"), listed("gpt-5.4-mini")], choices: ["gpt-5.4", "gpt-5.4-mini"] },
      { listedVersion: "0.158.0" },
    );
    const { onTargetsChange } = renderCard(row, target);

    await act(async () => new Promise((settle) => setTimeout(settle, 20)));
    expect(onTargetsChange).not.toHaveBeenCalled();
    expect(runTargetRefusal([row], [target])).toBe(
      "codex 0.158.0 does not offer gpt-6.1-sol with this credential; pick a model it lists.",
    );
    // The dropdown shows the kept model, not a listed one it cannot select (PR 2688 r1).
    const select = screen.getByLabelText("codex model") as HTMLSelectElement;
    expect(select.value).toBe("gpt-6.1-sol");
    const kept = within(select).getByRole("option", { name: /gpt-6\.1-sol/ });
    expect(kept).toHaveProperty("disabled", true);
    // The release's own whole list proves the absence, so the option says so (PR 2707 r1).
    expect(kept.textContent).toMatch(/— not offered$/);
  });

  it("shows a kept model another release's list lacks without calling it not offered (PR 2700 follow-up)", async () => {
    const target = { ...card, harnessVersion: "0.158.0" };
    const row = codex(
      { freshness: "fresh", models: [listed("gpt-5.4")], choices: ["gpt-5.4"], listedRelease: "0.159.3" },
      { listedVersion: "0.158.0" },
    );
    renderCard(row, target);

    await act(async () => new Promise((settle) => setTimeout(settle, 20)));
    // Another release's list proves nothing at 0.158.0, so Run does not refuse the pick.
    expect(runTargetRefusal([row], [target])).toBeNull();
    const select = screen.getByLabelText("codex model") as HTMLSelectElement;
    const kept = within(select).getByRole("option", { name: /gpt-6\.1-sol/ });
    expect(kept).toHaveProperty("disabled", true);
    expect(kept.textContent).not.toMatch(/not offered/);
  });

  it("keeps a model the picked release also lists", async () => {
    const target = { ...card, harnessVersion: "0.158.0" };
    const { onTargetsChange } = renderCard(
      codex(
        { freshness: "fresh", models: [listed("gpt-5.4"), listed("gpt-6.1-sol")], choices: ["gpt-5.4", "gpt-6.1-sol"] },
        { listedVersion: "0.158.0" },
      ),
      target,
    );

    await act(async () => new Promise((settle) => setTimeout(settle, 20)));
    expect(onTargetsChange).not.toHaveBeenCalled();
  });
});

describe("AgentSelector with a native choice from another provider (grok-build, 2026-10-19)", () => {
  const OPENROUTER_ID = "88888888-8888-4888-8888-888888888888";
  const XAI_ID = "99999999-9999-4999-8999-999999999999";
  const grokModel = {
    ...model("grok-4.7"),
    harborModelName: "xai/grok-4.7",
    provider: undefined,
    price: null,
    efforts: ["xhigh", "high", "medium", "low"],
    defaultEffort: "high",
  };
  // The roster's primary route is OpenRouter (grok-build runs OpenRouter models
  // too); the xAI sign-in arrives only as a credential choice, as production serves it.
  const grok: AgentRosterEntry = {
    ...openRouterAgent("grok-build", [model("vendor/paid")], OPENROUTER_ID),
    credentialChoices: [
      {
        credentialId: XAI_ID,
        provider: "xai",
        kind: "oauth_subscription",
        source: "byo_oauth",
        label: "xAI",
        preferred: true,
        defaultMaxConcurrency: 2,
        modelCatalog: {
          state: "credential_derived",
          choices: ["xai/grok-4.7"],
          freshness: "fresh",
          models: [grokModel],
          observedAt: "2026-10-19T17:02:03Z",
          providerTotal: 1,
          truncated: false,
          userListed: true,
        },
      },
    ],
  };
  const vault: Credential[] = [
    {
      id: OPENROUTER_ID,
      provider: "openrouter",
      kind: "api_key",
      label: "OpenRouter",
      fingerprint: "fp-or",
      hint: "sk-or-…",
      credentialSource: "byo_api_key",
      health: "valid",
      usable: true,
      isDefault: true,
      createdAt: "2026-08-26T00:00:00Z",
    },
    {
      id: XAI_ID,
      provider: "xai",
      kind: "oauth_subscription",
      label: "xAI",
      fingerprint: "fp-xai",
      hint: "auth.json",
      credentialSource: "byo_oauth",
      health: "valid",
      usable: true,
      isDefault: false,
      createdAt: "2026-10-19T17:00:32Z",
    },
  ];
  /** The selector holding its own targets, starting on the OpenRouter key. */
  function Stateful({
    onChange,
  }: {
    onChange: (targets: readonly RunTargetSelection[]) => void;
  }) {
    const [targets, setTargets] = useState<readonly RunTargetSelection[]>([
      {
        harness: "grok-build",
        providerModelId: "vendor/paid",
        credentialId: OPENROUTER_ID,
        credentialSource: "byo_api_key",
      },
    ]);
    return (
      <AgentSelector
        {...selectorRoster([grok])}
        targets={targets}
        onTargetsChange={(next) => {
          onChange(next);
          setTargets(next);
        }}
        credentials={vault}
      />
    );
  }
  /** grok-build's Credential / route dropdown. */
  const route = () => screen.getByRole("combobox", { name: "grok-build route" });

  it("offers the xAI sign-in beside the OpenRouter key and moves the target onto it", async () => {
    const onChange = vi.fn();
    render(<Stateful onChange={onChange} />);
    expect(
      within(route()).getByRole("option", { name: "OpenRouter — OpenRouter API key" }),
    ).toBeVisible();
    const xai = within(route()).getByRole("option", { name: /^xAI — xAI/ });
    expect(xai).toBeEnabled();

    await userEvent.selectOptions(route(), XAI_ID);
    expect(onChange).toHaveBeenLastCalledWith([
      expect.objectContaining({
        harness: "grok-build",
        providerModelId: "grok-4.7",
        credentialId: XAI_ID,
        credentialSource: "byo_oauth",
      }),
    ]);
    expect(route()).toHaveValue(XAI_ID);
  });

  it("lets the launch through on the xAI sign-in and its own model", () => {
    const onXai: RunTargetSelection = {
      harness: "grok-build",
      providerModelId: "grok-4.7",
      credentialId: XAI_ID,
      credentialSource: "byo_oauth",
    };
    expect(runTargetRefusal([grok], [onXai], undefined, vault)).toBeNull();
  });

  it("still launches on the OpenRouter key: the xAI choice caps only xAI rows", () => {
    const onOpenRouter: RunTargetSelection = {
      harness: "grok-build",
      providerModelId: "vendor/paid",
      credentialId: OPENROUTER_ID,
      credentialSource: "byo_api_key",
    };
    expect(runTargetRefusal([grok], [onOpenRouter], undefined, vault)).toBeNull();
  });

  it("keeps an OpenRouter model when switching back from the xAI sign-in", async () => {
    const onChange = vi.fn();
    render(<Stateful onChange={onChange} />);
    await userEvent.selectOptions(route(), XAI_ID);
    await userEvent.selectOptions(route(), OPENROUTER_ID);
    expect(onChange).toHaveBeenLastCalledWith([
      expect.objectContaining({
        harness: "grok-build",
        providerModelId: "vendor/paid",
        credentialId: OPENROUTER_ID,
        credentialSource: "byo_api_key",
      }),
    ]);
  });
});

describe("AgentSelector on the caller's own routes only", () => {
  const sharedModel = "inclusionai/ling-3.0-flash-fin:free";
  const claude: AgentRosterEntry = {
    name: "claude-code",
    state: "available",
    credentialProvider: "anthropic",
    credentialKinds: ["oauth_subscription", "api_key"],
    satisfyingCredentialId: CREDENTIAL_ID,
    satisfyingCredentialSource: "byo_oauth",
    routing: {
      classification: "subscription-cli",
      routingMechanism: "external_cli",
      acceptedProviders: ["anthropic"],
      modelNameSeparator: "/",
      credentialChannel: "model_connection",
      sourceSha256: "claude-proof",
      gatewaySmokeProven: true,
      gatewaySmokeModel: `openrouter/${sharedModel}`,
      evidenceFreshness: "fresh",
    },
    modelCatalog: { state: "credential_derived", choices: [sharedModel] },
  };

  it("offers the viewer's own sign-in but never the platform key, as a plugin pick needs", () => {
    render(
      <AgentSelector
        {...selectorRoster([claude])}
        targets={[{ harness: claude.name, providerModelId: sharedModel, credentialId: CREDENTIAL_ID, credentialSource: "byo_oauth" }]}
        onTargetsChange={vi.fn()}
        ownRoutesOnly
      />,
    );

    const route = screen.getByRole("combobox", { name: "claude-code route" });
    expect(within(route).getByRole("option", { name: "Anthropic OAuth subscription" })).toBeVisible();
    expect(within(route).queryByRole("option", { name: /owner's key/ })).toBeNull();
  });

  it("holds a saved platform-key pick on a disabled prompt to choose the viewer's own", () => {
    render(
      <AgentSelector
        {...selectorRoster([claude])}
        targets={[{ harness: claude.name, providerModelId: sharedModel, gateway: "litellm" }]}
        onTargetsChange={vi.fn()}
        ownRoutesOnly
      />,
    );

    const route = screen.getByRole("combobox", { name: "claude-code route" });
    expect(within(route).getByRole("option", { name: "choose your API key or sign-in…" })).toBeDisabled();
    expect(within(route).queryByRole("option", { name: /owner's key/ })).toBeNull();
  });
});

describe("AgentSelector vanished self-hosted alias route retention", /** Keeps self-hosted picks off unrelated owner-key routes during rotation. */ () => {
  it("keeps a rotated self-hosted alias on its bound server route instead of an owner key", () => {
    const epId = "1a2b3c4d-0000-4000-8000-000000000001";
    const oldAlias = "sh-1a2b3c4d-qwen3-8b-gguf";
    const newAlias = "sh-1a2b3c4d-qwen3-8b-gguf-v2";
    /** Build the synthetic Studio endpoint serving *alias*. */
    const makeEp = (alias: string) => ({
      id: epId,
      label: "Studio Box A",
      access: "public_url" as const,
      serverKind: "unsloth_studio" as const,
      hasUpstreamKey: true,
      anthropicDialect: true,
      status: "connected" as const,
      createdAt: "2026-12-26T12:00:00Z",
      models: [{
        modelId: "unsloth/Qwen3-8B-GGUF",
        displayName: "Qwen3-8B-GGUF",
        gatewayAlias: alias,
        harborModelName: `openai/${alias}`,
        supportsTools: true,
        supportsVision: false,
        supportsReasoning: true,
        contextLength: 32768,
        loaded: true,
        modelFormat: "gguf",
        quantization: "Q4_K_M",
        declaredQuantization: null,
        quantizationSource: "probed" as const,
        quantizationUnrecognized: false,
        trainingContextLength: 131072,
        parameterCount: null,
        sizeBytes: null,
        parallelSlots: 1,
        speculativeDecoding: false,
        serverBuild: "b5000",
        judgeCertified: true,
        seenAt: "2026-12-26T12:00:00Z",
        loadOptions: {
          requested: null,
          nativeContextLength: 131072,
          contextLength: 32768,
          parallelSlots: 1,
          ggufVariant: "Q4_K_M",
          speculativeDecoding: false,
          serverBuild: "b5000",
          settings: {},
        },
        sampling: null,
        samplingFields: [],
      }],
    });
    const hosted: AgentRosterEntry = {
      ...openRouterAgent("grok-build", [model("vendor/or-model")]),
      routing: { ...openRouterAgent("grok-build", []).routing, selfHostedSmokeProven: true },
      selfHostedModels: { state: "gateway_proven", freshness: "fresh", choices: [], models: [] },
    };
    const { rerender } = render(
      <AgentSelector
        {...selectorRoster([hosted])}
        endpoints={[makeEp(oldAlias)]}
        targets={[{ harness: "grok-build", providerModelId: oldAlias, gateway: "litellm" }]}
        onTargetsChange={vi.fn()}
      />,
    );
    rerender(
      <AgentSelector
        {...selectorRoster([hosted])}
        endpoints={[makeEp(newAlias)]}
        targets={[{ harness: "grok-build", providerModelId: oldAlias, gateway: "litellm" }]}
        onTargetsChange={vi.fn()}
      />,
    );
    const route = screen.getByRole("combobox", { name: "grok-build route" }) as HTMLSelectElement;
    expect(route.value).toBe(`self-hosted:endpoint:${epId}`);
    expect(route.selectedOptions[0]?.textContent).toContain("Studio Box A");
    expect(route.selectedOptions[0]?.textContent).not.toMatch(/OpenRouter|owner's key/i);
    expect(
      runTargetRefusal([hosted], [{ harness: "grok-build", providerModelId: oldAlias, gateway: "litellm" }]),
    ).toBe("The platform gateway is not available on this harness; pick another key.");
  });

  it("keeps an unbound vanished self-hosted alias off owner keys", () => {
    const oldAlias = "sh-1a2b3c4d-qwen3-8b-gguf";
    const hosted: AgentRosterEntry = {
      ...openRouterAgent("grok-build", [model("vendor/or-model")]),
      routing: { ...openRouterAgent("grok-build", []).routing, selfHostedSmokeProven: true },
      selfHostedModels: { state: "gateway_proven", freshness: "fresh", choices: [], models: [] },
    };
    render(
      <AgentSelector
        {...selectorRoster([hosted])}
        endpoints={[]}
        targets={[{ harness: "grok-build", providerModelId: oldAlias, gateway: "litellm" }]}
        onTargetsChange={vi.fn()}
      />,
    );
    const route = screen.getByRole("combobox", { name: "grok-build route" }) as HTMLSelectElement;
    expect(route.value).toBe("self-hosted:unknown");
    expect(route.selectedOptions[0]?.textContent).toContain("Self-hosted");
    expect(route.selectedOptions[0]?.textContent).not.toMatch(/OpenRouter|owner's key/i);
    expect(
      runTargetRefusal([hosted], [{ harness: "grok-build", providerModelId: oldAlias, gateway: "litellm" }]),
    ).toBe("The platform gateway is not available on this harness; pick another key.");
    expect(
      runTargetRefusal(
        [{
          ...hosted,
          gatewayModels: {
            state: "gateway_proven",
            freshness: "fresh",
            truncated: true,
            choices: ["vendor/or-model"],
            models: [model("vendor/or-model")],
          },
        }],
        [{ harness: "grok-build", providerModelId: oldAlias, gateway: "litellm" }],
      ),
    ).toBe(`The platform gateway does not offer ${oldAlias}; pick a model it lists or another key.`);
  });
});
