import { act, cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";

import {
  MIN_CREDENTIAL_LENGTH,
  type AgentRosterEntry,
  type Credential,
  type CredentialOption,
  type CredentialUsage,
} from "@/contracts";
import * as fixtures from "@/data/fixtures";
import { providerOptionsFromRoster } from "@/lib/credential-catalog";
import { API_KEYS_GUIDE, CALL_MODELS_BLOCK } from "@/lib/guide-links";

import { ModuleInstance } from "../host";
import type { ActionMap, ModuleCapabilities } from "../types";
import { today } from "./balance-field";
import CredentialVault from "./module";
import { credentialVaultConfigSchema } from "./manifest";
import type { CredentialVaultConfig } from "./manifest";

/**
 * The vault module's own behaviour.
 *
 * The load-bearing test in this file is the first one, and it is worth saying
 * why it is phrased against the rendered HTML rather than against a prop: the
 * module cannot leak a secret it was never given, so what is actually being
 * pinned is that nobody later widens `Credential` with a field that would make
 * a leak possible. A test on `props.data` would pass forever while a
 * `debugValue` rendered into the page.
 */

const CAPS: ModuleCapabilities = { canWrite: true, canReview: true, isAdmin: true, isOwner: true };

function config(overrides: Partial<CredentialVaultConfig> = {}): CredentialVaultConfig {
  return credentialVaultConfigSchema.parse(overrides);
}

/**
 * A roster row is what tells the form a provider/kind pair is worth offering.
 * Only the fields `providerOptionsFromRoster` reads matter here; the rest of
 * `AgentRosterEntry` is model-catalog detail this module never touches.
 */
export function rosterEntry(
  name: string,
  credentialProvider: string,
  credentialKinds: AgentRosterEntry["credentialKinds"],
): AgentRosterEntry {
  return {
    name,
    state: "unavailable",
    credentialProvider,
    credentialKinds,
    routing: {
      classification: "unproven",
      acceptedProviders: [credentialProvider],
      credentialChannel: "undetermined",
      evidenceFreshness: "unavailable",
    },
    modelCatalog: { state: "unknown", choices: [] },
  };
}

function credential(overrides: Partial<Credential> = {}): Credential {
  return {
    id: "cred",
    provider: "openrouter",
    kind: "api_key",
    label: "a key",
    fingerprint: "metadata",
    hint: "sk-or-v1…safe",
    credentialSource: "byo_api_key",
    isDefault: false,
    health: "valid",
    usable: true,
    createdAt: "2026-08-24T12:00:00Z",
    ...overrides,
  };
}

const ROSTER: readonly AgentRosterEntry[] = [
  rosterEntry("claude-code", "anthropic", ["oauth_subscription", "api_key"]),
  rosterEntry("codex", "openai", ["oauth_subscription", "api_key"]),
  rosterEntry("gemini-cli", "google", ["oauth_subscription"]),
  rosterEntry("openrouter", "openrouter", ["api_key"]),
];

const OPTIONS: readonly CredentialOption[] = [
  { provider: "anthropic", label: "Anthropic", kinds: ["oauth_subscription", "api_key"], delivery: "native" },
  { provider: "google", label: "Google", kinds: ["oauth_subscription"], delivery: "native" },
  { provider: "openai", label: "OpenAI", kinds: ["oauth_subscription", "api_key"], delivery: "native" },
  { provider: "openrouter", label: "OpenRouter", kinds: ["api_key"], delivery: "direct" },
];

/** Stands in for `useVault`: after a check, the stored usage becomes the check's reply. */
function VaultHarness({
  credentials,
  credentialOptions,
  usage,
  vaultConfig,
  actions,
  capabilities = CAPS,
}: {
  credentials: readonly Credential[];
  credentialOptions: readonly CredentialOption[];
  usage: readonly CredentialUsage[];
  vaultConfig: CredentialVaultConfig;
  capabilities?: ModuleCapabilities;
  actions: Required<
    Pick<
      ActionMap,
      | "credentials.add"
      | "credentials.revoke"
      | "credentials.setDefault"
      | "credentials.update"
      | "credentials.tailnets"
      | "credentials.checkUsage"
      | "credentials.refreshModels"
      | "credentials.refreshCatalog"
      | "ui.openGuide"
    >
  >;
}) {
  const [stored, setStored] = useState(usage);
  return (
    <CredentialVault
      instanceId="cv"
      config={vaultConfig}
      data={{ credentials, credentialOptions, credentialUsage: stored }}
      actions={{
        ...actions,
        "credentials.checkUsage": async () => {
          const reported = await actions["credentials.checkUsage"]();
          if (reported) setStored(reported);
          return reported;
        },
      }}
      capabilities={capabilities}
    />
  );
}

/** Render the vault with the default fixtures, letting a test replace any input. */
function renderVault(
  credentials: readonly Credential[] = fixtures.credentials,
  overrides: Partial<CredentialVaultConfig> = {},
  actions: Partial<ActionMap> = {},
  offered: readonly CredentialOption[] | readonly AgentRosterEntry[] = OPTIONS,
  usage: readonly CredentialUsage[] = [],
  capabilities: ModuleCapabilities = CAPS,
) {
  const credentialOptions =
    offered.length > 0 && "name" in offered[0]
      ? providerOptionsFromRoster(offered as readonly AgentRosterEntry[]).map(
          (option) => ({ ...option, delivery: "native" }),
        )
      : (offered as readonly CredentialOption[]);
  const add = actions["credentials.add"] ?? vi.fn(async () => {});
  const revoke = actions["credentials.revoke"] ?? vi.fn(async () => {});
  const setDefault = actions["credentials.setDefault"] ?? vi.fn(async () => {});
  const update = actions["credentials.update"] ?? vi.fn(async () => {});
  const checkUsage = actions["credentials.checkUsage"] ?? vi.fn(async () => []);
  const refreshModels = actions["credentials.refreshModels"] ?? vi.fn(async () => []);
  const refreshCatalog = actions["credentials.refreshCatalog"] ?? vi.fn(async () => []);
  const openGuide = actions["ui.openGuide"] ?? vi.fn();
  const result = render(
    <VaultHarness
      credentials={credentials}
      credentialOptions={credentialOptions}
      usage={usage}
      vaultConfig={config(overrides)}
      capabilities={capabilities}
      actions={{
        "credentials.add": add,
        "credentials.revoke": revoke,
        "credentials.setDefault": setDefault,
        "credentials.update": update,
        "credentials.tailnets": actions["credentials.tailnets"] ?? vi.fn(async () => []),
        "credentials.checkUsage": checkUsage,
        "credentials.refreshModels": refreshModels,
        "credentials.refreshCatalog": refreshCatalog,
        "ui.openGuide": openGuide,
      }}
    />,
  );
  return { ...result, add, revoke, setDefault, update, checkUsage, refreshModels, refreshCatalog, openGuide };
}

/** Verify refresh-models status notices, error suppression on revoke, and button styles. */
function describeRefreshModels(): void {
  const listed = credential({ id: "lists", label: "codex key", provider: "openai", listsModels: true });
  const revoked = {
    ...listed,
    revokedAt: "2026-11-19T12:00:00Z",
    usable: false,
    health: "revoked" as const,
  };

  /** Build mock vault actions with an optional override for credentials.refreshModels. */
  function makeStubActions(refreshModels: () => Promise<never[]> = vi.fn().mockResolvedValue([])) {
    return {
      "credentials.add": vi.fn().mockResolvedValue(undefined),
      "credentials.revoke": vi.fn().mockResolvedValue(undefined),
      "credentials.setDefault": vi.fn().mockResolvedValue(undefined),
      "credentials.update": vi.fn().mockResolvedValue(undefined),
      "credentials.tailnets": vi.fn().mockResolvedValue([]),
      "credentials.checkUsage": vi.fn().mockResolvedValue([]),
      "credentials.refreshModels": refreshModels,
      "credentials.refreshCatalog": vi.fn().mockResolvedValue([]),
      "ui.openGuide": vi.fn(),
    };
  }

  /** Render listed, then rerender as revoked during refreshModels with caller outcome. */
  async function runRefreshAfterRevoke(shouldReject: boolean): Promise<void> {
    const user = userEvent.setup();
    const baseActions = makeStubActions();

    /** Rerender the row as revoked before either resolving empty or rejecting. */
    async function refreshAndRevoke(): Promise<never[]> {
      view.rerender(
        <VaultHarness
          credentials={[revoked]}
          credentialOptions={OPTIONS}
          usage={[]}
          vaultConfig={config({ allowModelsRefresh: true })}
          capabilities={CAPS}
          actions={baseActions}
        />,
      );
      if (shouldReject) {
        throw new Error("provider refused");
      }
      return [];
    }

    const view = render(
      <VaultHarness
        credentials={[listed]}
        credentialOptions={OPTIONS}
        usage={[]}
        vaultConfig={config({ allowModelsRefresh: true })}
        capabilities={CAPS}
        actions={makeStubActions(vi.fn(refreshAndRevoke))}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Refresh models for codex key" }));
    await user.click(screen.getByRole("button", { name: "Show revoked (1)" }));
    expect(screen.getByText("codex key")).toBeInTheDocument();
  }

  /** Verify empty-queue refresh notice disappears when the credential was revoked. */
  async function testHidesNoticeAfterRevoke(): Promise<void> {
    await runRefreshAfterRevoke(false);
    expect(screen.queryByText("No stored list to refresh.")).toBeNull();
  }

  /** Verify refresh error alert stays hidden when the credential was revoked. */
  async function testHidesAlertAfterRevoke(): Promise<void> {
    await runRefreshAfterRevoke(true);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByText("provider refused")).toBeNull();
  }

  /** Verify every rendered vault action button avoids ghost styling. */
  async function testVaultButtonsVisible(): Promise<void> {
    const user = userEvent.setup();
    const gone = credential({
      id: "gone",
      label: "old codex key",
      provider: "openai",
      listsModels: true,
      revokedAt: "2026-11-01T00:00:00Z",
      usable: false,
      health: "revoked",
    });
    renderVault([listed, gone], {
      allowUsageCheck: true,
      allowEdit: true,
      allowModelsRefresh: true,
      allowCatalogRefresh: true,
    });

    await user.click(screen.getByRole("button", { name: "Edit" }));
    await user.click(screen.getByRole("button", { name: /\+ Add credential/ }));

    for (const button of screen.getAllByRole("button")) {
      expect(button.className).not.toContain("bg-transparent");
      expect(button.className).not.toContain("border-transparent");
    }
  }

  it("hides the empty-list notice once refreshing a stale row reveals it was revoked", testHidesNoticeAfterRevoke);
  it("suppresses refresh error alerts once refreshing a stale row reveals it was revoked", testHidesAlertAfterRevoke);
  it("styles every vault action as a visible button instead of ghost text", testVaultButtonsVisible);
}

describe("refresh models", describeRefreshModels);

describe("what the vault shows", () => {
  it("hides check usage until the layout asks, and then checks once", async () => {
    const interval = vi.spyOn(global, "setInterval");
    renderVault([credential()]);
    expect(screen.queryByRole("button", { name: "Check usage" })).not.toBeInTheDocument();

    cleanup();
    const user = userEvent.setup();
    const checkUsage = vi.fn(async () => [
      {
        credentialId: "cred",
        status: "ok" as const,
        detail: "",
        windows: [
          {
            label: "5h",
            usedPercent: 6,
            remainingPercent: 94,
            resetsAt: "2026-11-05T18:59:59.000Z",
          },
        ],
        checkedAt: "2026-11-05T18:00:00.000Z",
      },
      {
        credentialId: "other",
        status: "ok" as const,
        detail: "",
        windows: [
          {
            label: "week",
            usedPercent: 21,
            remainingPercent: 79,
            resetsAt: "2026-11-08T01:53:09.930Z",
          },
        ],
        checkedAt: "2026-11-05T18:00:00.000Z",
      },
      {
        credentialId: "hf",
        status: "unsupported" as const,
        detail: "This key proves the Hugging Face account. It does not report credits.",
        windows: [],
        checkedAt: "2026-11-05T18:00:00.000Z",
      },
    ]);
    renderVault(
      [
        credential(),
        credential({
          id: "other",
          label: "grok",
          provider: "xai",
          kind: "oauth_subscription",
        }),
        credential({
          id: "hf",
          label: "hf",
          provider: "huggingface",
          kind: "api_key",
        }),
      ],
      { allowUsageCheck: true },
      { "credentials.checkUsage": checkUsage },
    );

    const names = screen.getAllByRole("button").map((button) => button.textContent);
    expect(names.indexOf("Check usage")).toBeLessThan(names.indexOf("+ Add credential"));

    await user.click(screen.getByRole("button", { name: "Check usage" }));

    expect(checkUsage).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/5h 94% left/)).toBeInTheDocument();
    expect(screen.getByText(/week 79% left/)).toBeInTheDocument();
    expect(screen.getByText(/does not report credits/)).toBeInTheDocument();
    expect(screen.getByText("Checked 3 · 1 has no usage read")).toBeInTheDocument();
    // Fire every interval set so far (jsdom sets one for animation frames): none may
    // read usage again, so a poll fails here however its timer is named.
    for (const [callback] of interval.mock.calls) {
      if (typeof callback === "function") await act(async () => callback());
    }
    expect(checkUsage).toHaveBeenCalledTimes(1);
    interval.mockRestore();
  });

  it("keeps the previous allowance when the next check fails", async () => {
    const user = userEvent.setup();
    const checkUsage = vi
      .fn()
      .mockResolvedValueOnce([
        {
          credentialId: "cred",
          status: "ok" as const,
          detail: "",
          windows: [
            {
              label: "5h",
              usedPercent: 6,
              remainingPercent: 94,
            },
          ],
          checkedAt: "2026-11-05T18:00:00.000Z",
        },
      ])
      .mockRejectedValueOnce(new Error("The provider did not answer."));
    renderVault(
      [credential()],
      { allowUsageCheck: true },
      { "credentials.checkUsage": checkUsage },
    );

    await user.click(screen.getByRole("button", { name: "Check usage" }));
    expect(screen.getByText(/5h 94% left/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Check usage" }));

    // Replaced only by a check that answers, as the stored read is server-side.
    expect(screen.getByText(/5h 94% left/)).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "The provider did not answer.",
    );
  });

  it("shows the stored check without a click until the server drops it", async () => {
    const stored = {
      credentialId: "cred",
      status: "ok" as const,
      detail: "",
      windows: [{ label: "5h", usedPercent: 6, remainingPercent: 94 }],
      checkedAt: "2026-11-05T18:00:00.000Z",
    };
    const checkUsage = vi.fn(async () => []);
    const actions = {
      "credentials.add": vi.fn(async () => {}),
      "credentials.revoke": vi.fn(async () => {}),
      "credentials.setDefault": vi.fn(async () => {}),
      "credentials.update": vi.fn(async () => {}),
      "credentials.tailnets": vi.fn(async () => []),
      "credentials.checkUsage": checkUsage,
      "credentials.refreshModels": vi.fn(async () => []),
      "credentials.refreshCatalog": vi.fn(async () => []),
      "ui.openGuide": vi.fn(),
    };
    const view = render(
      <CredentialVault
        instanceId="cv"
        config={config({ allowUsageCheck: true })}
        data={{
          credentials: [credential()],
          credentialOptions: OPTIONS,
          credentialUsage: [stored],
        }}
        actions={actions}
        capabilities={CAPS}
      />,
    );
    expect(screen.getByText(/5h 94% left/)).toBeInTheDocument();
    expect(checkUsage).not.toHaveBeenCalled();

    // A replaced secret: the server's stored list no longer carries the read.
    view.rerender(
      <CredentialVault
        instanceId="cv"
        config={config({ allowUsageCheck: true })}
        data={{
          credentials: [credential({ fingerprint: "replaced" })],
          credentialOptions: OPTIONS,
          credentialUsage: [],
        }}
        actions={actions}
        capabilities={CAPS}
      />,
    );

    expect(screen.queryByText(/5h 94% left/)).not.toBeInTheDocument();
  });

  it("does not round a sliver of allowance to empty or full", async () => {
    const user = userEvent.setup();
    const checkUsage = vi.fn(async () => [
      {
        credentialId: "cred",
        status: "ok" as const,
        detail: "",
        windows: [
          { label: "5h", usedPercent: 99.6, remainingPercent: 0.4 },
          { label: "week", usedPercent: 0.4, remainingPercent: 99.6 },
        ],
        checkedAt: "2026-11-05T18:00:00.000Z",
      },
    ]);
    renderVault([credential()], { allowUsageCheck: true }, {
      "credentials.checkUsage": checkUsage,
      "ui.openGuide": vi.fn(),
    });
    await user.click(screen.getByRole("button", { name: "Check usage" }));
    expect(screen.getByText(/5h <1% left/)).toBeInTheDocument();
    expect(screen.getByText(/week >99% left/)).toBeInTheDocument();
    expect(screen.queryByText(/5h 0% left/)).not.toBeInTheDocument();
    expect(screen.queryByText(/week 100% left/)).not.toBeInTheDocument();
  });

  it("hides allowance on a revoked credential with the same fingerprint", async () => {
    const user = userEvent.setup();
    const checkUsage = vi.fn(async () => [
      {
        credentialId: "cred",
        status: "ok" as const,
        detail: "",
        windows: [{ label: "5h", usedPercent: 6, remainingPercent: 94 }],
        checkedAt: "2026-11-05T18:00:00.000Z",
      },
    ]);
    const view = renderVault(
      [credential()],
      { allowUsageCheck: true },
      { "credentials.checkUsage": checkUsage },
    );
    await user.click(screen.getByRole("button", { name: "Check usage" }));
    expect(screen.getByText(/5h 94% left/)).toBeInTheDocument();

    view.rerender(
      <CredentialVault
        instanceId="cv"
        config={config({ allowUsageCheck: true })}
        data={{
          credentials: [
            credential({
              revokedAt: "2026-11-06T00:00:00Z",
              usable: false,
              health: "revoked",
            }),
          ],
          credentialOptions: OPTIONS,
          credentialUsage: [
            {
              credentialId: "cred",
              status: "ok",
              detail: "",
              windows: [{ label: "5h", usedPercent: 6, remainingPercent: 94 }],
              checkedAt: "2026-11-05T18:00:00.000Z",
            },
          ],
        }}
        actions={{
          "credentials.add": vi.fn(async () => {}),
          "credentials.revoke": vi.fn(async () => {}),
          "credentials.setDefault": vi.fn(async () => {}),
          "credentials.update": vi.fn(async () => {}),
          "credentials.tailnets": vi.fn(async () => []),
          "credentials.checkUsage": checkUsage,
          "credentials.refreshModels": vi.fn(async () => []),
          "credentials.refreshCatalog": vi.fn(async () => []),
          "ui.openGuide": vi.fn(),
        }}
        capabilities={CAPS}
      />,
    );
    await user.click(screen.getByRole("button", { name: /Show revoked/ }));

    expect(screen.queryByText(/5h 94% left/)).not.toBeInTheDocument();
  });

  it("lets the owner explicitly make a runnable credential the path default", async () => {
    const user = userEvent.setup();
    const setDefault = vi.fn(async () => {});
    renderVault([credential()], {}, { "credentials.setDefault": setDefault });

    await user.click(screen.getByRole("button", { name: "Make default" }));

    expect(setDefault).toHaveBeenCalledWith("cred");
  });

  it("labels a designated default without offering to designate it again", () => {
    renderVault([credential({ isDefault: true })]);

    expect(screen.getByText("default")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Make default" })).toBeNull();
  });

  it("shows a saved key's own gateway lines, and none on a revoked row", async () => {
    const gatewayEnv = {
      OPENAI_API_KEY: "<your SE key>",
      OPENAI_BASE_URL: "https://gateway.example/k/oai_main/v1",
    };
    renderVault([
      credential({ label: "oai_main", gatewayEnv }),
      credential({ id: "revoked", label: "old_key", gatewayEnv, revokedAt: "2026-11-09T00:00:00Z" }),
    ]);

    await userEvent.setup().click(screen.getByText("call models on this key with an SE key"));

    expect(screen.getByText(/export OPENAI_BASE_URL=https:\/\/gateway\.example\/k\/oai_main\/v1/)).toBeInTheDocument();
    expect(screen.getAllByText("call models on this key with an SE key")).toHaveLength(1);
  });

  /** The button's click reaches the host callback, and its marker keeps Follow from replacing that guide. */
  it("asks the host to open the call-models guide from a button under the gateway lines", async () => {
    const gatewayEnv = {
      OPENAI_API_KEY: "<your SE key>",
      OPENAI_BASE_URL: "https://gateway.example/k/oai_main/v1",
    };
    const rows = [
      credential({ label: "oai_main", gatewayEnv }),
      credential({ id: "revoked", label: "old_key", gatewayEnv, revokedAt: "2026-11-09T00:00:00Z" }),
    ];
    const user = userEvent.setup();
    const { openGuide } = renderVault(rows);

    await user.click(screen.getByText("call models on this key with an SE key"));
    const button = screen.getByRole("button", { name: "How to call models" });
    // Marks a control that opens its guide itself, so Follow does not replace it with the row's own guide.
    expect(button).toHaveAttribute("data-docs-opens-guide");
    await user.click(button);

    expect(openGuide).toHaveBeenCalledTimes(1);
    expect(openGuide).toHaveBeenCalledWith(API_KEYS_GUIDE, CALL_MODELS_BLOCK);
  });

  /** Mounted through the real host, only the manifest's declared writes carry `ui.openGuide` to the button. */
  it("reaches the host's openGuide action through the manifest's declared writes", async () => {
    const openGuide = vi.fn();
    const gatewayEnv = { OPENAI_BASE_URL: "https://gateway.example/k/oai_main/v1" };
    const user = userEvent.setup();
    render(
      <ModuleInstance
        instance={{ instanceId: "vault", moduleId: "credential-vault", config: {} }}
        resources={{
          credentials: [credential({ label: "oai_main", gatewayEnv })],
          credentialOptions: OPTIONS,
          credentialUsage: [],
        }}
        actions={{ "ui.openGuide": openGuide }}
        capabilities={CAPS}
      />,
    );

    await user.click(await screen.findByText("call models on this key with an SE key"));
    await user.click(screen.getByRole("button", { name: "How to call models" }));

    expect(openGuide).toHaveBeenCalledWith(API_KEYS_GUIDE, CALL_MODELS_BLOCK);
  });

  it("renders the hint and never anything that could be a secret", () => {
    renderVault();

    expect(screen.getByText("sk-ant-…9c2f")).toBeInTheDocument();
    expect(screen.getByText("auth.json")).toBeInTheDocument();

    // The contract has no secret field; this is the assertion that keeps it
    // that way. `Credential` gaining one would have to survive a reviewer
    // reading this test.
    const rendered = document.body.textContent ?? "";
    for (const credential of fixtures.credentials) {
      expect(Object.keys(credential)).not.toContain("secret");
    }
    expect(rendered).not.toMatch(/sk-ant-[A-Za-z0-9_-]{16,}/);
  });

  it("never claims a BYO run is self-testing only or benchmark-ineligible", () => {
    renderVault();

    // The old copy asserted an eligibility tier the product does not have:
    // nothing filters a run out of a benchmark by credential source, and
    // marketplace delivery rules are unsettled. Pinned so it cannot come back.
    const rendered = document.body.textContent ?? "";
    expect(rendered).not.toMatch(/self-testing/i);
    expect(rendered).not.toMatch(/counted in a benchmark/i);
    expect(rendered).not.toMatch(/delivered against an RFQ/i);
  });

  it("says who funds the calls and what the platform meters", () => {
    renderVault();

    expect(screen.getByText(/Your credential funds the model calls/)).toBeInTheDocument();
    expect(screen.getByText("meters compute")).toBeInTheDocument();
    expect(
      screen.getByText(/recorded and receipted like any other run/),
    ).toBeInTheDocument();
  });

  it("keeps the cost claim to where a provider actually offers both paths", () => {
    renderVault();

    // "OAuth is the cheaper path for every provider here" was false:
    // OpenRouter is api_key-only and Google OAuth is stored-unsupported.
    const rendered = document.body.textContent ?? "";
    expect(rendered).not.toMatch(/cheaper path for every provider/i);
    expect(rendered).toMatch(/Where a\s+provider offers both/i);
  });

  it("shows an unusable credential disabled with its reason, not hidden", () => {
    renderVault();

    // Gemini's terms are unresearched (SPEC §5.3c). Hiding the row makes
    // "why can I not run this?" unanswerable, which is the support thread
    // §8.4a's derived-selector rule exists to prevent.
    expect(screen.getByText("gemini subscription")).toBeInTheDocument();
    expect(screen.getByText(/terms are unresearched/)).toBeInTheDocument();
  });

  it("says something useful when there is nothing stored", () => {
    renderVault([]);
    expect(screen.getByText(/No credentials stored/)).toBeInTheDocument();
    // The onboarding claim D14 exists to make, on the empty screen where it
    // is worth the most.
    expect(screen.getByText(/no balance to top up/)).toBeInTheDocument();
  });

  it("hides the tier notice when a host turns it off", () => {
    // Both directions, against a phrase the notice actually contains. This
    // asserted the absence of "cannot be delivered" until that claim was
    // removed from the copy -- at which point it passed whatever the flag
    // did, and stopped testing the flag at all. The never-returns tests above
    // are what keep the retired phrasing out; this one's only job is the
    // config toggle, so it has to fail when the toggle stops working.
    renderVault(fixtures.credentials, { showTierNotice: true });
    expect(screen.getByText("meters compute")).toBeInTheDocument();

    cleanup();

    renderVault(fixtures.credentials, { showTierNotice: false });
    expect(screen.queryByText("meters compute")).not.toBeInTheDocument();
  });
});

describe("adding a credential", () => {
  it("offers server-authored CheaperInference as API-key paste entry", async () => {
    const user = userEvent.setup();
    renderVault([], {}, {}, [
      {
        provider: "cheaperinference",
        label: "CheaperInference",
        kinds: ["api_key"],
        delivery: "litellm_byok",
      },
    ]);

    await user.click(screen.getByRole("button", { name: /Add credential/ }));

    expect(screen.getByLabelText("provider")).toHaveValue("cheaperinference");
    expect(screen.getByLabelText("kind")).toHaveValue("api_key");
    expect(screen.getByText("Paste your CheaperInference API key")).toBeVisible();
  });

  it("offers server-authored DeepSeek as API-key paste entry (460)", async () => {
    // 460's acceptance (a), the web half: this listing comes straight off
    // `credentialOptions` (the `/settings/credential-options` fixture) --
    // adding the `deepseek` row server-side is what makes it appear here.
    const user = userEvent.setup();
    renderVault([], {}, {}, [
      {
        provider: "deepseek",
        label: "DeepSeek",
        kinds: ["api_key"],
        delivery: "litellm_byok",
      },
    ]);

    await user.click(screen.getByRole("button", { name: /Add credential/ }));

    expect(screen.getByLabelText("provider")).toHaveValue("deepseek");
    expect(screen.getByLabelText("kind")).toHaveValue("api_key");
    expect(screen.getByText("sk-…", { exact: false })).toBeVisible();
  });

  it("offers the server-authored compute provider as a token paste entry", async () => {
    const user = userEvent.setup();
    renderVault([], {}, {}, [
      {
        provider: "huggingface",
        label: "Hugging Face",
        kinds: ["api_key"],
        delivery: "compute",
      },
    ]);

    await user.click(screen.getByRole("button", { name: /Add credential/ }));

    expect(screen.getByLabelText("provider")).toHaveValue("huggingface");
    expect(screen.getByLabelText("kind")).toHaveValue("api_key");
    expect(
      screen.getByText("Access token (hf_…) that can start Jobs", { exact: false }),
    ).toBeVisible();
    expect(
      screen.getByText(/used to start a run's machines on your own account/),
    ).toBeVisible();
    expect(screen.queryByText(/injected into runs/)).toBeNull();
    expect(
      screen.getByText(/A compute credential is the exception/),
    ).toBeVisible();
  });

  it("says a task-secret token is also given to tasks that declare its variable", async () => {
    const user = userEvent.setup();
    const hf: CredentialOption = {
      provider: "huggingface",
      label: "Hugging Face",
      kinds: ["api_key"],
      delivery: "compute",
      taskSecretEnv: ["HF_TOKEN"],
    };
    renderVault([credential({ provider: "huggingface", kind: "api_key" })], {}, {}, [hf]);

    expect(screen.getByText("tasks: HF_TOKEN")).toBeVisible();

    await user.click(screen.getByRole("button", { name: /Add credential/ }));

    expect(
      screen.getByText(/also given to a task that declares HF_TOKEN/),
    ).toBeVisible();
    expect(screen.getByText(/unreviewed.*another contributor/i)).toBeVisible();
  });

  it("says a task-only token goes only to tasks that declare its variable", async () => {
    const user = userEvent.setup();
    const hf: CredentialOption = {
      provider: "huggingface",
      label: "Hugging Face",
      kinds: ["api_key"],
      delivery: "task",
      taskSecretEnv: ["HF_TOKEN"],
    };
    renderVault([], {}, {}, [hf]);

    await user.click(screen.getByRole("button", { name: /Add credential/ }));

    expect(
      screen.getByText(/given only to a task that declares HF_TOKEN/),
    ).toBeVisible();
    expect(screen.getByText(/unreviewed.*another contributor/i)).toBeVisible();
    expect(screen.queryByText(/injected into runs/)).toBeNull();
    expect(screen.queryByText(/also given/)).toBeNull();
  });

  it("keeps the funding notice to model credentials when no compute provider is offered", () => {
    renderVault([]);

    expect(screen.getByText(/Your credential funds the model calls/)).toBeVisible();
    expect(screen.queryByText(/A compute credential is the exception/)).toBeNull();
  });

  it("refuses a short secret before it travels, naming the scrubber", async () => {
    const user = userEvent.setup();
    const { add } = renderVault([]);

    await user.click(screen.getByRole("button", { name: /Add credential/ }));
    await user.type(screen.getByLabelText("credential secret"), "1");
    await user.click(screen.getByRole("button", { name: /Store credential/ }));

    expect(screen.getByText(/artifact scrubber/)).toBeInTheDocument();
    expect(
      screen.getByText(new RegExp(`${MIN_CREDENTIAL_LENGTH} characters`)),
    ).toBeInTheDocument();
    // Not sent. The server refuses it too and is the authority, but a round
    // trip to be told what we already knew is a worse experience.
    expect(add).not.toHaveBeenCalled();
  });

  it("sends provider, kind, label, and secret for a valid credential", async () => {
    const user = userEvent.setup();
    const add = vi.fn(async () => {});
    renderVault([], {}, { "credentials.add": add });

    await user.click(screen.getByRole("button", { name: /Add credential/ }));
    await user.type(screen.getByLabelText("credential secret"), "sk-ant-oat01-abcdefgh");
    await user.click(screen.getByRole("button", { name: /Store credential/ }));

    expect(add).toHaveBeenCalledWith({
      provider: "anthropic",
      kind: "oauth_subscription",
      // A blank name is left out rather than blocking submit: the server names it
      // after the provider, and numbers it when this person already has that name.
      secret: "sk-ant-oat01-abcdefgh",
    });
  });

  it("adds a provider-specific API proxy with a masked client key", async () => {
    const user = userEvent.setup();
    const add = vi.fn(async () => {});
    renderVault([], {}, { "credentials.add": add }, [
      { provider: "openai", label: "OpenAI", kinds: ["api_key", "api_proxy"], delivery: "multiple" },
    ]);
    await user.click(screen.getByRole("button", { name: /Add credential/ }));
    await user.selectOptions(screen.getByLabelText("kind"), "api_proxy");
    const key = screen.getByLabelText("Proxy API key");
    expect(key).toHaveAttribute("type", "password");
    await user.type(screen.getByLabelText("Proxy URL"), "https://proxy.example.com/cli");
    await user.type(key, "proxy-client-key");
    await user.click(screen.getByRole("button", { name: /Store credential/ }));
    expect(add).toHaveBeenCalledWith({
      provider: "openai",
      kind: "api_proxy",
      proxyUrl: "https://proxy.example.com/cli",
      secret: "proxy-client-key",
    });
  });

  /** Open the network picker while managing the same owner's saved keys. */
  async function openProxy(networks: NonNullable<ActionMap["credentials.tailnets"]>) {
    const user = userEvent.setup();
    renderVault([], {}, { "credentials.tailnets": networks }, [
      { provider: "openai", label: "OpenAI", kinds: ["api_key", "api_proxy"], delivery: "multiple" },
    ]);
    await user.click(screen.getByRole("button", { name: /Add credential/ }));
    await user.selectOptions(screen.getByLabelText("kind"), "api_proxy");
    return user;
  }

  it("ignores an older network list after a more recent read", async () => {
    let finish!: (rows: []) => void;
    const initial = new Promise<[]>((resolve) => { finish = resolve; });
    const networks = vi.fn().mockReturnValueOnce(initial).mockResolvedValue([{label:"Latest", tailnet_id:"id"}]);
    const user = await openProxy(networks);
    await user.click(screen.getByRole("button", { name: "Manage keys" }));
    await screen.findByRole("option", { name: /Latest/ });
    await act(async () => finish([]));
    expect(screen.getByRole("option", { name: /Latest/ })).toBeInTheDocument();
  });

  it("clears a network read failure when the manager reloads", async () => {
    const networks = vi.fn().mockRejectedValueOnce(new Error("offline")).mockResolvedValue([]);
    const user = await openProxy(networks);
    await screen.findByText("Could not load Tailscale keys.");
    await user.click(screen.getByRole("button", { name: "Manage keys" }));
    expect(screen.queryByText("Could not load Tailscale keys.")).not.toBeInTheDocument();
  });

  it("retries only the list after an accepted tailnet change", async () => {
    const networks = vi.fn().mockResolvedValueOnce([]).mockResolvedValueOnce([])
      .mockResolvedValueOnce(undefined).mockRejectedValueOnce(new Error("offline")).mockResolvedValue([]);
    const user = await openProxy(networks);
    await user.click(screen.getByRole("button", { name: "Manage keys" }));
    await user.type(screen.getByLabelText("Network name"), "Home");
    const field = screen.getByLabelText(/ephemeral Tailscale auth key/);
    await user.type(field, "tskey-auth-test");
    await user.click(screen.getByRole("button", { name: "Save Tailscale key" }));
    expect(field).toHaveValue("");
    await user.click(await screen.findByRole("button", { name: "Retry list" }));
    expect(networks.mock.calls.filter(([change]) => change)).toHaveLength(1);
    expect(networks).toHaveBeenCalledTimes(5);
  });

  it("links a saved Tailscale key by id without copying its auth key to the proxy", async () => {
    const user = userEvent.setup();
    const add = vi.fn(async () => {});
    const networks = vi.fn(async () => [{ label: "My network", tailnet_id: "network-id" }]);
    renderVault([], {}, { "credentials.add": add, "credentials.tailnets": networks }, [
      { provider: "openai", label: "OpenAI", kinds: ["api_key", "api_proxy"], delivery: "multiple" },
    ]);
    await user.click(screen.getByRole("button", { name: /Add credential/ }));
    await user.selectOptions(screen.getByLabelText("kind"), "api_proxy");
    await user.selectOptions(screen.getByLabelText("Proxy network"), await screen.findByRole("option", { name: /My network/ }));
    await user.type(screen.getByLabelText("Proxy URL"), "https://cli.mine.ts.net");
    await user.type(screen.getByLabelText("Proxy API key"), "proxy-client-key");
    await user.click(screen.getByRole("button", { name: /Store credential/ }));
    expect(add).toHaveBeenCalledWith({
      provider: "openai", kind: "api_proxy", proxyUrl: "https://cli.mine.ts.net",
      tailnetId: "network-id", secret: "proxy-client-key",
    });
  });

  it("refuses a name that could not be part of a gateway URL", async () => {
    const user = userEvent.setup();
    const add = vi.fn(async () => {});
    renderVault([], {}, { "credentials.add": add });

    await user.click(screen.getByRole("button", { name: /Add credential/ }));
    await user.type(screen.getByPlaceholderText("work_subscription"), "Anthropic 4");
    await user.type(screen.getByLabelText("credential secret"), "sk-ant-oat01-abcdefgh");
    await user.click(screen.getByRole("button", { name: /Store credential/ }));

    expect(await screen.findByText(/lowercase letters, numbers and underscores/)).toBeInTheDocument();
    expect(add).not.toHaveBeenCalled();
  });

  it("caps a new credential's label at the server's 120 characters", async () => {
    const user = userEvent.setup();
    const add = vi.fn(async () => {});
    renderVault([], {}, { "credentials.add": add });

    await user.click(screen.getByRole("button", { name: /Add credential/ }));
    await user.type(screen.getByPlaceholderText("work_subscription"), "y".repeat(130));
    await user.type(screen.getByLabelText("credential secret"), "sk-ant-oat01-abcdefgh");
    await user.click(screen.getByRole("button", { name: /Store credential/ }));

    expect(add).toHaveBeenCalledWith(expect.objectContaining({ label: "y".repeat(120) }));
  });

  it("defaults the kind to OAuth, which is the primary path (R24)", async () => {
    const user = userEvent.setup();
    const { add } = renderVault([]);

    await user.click(screen.getByRole("button", { name: /Add credential/ }));
    await user.type(screen.getByLabelText("credential secret"), "sk-ant-oat01-abcdefgh");
    await user.click(screen.getByRole("button", { name: /Store credential/ }));

    expect(add).toHaveBeenCalledWith(
      expect.objectContaining({ kind: "oauth_subscription" }),
    );
  });

  it("never submits a kind the chosen provider has no path for", async () => {
    // The bug: the kind was reset only for OpenRouter, so switching to
    // Antigravity while `api_key` was selected submitted a pair `env_for`
    // refuses -- a 422 for a combination the picker itself had offered.
    // Antigravity has no API-key path at all; OpenRouter has no OAuth one.
    const user = userEvent.setup();
    const add = vi.fn(async () => {});
    renderVault([], {}, { "credentials.add": add }, [
      ...ROSTER,
      rosterEntry("antigravity-cli", "antigravity", ["oauth_subscription"]),
    ]);

    await user.click(screen.getByRole("button", { name: /Add credential/ }));

    // anthropic -> openrouter forces api_key (no OAuth path) ...
    await user.selectOptions(screen.getByLabelText("provider"), "openrouter");
    expect(screen.getByLabelText("kind")).toHaveValue("api_key");

    // ... and openrouter -> antigravity must not leave api_key selected.
    await user.selectOptions(screen.getByLabelText("provider"), "antigravity");
    expect(screen.getByLabelText("kind")).toHaveValue("oauth_subscription");

    await user.type(screen.getByLabelText("credential secret"), "ya29.not-a-real-token");
    await user.click(screen.getByRole("button", { name: /Store credential/ }));

    expect(add).toHaveBeenCalledWith(
      expect.objectContaining({
        provider: "antigravity",
        kind: "oauth_subscription",
      }),
    );
  });

  // "keeps a deliberate kind across provider switch" was this branch's earlier
  // behaviour; main's form deliberately re-derives the kind when the provider
  // changes (its late-roster suite pins that), which supersedes it. The bug the
  // pair guarded -- submitting a kind the provider has no path for -- is pinned
  // by the test above.

  it("surfaces a rejection from the server instead of swallowing it", async () => {
    const user = userEvent.setup();
    const add = vi.fn(async () => {
      throw new Error("this anthropic credential is already registered");
    });
    renderVault([], {}, { "credentials.add": add });

    await user.click(screen.getByRole("button", { name: /Add credential/ }));
    await user.type(screen.getByLabelText("credential secret"), "sk-ant-oat01-abcdefgh");
    await user.click(screen.getByRole("button", { name: /Store credential/ }));

    expect(screen.getByText(/already registered/)).toBeInTheDocument();
  });

  it("offers OpenRouter only as an API key and clears secret state after success", async () => {
    const user = userEvent.setup();
    const add = vi.fn(async () => {});
    renderVault([], { providers: ["openrouter"] }, { "credentials.add": add });

    await user.click(screen.getByRole("button", { name: /Add credential/ }));
    expect(screen.getByRole("option", { name: "OpenRouter" })).toBeVisible();
    expect(screen.queryByRole("option", { name: "OAuth subscription" })).not.toBeInTheDocument();
    const secret = "sk-or-v1-not-a-real-secret";
    const field = screen.getByLabelText("credential secret");
    await user.type(field, secret);
    await user.click(screen.getByRole("button", { name: /Store credential/ }));

    expect(add).toHaveBeenCalledWith({
      provider: "openrouter",
      kind: "api_key",
      secret,
    });
    expect(field).toHaveValue("");
    expect(document.body.innerHTML).not.toContain(secret);
  });

  it("clears and redacts secret state after an error and on unmount", async () => {
    const user = userEvent.setup();
    const secret = "sk-or-v1-error-canary-secret";
    const add = vi.fn(async () => {
      throw new Error(`provider rejected ${secret}`);
    });
    const rendered = renderVault(
      [],
      { providers: ["openrouter"] },
      { "credentials.add": add },
    );

    await user.click(screen.getByRole("button", { name: /Add credential/ }));
    const field = screen.getByLabelText("credential secret");
    await user.type(field, secret);
    await user.click(screen.getByRole("button", { name: /Store credential/ }));

    expect(field).toHaveValue("");
    expect(document.body.innerHTML).not.toContain(secret);
    expect(screen.getByRole("alert")).toHaveTextContent("[redacted]");
    rendered.unmount();
    expect(document.body.innerHTML).not.toContain(secret);
  });

  it("offers only the providers a host configured", async () => {
    const user = userEvent.setup();
    renderVault([], { providers: ["anthropic"] });

    await user.click(screen.getByRole("button", { name: /Add credential/ }));
    const options = screen.getAllByRole("option").map((o) => o.textContent);

    // SPEC §5.3c owes per-provider licensing verification; a deployment that
    // has done it for one provider must be able to offer only that one.
    expect(options).toContain("Anthropic");
    expect(options).not.toContain("Google");
  });

  it("does not offer the form at all when a host disables adding", () => {
    renderVault(fixtures.credentials, { allowAdd: false });
    expect(
      screen.queryByRole("button", { name: /Add credential/ }),
    ).not.toBeInTheDocument();
  });
});

describe("revoking", () => {
  it("passes the credential id, not the row", async () => {
    const user = userEvent.setup();
    const { revoke } = renderVault();

    await user.click(screen.getAllByRole("button", { name: "Revoke" })[0]);

    expect(revoke).toHaveBeenCalledWith(fixtures.credentials[0].id);
  });

  it("hides revoke when a host makes the panel an inventory", () => {
    renderVault(fixtures.credentials, { allowRevoke: false });
    expect(screen.queryByRole("button", { name: "Revoke" })).not.toBeInTheDocument();
  });
});

describe("credential status on the row", () => {
  it("renders the server's health, including the runnable-but-notable states", () => {
    renderVault([
      credential({ id: "a", health: "expiring_soon", label: "expiring" }),
      credential({ id: "b", health: "unknown", label: "no expiry" }),
      credential({ id: "c", health: "valid", label: "fine" }),
    ]);

    expect(screen.getByText("expiring soon")).toBeInTheDocument();
    // `unknown` must not read as `valid`: it means we have not checked.
    expect(screen.getByText("expiry unknown")).toBeInTheDocument();
    expect(screen.getByText("valid")).toBeInTheDocument();
  });

  it("says when a credential expires, in whole days", () => {
    renderVault([
      credential({
        id: "a",
        health: "expiring_soon",
        // Three days PLUS an hour. Built from `Date.now()` here and floored
        // against `Date.now()` again at render, an exact multiple lands a few
        // milliseconds short and floors to 2 -- a ~50% flake, not a rounding
        // opinion. The margin makes the boundary unambiguous.
        expiresAt: new Date(Date.now() + 3 * 86_400_000 + 3_600_000).toISOString(),
      }),
    ]);

    expect(screen.getByText(/expires in 3 days/)).toBeInTheDocument();
  });

  it("hides revoked credentials until asked, and never offers to revoke one twice", async () => {
    const user = userEvent.setup();
    renderVault([
      credential({ id: "live", label: "live key" }),
      credential({
        id: "dead",
        label: "old key",
        health: "revoked",
        usable: false,
        revokedAt: "2026-08-01T12:00:00Z",
      }),
    ]);

    expect(screen.queryByText("old key")).not.toBeInTheDocument();
    expect(screen.getByText("1")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Show revoked (1)" }));

    expect(screen.getByText("old key")).toBeInTheDocument();
    // The row is history, not an action: one Revoke button, for the live one.
    expect(screen.getAllByRole("button", { name: "Revoke" })).toHaveLength(1);
  });
});

describe("what the add form offers", () => {
  it("offers exactly the providers and kinds the roster advertises", async () => {
    const user = userEvent.setup();
    renderVault(fixtures.credentials, {}, {}, [
      rosterEntry("openrouter", "openrouter", ["api_key"]),
    ]);

    await user.click(screen.getByRole("button", { name: "+ Add credential" }));

    const provider = screen.getByLabelText("provider") as HTMLSelectElement;
    expect([...provider.options].map((o) => o.textContent)).toEqual(["OpenRouter"]);
    const kind = screen.getByLabelText("kind") as HTMLSelectElement;
    // OpenRouter is API-key only on the server side; the form must not offer
    // an OAuth pair the API would refuse.
    expect([...kind.options].map((o) => o.textContent)).toEqual(["API key"]);
  });

  it("offers a provider it ships no descriptor for, under the server's own name", async () => {
    const user = userEvent.setup();
    renderVault(fixtures.credentials, {}, {}, [
      rosterEntry("nova-cli", "novaprov", ["oauth_subscription"]),
    ]);

    await user.click(screen.getByRole("button", { name: "+ Add credential" }));

    const provider = screen.getByLabelText("provider") as HTMLSelectElement;
    expect([...provider.options].map((o) => o.textContent)).toEqual(["novaprov"]);
    expect(screen.getByText("Paste the credential")).toBeInTheDocument();
  });

  it("says so rather than guessing when the roster advertises nothing", async () => {
    const user = userEvent.setup();
    renderVault(fixtures.credentials, {}, {}, []);

    await user.click(screen.getByRole("button", { name: "+ Add credential" }));

    expect(
      screen.getByText(/advertises no credential-backed harness/),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("provider")).not.toBeInTheDocument();
  });

  it("narrows to the deployment's configured providers", async () => {
    const user = userEvent.setup();
    renderVault(fixtures.credentials, { providers: ["openai"] });

    await user.click(screen.getByRole("button", { name: "+ Add credential" }));

    const provider = screen.getByLabelText("provider") as HTMLSelectElement;
    expect([...provider.options].map((o) => o.textContent)).toEqual(["OpenAI"]);
  });
});

describe("supplying the secret", () => {
  it("offers a file picker where the secret is a file, and reads it in the browser", async () => {
    const user = userEvent.setup();
    const add = vi.fn(async () => {});
    renderVault(fixtures.credentials, {}, { "credentials.add": add }, [
      rosterEntry("codex", "openai", ["oauth_subscription"]),
    ]);

    await user.click(screen.getByRole("button", { name: "+ Add credential" }));
    const contents = '{"tokens":{"access_token":"codex-token-value"}}';
    await user.upload(
      screen.getByLabelText("credential file"),
      new File([contents], "auth.json", { type: "application/json" }),
    );

    expect(await screen.findByText("auth.json loaded")).toBeInTheDocument();
    // Read client-side straight into the field: the file reaches exactly one
    // request and nothing else.
    expect(screen.getByLabelText("credential secret")).toHaveValue(contents);

    await user.click(screen.getByRole("button", { name: "Store credential" }));
    expect(add).toHaveBeenCalledWith(
      expect.objectContaining({
        provider: "openai",
        kind: "oauth_subscription",
        secret: contents,
      }),
    );
  });

  it("offers no file picker for a pasted key", async () => {
    const user = userEvent.setup();
    renderVault(fixtures.credentials, {}, {}, [
      rosterEntry("openrouter", "openrouter", ["api_key"]),
    ]);

    await user.click(screen.getByRole("button", { name: "+ Add credential" }));

    expect(screen.queryByLabelText("credential file")).not.toBeInTheDocument();
    expect(screen.getByText("sk-or-v1-…")).toBeInTheDocument();
  });

  it("clears a loaded file when the pair changes, so a stale secret cannot be submitted", async () => {
    const user = userEvent.setup();
    renderVault(fixtures.credentials, {}, {}, [
      rosterEntry("codex", "openai", ["oauth_subscription", "api_key"]),
    ]);

    await user.click(screen.getByRole("button", { name: "+ Add credential" }));
    await user.upload(
      screen.getByLabelText("credential file"),
      new File(['{"a":"b-long-enough"}'], "auth.json", { type: "application/json" }),
    );
    expect(await screen.findByText("auth.json loaded")).toBeInTheDocument();

    await user.selectOptions(screen.getByLabelText("kind"), "api_key");

    expect(screen.getByLabelText("credential secret")).toHaveValue("");
    expect(screen.queryByText("auth.json loaded")).not.toBeInTheDocument();
  });
});

describe("what the server says when it refuses", () => {
  it("renders the API's refusal verbatim, as an alert", async () => {
    const user = userEvent.setup();
    // The shape PR 83 adds: names the wrong file AND the command that mints
    // the right one. Paraphrasing it would replace the useful sentence.
    const detail =
      "that is ~/.codex/config.toml, not an auth bundle; mint one with `codex login --api-key`";
    const add = vi.fn(async () => {
      throw new Error(detail);
    });
    renderVault(fixtures.credentials, {}, { "credentials.add": add }, [
      rosterEntry("codex", "openai", ["oauth_subscription"]),
    ]);

    await user.click(screen.getByRole("button", { name: "+ Add credential" }));
    await user.type(
      screen.getByLabelText("credential secret"),
      "a-secret-long-enough-to-send",
    );
    await user.click(screen.getByRole("button", { name: "Store credential" }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(detail);
  });

  it("never echoes the rejected secret back into the error", async () => {
    const user = userEvent.setup();
    const secret = "sk-or-v1-canary-value";
    const add = vi.fn(async () => {
      throw new Error(`refused: ${secret} is not valid`);
    });
    renderVault(fixtures.credentials, {}, { "credentials.add": add }, [
      rosterEntry("openrouter", "openrouter", ["api_key"]),
    ]);

    await user.click(screen.getByRole("button", { name: "+ Add credential" }));
    await user.type(screen.getByLabelText("credential secret"), secret);
    await user.click(screen.getByRole("button", { name: "Store credential" }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("[redacted]");
    expect(alert.textContent).not.toContain(secret);
  });

  it("refuses a short secret before it travels, naming the scrubber", async () => {
    const user = userEvent.setup();
    const add = vi.fn(async () => {});
    renderVault(fixtures.credentials, {}, { "credentials.add": add }, [
      rosterEntry("openrouter", "openrouter", ["api_key"]),
    ]);

    await user.click(screen.getByRole("button", { name: "+ Add credential" }));
    await user.type(screen.getByLabelText("credential secret"), "short");
    await user.click(screen.getByRole("button", { name: "Store credential" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      `shorter than ${MIN_CREDENTIAL_LENGTH} characters`,
    );
    expect(add).not.toHaveBeenCalled();
  });
});

describe("a roster that arrives after the form is open", () => {
  /** Render the module directly so props can change, as a late query would. */
  function renderWithRoster(
    offered: readonly CredentialOption[] | readonly AgentRosterEntry[],
  ) {
    const options = (value: typeof offered): readonly CredentialOption[] =>
      value.length > 0 && "name" in value[0]
        ? providerOptionsFromRoster(value as readonly AgentRosterEntry[]).map(
            (option) => ({ ...option, delivery: "native" }),
          )
        : (value as readonly CredentialOption[]);
    const props = {
      instanceId: "cv",
      config: config(),
      actions: {
        "credentials.add": vi.fn(async () => {}),
        "credentials.revoke": vi.fn(async () => {}),
        "credentials.setDefault": vi.fn(async () => {}),
        "credentials.update": vi.fn(async () => {}),
        "credentials.tailnets": vi.fn(async () => []),
        "credentials.checkUsage": vi.fn(async () => []),
        "credentials.refreshModels": vi.fn(async () => []),
        "credentials.refreshCatalog": vi.fn(async () => []),
        "ui.openGuide": vi.fn(),
      },
      capabilities: CAPS,
    };
    const view = render(
      <CredentialVault {...props} data={{ credentials: [], credentialOptions: options(offered), credentialUsage: [] }} />,
    );
    return {
      ...view,
      resolveRoster: (
        next: readonly CredentialOption[] | readonly AgentRosterEntry[],
      ) =>
        view.rerender(
          <CredentialVault {...props} data={{ credentials: [], credentialOptions: options(next), credentialUsage: [] }} />,
        ),
    };
  }

  it("populates the form when the roster resolves after it opened", async () => {
    const user = userEvent.setup();
    // The roster is a separate query from the credential list, so opening the
    // form before it resolves is the ordinary case, not an edge one.
    const view = renderWithRoster([]);

    await user.click(screen.getByRole("button", { name: "+ Add credential" }));
    expect(
      screen.getByText(/advertises no credential-backed harness/),
    ).toBeInTheDocument();

    view.resolveRoster(OPTIONS);

    // Capturing the pair in state at mount left this branch showing forever.
    expect(
      screen.queryByText(/advertises no credential-backed harness/),
    ).not.toBeInTheDocument();
    const provider = screen.getByLabelText("provider") as HTMLSelectElement;
    expect([...provider.options].map((o) => o.textContent)).toEqual([
      "Anthropic",
      "Google",
      "OpenAI",
      "OpenRouter",
    ]);
    expect(screen.getByLabelText("kind")).toHaveValue("oauth_subscription");
  });

  it("stores against the pair the late roster produced", async () => {
    const user = userEvent.setup();
    const add = vi.fn(async () => {});
    const props = {
      instanceId: "cv",
      config: config(),
      actions: {
        "credentials.add": add,
        "credentials.revoke": vi.fn(async () => {}),
        "credentials.setDefault": vi.fn(async () => {}),
        "credentials.update": vi.fn(async () => {}),
        "credentials.tailnets": vi.fn(async () => []),
        "credentials.checkUsage": vi.fn(async () => []),
        "credentials.refreshModels": vi.fn(async () => []),
        "credentials.refreshCatalog": vi.fn(async () => []),
        "ui.openGuide": vi.fn(),
      },
      capabilities: CAPS,
    };
    const view = render(
      <CredentialVault {...props} data={{ credentials: [], credentialOptions: [], credentialUsage: [] }} />,
    );

    await user.click(screen.getByRole("button", { name: "+ Add credential" }));
    view.rerender(
      <CredentialVault
        {...props}
        data={{
          credentials: [],
          credentialOptions: [
            { provider: "openrouter", label: "OpenRouter", kinds: ["api_key"], delivery: "direct" },
          ],
          credentialUsage: [],
        }}
      />,
    );

    await user.type(
      screen.getByLabelText("credential secret"),
      "sk-or-v1-long-enough",
    );
    await user.click(screen.getByRole("button", { name: "Store credential" }));

    expect(add).toHaveBeenCalledWith(
      expect.objectContaining({ provider: "openrouter", kind: "api_key" }),
    );
  });

  it("keeps the user's own choice when the roster refetches", async () => {
    const user = userEvent.setup();
    const view = renderWithRoster(ROSTER);

    await user.click(screen.getByRole("button", { name: "+ Add credential" }));
    await user.selectOptions(screen.getByLabelText("provider"), "openrouter");
    expect(screen.getByLabelText("provider")).toHaveValue("openrouter");

    // A credential add invalidates the agents key, so the roster re-resolving
    // under an open form is routine and must not reset the selection.
    view.resolveRoster([...ROSTER]);

    expect(screen.getByLabelText("provider")).toHaveValue("openrouter");
    expect(screen.getByLabelText("kind")).toHaveValue("api_key");
  });

  it("falls back to a valid kind when the chosen provider does not advertise it", async () => {
    const user = userEvent.setup();
    renderWithRoster(ROSTER);

    await user.click(screen.getByRole("button", { name: "+ Add credential" }));
    // Anthropic offers OAuth; OpenRouter is API-key only on the server.
    expect(screen.getByLabelText("kind")).toHaveValue("oauth_subscription");
    await user.selectOptions(screen.getByLabelText("provider"), "openrouter");

    expect(screen.getByLabelText("kind")).toHaveValue("api_key");
  });
});

describe("editing a credential", () => {
  it("offers no Edit until a host turns it on", () => {
    renderVault([credential()]);
    expect(screen.queryByRole("button", { name: "Edit" })).not.toBeInTheDocument();
  });

  it("offers Edit on live rows and never on a revoked one", async () => {
    const user = userEvent.setup();
    renderVault(
      [
        credential({ id: "live", label: "live key" }),
        credential({
          id: "dead",
          label: "old key",
          health: "revoked",
          usable: false,
          revokedAt: "2026-08-01T12:00:00Z",
        }),
      ],
      { allowEdit: true },
    );

    await user.click(screen.getByRole("button", { name: "Show revoked (1)" }));

    expect(screen.getAllByRole("button", { name: "Edit" })).toHaveLength(1);
  });

  it("prefills the label and sends only a changed label", async () => {
    const user = userEvent.setup();
    const update = vi.fn(async () => {});
    renderVault([credential({ label: "a key" })], { allowEdit: true }, {
      "credentials.update": update,
    });

    await user.click(screen.getByRole("button", { name: "Edit" }));
    const label = screen.getByLabelText("credential label");
    expect(label).toHaveValue("a key");
    await user.clear(label);
    await user.type(label, "work_router");
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(update).toHaveBeenCalledWith("cred", { label: "work_router" });
    expect(screen.queryByLabelText("credential label")).not.toBeInTheDocument();
  });

  it("refuses a rename that could not be part of a gateway URL", async () => {
    const user = userEvent.setup();
    const update = vi.fn(async () => {});
    renderVault([credential({ label: "a_key" })], { allowEdit: true }, {
      "credentials.update": update,
    });

    await user.click(screen.getByRole("button", { name: "Edit" }));
    const label = screen.getByLabelText("credential label");
    await user.clear(label);
    await user.type(label, "Work Router");
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByText(/lowercase letters, numbers and underscores/)).toBeInTheDocument();
    expect(update).not.toHaveBeenCalled();
  });

  it("leaves an untouched label alone on a secret-only edit", async () => {
    const user = userEvent.setup();
    const update = vi.fn(async () => {});
    const secret = "sk-or-v1-a-replacement-not-a-real-one";
    renderVault([credential({ label: " padded by the API " })], { allowEdit: true }, {
      "credentials.update": update,
    });

    await user.click(screen.getByRole("button", { name: "Edit" }));
    await user.type(screen.getByLabelText("replacement secret"), secret);
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(update).toHaveBeenCalledWith("cred", { secret });
  });

  it("caps the label at the server's 120 characters", async () => {
    const user = userEvent.setup();
    const update = vi.fn(async () => {});
    renderVault([credential({ label: "a key" })], { allowEdit: true }, {
      "credentials.update": update,
    });

    await user.click(screen.getByRole("button", { name: "Edit" }));
    const label = screen.getByLabelText("credential label");
    await user.clear(label);
    await user.type(label, "x".repeat(130));
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(update).toHaveBeenCalledWith("cred", { label: "x".repeat(120) });
  });

  it("sends a pasted replacement and holds it nowhere once sent", async () => {
    const user = userEvent.setup();
    const secret = "sk-or-v1-a-replacement-not-a-real-one";
    let resolve: () => void = () => {};
    const update = vi.fn(
      () => new Promise<void>((done) => {
        resolve = done;
      }),
    );
    renderVault([credential()], { allowEdit: true }, { "credentials.update": update });

    await user.click(screen.getByRole("button", { name: "Edit" }));
    await user.type(screen.getByLabelText("replacement secret"), secret);
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(update).toHaveBeenCalledWith("cred", { secret });
    // Cleared before the request resolves, as the add form does.
    expect(screen.getByLabelText("replacement secret")).toHaveValue("");
    resolve();
  });

  it("reads a fresh auth.json into the replacement for a file-based subscription", async () => {
    const user = userEvent.setup();
    const update = vi.fn(async () => {});
    renderVault(
      [
        credential({
          provider: "openai",
          kind: "oauth_subscription",
          credentialSource: "byo_oauth",
          hint: "auth.json",
          health: "expiring_soon",
        }),
      ],
      { allowEdit: true },
      { "credentials.update": update },
    );

    await user.click(screen.getByRole("button", { name: "Edit" }));
    const contents = '{"tokens":{"access_token":"a-fresh-codex-token"}}';
    await user.upload(
      screen.getByLabelText("replacement file"),
      new File([contents], "auth.json", { type: "application/json" }),
    );
    expect(await screen.findByText("auth.json loaded")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(update).toHaveBeenCalledWith("cred", { secret: contents });
  });

  it("holds Save until a selected replacement file has been read", async () => {
    const user = userEvent.setup();
    const update = vi.fn(async () => {});
    renderVault(
      [
        credential({
          provider: "openai",
          kind: "oauth_subscription",
          credentialSource: "byo_oauth",
          hint: "auth.json",
        }),
      ],
      { allowEdit: true },
      { "credentials.update": update },
    );

    await user.click(screen.getByRole("button", { name: "Edit" }));
    const file = new File(["{}"], "auth.json", { type: "application/json" });
    file.text = () => new Promise<string>(() => {});
    await user.upload(screen.getByLabelText("replacement file"), file);

    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(update).not.toHaveBeenCalled();
  });

  it("keeps the latest selected file when an earlier read finishes last", async () => {
    const user = userEvent.setup();
    const update = vi.fn(async () => {});
    renderVault(
      [
        credential({
          provider: "openai",
          kind: "oauth_subscription",
          credentialSource: "byo_oauth",
          hint: "auth.json",
        }),
      ],
      { allowEdit: true },
      { "credentials.update": update },
    );

    await user.click(screen.getByRole("button", { name: "Edit" }));
    let finishWrong: (text: string) => void = () => {};
    const wrong = new File(["x"], "wrong.json", { type: "application/json" });
    wrong.text = () => new Promise<string>((done) => (finishWrong = done));
    const right = '{"tokens":{"access_token":"the-file-meant-to-be-sent"}}';
    await user.upload(screen.getByLabelText("replacement file"), wrong);
    await user.upload(
      screen.getByLabelText("replacement file"),
      new File([right], "auth.json", { type: "application/json" }),
    );
    expect(await screen.findByText("auth.json loaded")).toBeInTheDocument();
    await act(async () => finishWrong('{"tokens":{"access_token":"stale-read"}}'));
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(update).toHaveBeenCalledWith("cred", { secret: right });
  });

  it("drops a loaded file when the next selected file cannot be read", async () => {
    const user = userEvent.setup();
    const update = vi.fn(async () => {});
    renderVault(
      [
        credential({
          provider: "openai",
          kind: "oauth_subscription",
          credentialSource: "byo_oauth",
          hint: "auth.json",
        }),
      ],
      { allowEdit: true },
      { "credentials.update": update },
    );

    await user.click(screen.getByRole("button", { name: "Edit" }));
    const first = '{"tokens":{"access_token":"the-file-replaced-by-the-next"}}';
    await user.upload(
      screen.getByLabelText("replacement file"),
      new File([first], "old.json", { type: "application/json" }),
    );
    expect(await screen.findByText("old.json loaded")).toBeInTheDocument();
    const broken = new File(["x"], "new.json", { type: "application/json" });
    broken.text = () => Promise.reject(new Error("unreadable"));
    await user.upload(screen.getByLabelText("replacement file"), broken);
    expect(await screen.findByText("Could not read new.json.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(update).not.toHaveBeenCalledWith("cred", { secret: first });
  });

  it("keeps a pasted secret over a file read that finishes after it", async () => {
    const user = userEvent.setup();
    const update = vi.fn(async () => {});
    renderVault(
      [
        credential({
          provider: "openai",
          kind: "oauth_subscription",
          credentialSource: "byo_oauth",
          hint: "auth.json",
        }),
      ],
      { allowEdit: true },
      { "credentials.update": update },
    );

    await user.click(screen.getByRole("button", { name: "Edit" }));
    let finishFile: (text: string) => void = () => {};
    const file = new File(["x"], "auth.json", { type: "application/json" });
    file.text = () => new Promise<string>((done) => (finishFile = done));
    await user.upload(screen.getByLabelText("replacement file"), file);
    const pasted = '{"tokens":{"access_token":"the-pasted-bundle"}}';
    await user.click(screen.getByLabelText("replacement secret"));
    await user.paste(pasted);
    await act(async () => finishFile('{"tokens":{"access_token":"stale-file"}}'));
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(update).toHaveBeenCalledWith("cred", { secret: pasted });
  });

  it("keeps the row's Close disabled until a save settles", async () => {
    const user = userEvent.setup();
    let refuse: (error: Error) => void = () => {};
    const update = vi.fn(
      () => new Promise<void>((_, fail) => (refuse = fail)),
    );
    renderVault([credential({ label: "a key" })], { allowEdit: true }, {
      "credentials.update": update,
    });

    await user.click(screen.getByRole("button", { name: "Edit" }));
    const label = screen.getByLabelText("credential label");
    await user.clear(label);
    await user.type(label, "renamed");
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(screen.getByRole("button", { name: "Close" })).toBeDisabled();
    await act(async () => refuse(new Error("the server refused it")));
    expect(screen.getByText("the server refused it")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Close" })).toBeEnabled();
  });

  it("reports an empty selected file instead of closing as if saved", async () => {
    const user = userEvent.setup();
    const update = vi.fn(async () => {});
    renderVault(
      [
        credential({
          provider: "openai",
          kind: "oauth_subscription",
          credentialSource: "byo_oauth",
          hint: "auth.json",
        }),
      ],
      { allowEdit: true },
      { "credentials.update": update },
    );

    await user.click(screen.getByRole("button", { name: "Edit" }));
    await user.upload(
      screen.getByLabelText("replacement file"),
      new File([""], "auth.json", { type: "application/json" }),
    );
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(update).not.toHaveBeenCalled();
    expect(screen.getByText("auth.json is empty.")).toBeInTheDocument();
    expect(screen.getByLabelText("replacement file")).toBeInTheDocument();
  });

  it("closes without a request when nothing changed", async () => {
    const user = userEvent.setup();
    const update = vi.fn(async () => {});
    renderVault([credential()], { allowEdit: true }, { "credentials.update": update });

    await user.click(screen.getByRole("button", { name: "Edit" }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(update).not.toHaveBeenCalled();
    expect(screen.queryByLabelText("credential label")).not.toBeInTheDocument();
  });

  it("keeps the form open with the server's refusal, the typed secret redacted", async () => {
    const user = userEvent.setup();
    const secret = "sk-or-v1-canary-replacement";
    const update = vi.fn(async () => {
      throw new Error(`OpenRouter rejected ${secret}`);
    });
    renderVault([credential()], { allowEdit: true }, { "credentials.update": update });

    await user.click(screen.getByRole("button", { name: "Edit" }));
    await user.type(screen.getByLabelText("replacement secret"), secret);
    await user.click(screen.getByRole("button", { name: "Save" }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("OpenRouter rejected [redacted]");
    expect(alert.textContent).not.toContain(secret);
    expect(screen.getByLabelText("credential label")).toBeInTheDocument();
  });

  it("refuses a short replacement before it travels", async () => {
    const user = userEvent.setup();
    const update = vi.fn(async () => {});
    renderVault([credential()], { allowEdit: true }, { "credentials.update": update });

    await user.click(screen.getByRole("button", { name: "Edit" }));
    await user.type(screen.getByLabelText("replacement secret"), "1");
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(update).not.toHaveBeenCalled();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      `${MIN_CREDENTIAL_LENGTH} characters`,
    );
  });

  it("shows the provider and kind without letting them change", async () => {
    const user = userEvent.setup();
    renderVault([credential()], { allowEdit: true });

    await user.click(screen.getByRole("button", { name: "Edit" }));

    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
  });
});

describe("admin keys", () => {
  const ADMIN_OPTIONS: readonly CredentialOption[] = [
    {
      provider: "openai",
      label: "OpenAI",
      kinds: ["oauth_subscription", "api_key", "admin_key"],
      delivery: "native",
    },
  ];
  const admin = credential({
    id: "admin",
    provider: "openai",
    kind: "admin_key",
    label: "oai_admin",
    hint: "sk-admi…ADMN",
    usable: false,
    health: "unsupported",
    unusableReason: "credential 'oai_admin' is an admin key: it cannot call a model",
  });
  const agentKey = credential({
    id: "agent",
    provider: "openai",
    kind: "api_key",
    label: "agent_key",
    hint: "sk-proj…AGNT",
    adminCredentialId: "admin",
  });

  it("shows an admin key as billing only, with the keys it reads for", () => {
    renderVault([admin, agentKey], {}, {}, ADMIN_OPTIONS);

    expect(screen.getByText("billing only")).toBeInTheDocument();
    expect(
      screen.getByText("Reads spend for agent_key. Never runs a model."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/cannot call a model/)).not.toBeInTheDocument();
    expect(screen.getByText("admin key: oai_admin")).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Make default" })).toHaveLength(1);
  });

  it("assigns and removes an API key's admin key by name in Edit", async () => {
    const user = userEvent.setup();
    const plain = credential({
      id: "plain",
      provider: "openai",
      kind: "api_key",
      label: "grader_key",
    });
    const { update } = renderVault(
      [admin, plain, agentKey],
      { allowEdit: true },
      {},
      ADMIN_OPTIONS,
    );

    const [, graderEdit] = screen.getAllByRole("button", { name: "Edit" });
    await user.click(graderEdit);
    await user.selectOptions(screen.getByLabelText("admin key"), "oai_admin");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(update).toHaveBeenLastCalledWith("plain", { adminCredentialId: "admin" });

    const [, , agentEdit] = screen.getAllByRole("button", { name: "Edit" });
    await user.click(agentEdit);
    await user.selectOptions(screen.getByLabelText("admin key"), "None");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(update).toHaveBeenLastCalledWith("agent", { adminCredentialId: null });
  });

  it("preselects the provider's only admin key for a new API key", async () => {
    const user = userEvent.setup();
    const { add } = renderVault([admin], {}, {}, ADMIN_OPTIONS);

    await user.click(screen.getByRole("button", { name: "+ Add credential" }));
    await user.selectOptions(screen.getByRole("combobox", { name: "kind" }), "API key");
    expect(screen.getByLabelText("admin key")).toHaveValue("admin");
    await user.type(screen.getByLabelText("credential secret"), "sk-proj-long-enough-key");
    await user.click(screen.getByRole("button", { name: "Store credential" }));

    expect(add).toHaveBeenCalledWith(
      expect.objectContaining({ kind: "api_key", adminCredentialId: "admin" }),
    );
  });

  it("names an admin key's entered balance on its row", () => {
    renderVault(
      [credential({ ...admin, statedBalance: { amount: "50", on: "2026-11-01" } })],
      {},
      {},
      ADMIN_OPTIONS,
    );

    expect(screen.getByText(/Entered balance 50 USD on Nov 1\./)).toBeInTheDocument();
  });

  it("enters a balance on an admin key in Edit, and clears it", async () => {
    const user = userEvent.setup();
    const funded = credential({
      ...admin,
      id: "funded",
      label: "oai_funded",
      statedBalance: { amount: "20", on: "2026-10-30" },
    });
    const { update } = renderVault([admin, funded], { allowEdit: true }, {}, ADMIN_OPTIONS);

    const [adminEdit] = screen.getAllByRole("button", { name: "Edit" });
    await user.click(adminEdit);
    await user.type(screen.getByLabelText("entered balance"), "50");
    await user.clear(screen.getByLabelText("balance read on"));
    await user.type(screen.getByLabelText("balance read on"), "2026-11-01");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(update).toHaveBeenLastCalledWith("admin", {
      statedBalance: { amount: "50", on: "2026-11-01" },
    });

    const [, fundedEdit] = screen.getAllByRole("button", { name: "Edit" });
    await user.click(fundedEdit);
    expect(screen.getByLabelText("entered balance")).toHaveValue("20");
    await user.clear(screen.getByLabelText("entered balance"));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(update).toHaveBeenLastCalledWith("funded", { statedBalance: null });
  });

  it("refuses an amount whose read-on day was cleared, instead of using today", async () => {
    const user = userEvent.setup();
    const { update } = renderVault([admin], { allowEdit: true }, {}, ADMIN_OPTIONS);

    await user.click(screen.getByRole("button", { name: "Edit" }));
    await user.type(screen.getByLabelText("entered balance"), "50");
    await user.clear(screen.getByLabelText("balance read on"));
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(update).not.toHaveBeenCalled();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Enter the day you read the balance",
    );
  });

  it("refuses a balance that is not a number before it travels", async () => {
    const user = userEvent.setup();
    const { update } = renderVault([admin], { allowEdit: true }, {}, ADMIN_OPTIONS);

    await user.click(screen.getByRole("button", { name: "Edit" }));
    await user.type(screen.getByLabelText("entered balance"), "fifty");
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(update).not.toHaveBeenCalled();
    expect(await screen.findByRole("alert")).toHaveTextContent("like 50 or 12.34");
  });

  it("offers the balance on a new admin key, not on an API key", async () => {
    const user = userEvent.setup();
    const { add } = renderVault([], {}, {}, ADMIN_OPTIONS);
    await user.click(screen.getByRole("button", { name: "+ Add credential" }));

    await user.selectOptions(screen.getByRole("combobox", { name: "kind" }), "API key");
    expect(screen.queryByLabelText("entered balance")).not.toBeInTheDocument();
    await user.selectOptions(screen.getByRole("combobox", { name: "kind" }), "Admin key");
    await user.type(screen.getByLabelText("entered balance"), "12.5");
    await user.type(screen.getByLabelText("credential secret"), "sk-admin-long-enough-key");
    await user.click(screen.getByRole("button", { name: "Store credential" }));

    expect(add).toHaveBeenCalledWith(
      expect.objectContaining({
        kind: "admin_key",
        statedBalance: { amount: "12.5", on: today() },
      }),
    );
  });

  it("drops an entered balance when the provider changes", async () => {
    const user = userEvent.setup();
    renderVault([], {}, {}, [
      ...ADMIN_OPTIONS,
      {
        provider: "anthropic",
        label: "Anthropic",
        kinds: ["api_key", "admin_key"],
        delivery: "native",
      },
    ]);
    await user.click(screen.getByRole("button", { name: "+ Add credential" }));

    await user.selectOptions(screen.getByRole("combobox", { name: "kind" }), "Admin key");
    await user.type(screen.getByLabelText("entered balance"), "50");
    await user.selectOptions(screen.getByLabelText("provider"), "anthropic");
    await user.selectOptions(screen.getByRole("combobox", { name: "kind" }), "Admin key");

    expect(screen.getByLabelText("entered balance")).toHaveValue("");
  });

  it("offers Admin key as a kind only where the server lists it", async () => {
    const user = userEvent.setup();
    renderVault([], {}, {}, ADMIN_OPTIONS);
    await user.click(screen.getByRole("button", { name: "+ Add credential" }));

    const kinds = screen.getByRole("combobox", { name: "kind" });
    await user.selectOptions(kinds, "Admin key");
    expect(screen.queryByLabelText("admin key")).not.toBeInTheDocument();
    expect(screen.getByText(/used only by Check usage to read billing/)).toBeInTheDocument();
  });
});

describe("refresh models and catalog", () => {
  const refreshConfig = { allowModelsRefresh: true, allowCatalogRefresh: true };

  it("names each sign-in's model refresh by that sign-in", () => {
    renderVault(
      [
        credential({ id: "cred-a", label: "alpha" }),
        credential({ id: "cred-b", label: "beta" }),
      ],
      refreshConfig,
    );
    expect(screen.getByRole("button", { name: "Refresh models for alpha" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh models for beta" })).toBeInTheDocument();
  });

  it("does not also offer the unnamed refresh on a key a CLI lists", () => {
    renderVault(
      [credential({ id: "lists", label: "codex key", provider: "openai", listsModels: true })],
      refreshConfig,
    );
    expect(screen.getByRole("button", { name: "Refresh models for codex key" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Refresh models" })).toBeNull();
  });

  it("hides both refresh controls until the layout asks", () => {
    renderVault([credential()]);
    expect(screen.queryByRole("button", { name: /^Refresh models/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Refresh catalog" })).toBeNull();
  });

  it("keeps each sign-in's refresh spinning and both statuses", async () => {
    const user = userEvent.setup();
    let resolveA: (queued: { harness: string; version: string }[]) => void = () => {};
    let resolveB: (queued: { harness: string; version: string }[]) => void = () => {};
    const refreshModels = vi.fn((id: string) => {
      if (id === "cred-a") {
        return new Promise<{ harness: string; version: string }[]>((resolve) => {
          resolveA = resolve;
        });
      }
      return new Promise<{ harness: string; version: string }[]>((resolve) => {
        resolveB = resolve;
      });
    });
    renderVault(
      [
        credential({ id: "cred-a", label: "alpha" }),
        credential({ id: "cred-b", label: "beta" }),
      ],
      refreshConfig,
      { "credentials.refreshModels": refreshModels },
    );
    /** Queries scoped to one credential row, found by that row's label. */
    const row = (label: string) => {
      const node = screen.getByText(label).closest(".border-b");
      if (!(node instanceof HTMLElement)) throw new Error(`no row for ${label}`);
      return within(node);
    };

    await user.click(row("alpha").getByRole("button", { name: "Refresh models for alpha" }));
    await user.click(row("beta").getByRole("button", { name: "Refresh models for beta" }));

    expect(row("alpha").getByRole("button", { name: "Refreshing models for alpha" })).toBeDisabled();
    expect(row("beta").getByRole("button", { name: "Refreshing models for beta" })).toBeDisabled();
    await act(async () => {
      resolveA([{ harness: "codex", version: "0.159.3" }]);
    });
    expect(row("alpha").getByText("Queued codex 0.159.3.")).toBeInTheDocument();
    expect(row("beta").getByRole("button", { name: "Refreshing models for beta" })).toBeDisabled();
    await act(async () => {
      resolveB([]);
    });
    expect(row("alpha").getByText("Queued codex 0.159.3.")).toBeInTheDocument();
    expect(row("beta").getByText("No stored list to refresh.")).toBeInTheDocument();
    expect(row("alpha").queryByRole("button", { name: "Refreshing models for alpha" })).toBeNull();
    expect(row("beta").queryByRole("button", { name: "Refreshing models for beta" })).toBeNull();
  });

  it("refreshes a live sign-in and leaves a revoked one alone", async () => {
    const user = userEvent.setup();
    const refreshModels = vi.fn(async () => [{ harness: "codex", version: "0.159.3" }]);
    renderVault(
      [
        credential(),
        credential({
          id: "gone",
          revokedAt: "2026-11-06T00:00:00Z",
          usable: false,
          health: "revoked",
          label: "old",
        }),
      ],
      refreshConfig,
      { "credentials.refreshModels": refreshModels },
    );

    expect(screen.getAllByRole("button", { name: /^Refresh models for / })).toHaveLength(1);
    expect(screen.getByRole("button", { name: "Refresh catalog" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Refresh models for a key" }));
    expect(refreshModels).toHaveBeenCalledWith("cred");
    const status = screen.getByText("Queued codex 0.159.3.");
    expect(status).toHaveAttribute("role", "status");
    expect(status.className).toContain("text-ok");
    await user.click(screen.getByRole("button", { name: /Show revoked/ }));
    expect(screen.getAllByRole("button", { name: /^Refresh models for / })).toHaveLength(1);
  });

  it("hides catalog refresh from a non-admin", () => {
    renderVault(
      [credential()],
      refreshConfig,
      {},
      OPTIONS,
      [],
      { ...CAPS, isAdmin: false },
    );
    expect(screen.queryByRole("button", { name: "Refresh catalog" })).toBeNull();
    expect(screen.getByRole("button", { name: "Refresh models for a key" })).toBeInTheDocument();
  });

  it("says when a sign-in has no stored list, and names the catalogs an admin refreshed", async () => {
    const user = userEvent.setup();
    const refreshCatalog = vi.fn(async () => ["openai"]);
    renderVault([credential()], refreshConfig, {
      "credentials.refreshModels": vi.fn(async () => []),
      "credentials.refreshCatalog": refreshCatalog,
    });

    await user.click(screen.getByRole("button", { name: "Refresh models for a key" }));
    const empty = screen.getByText("No stored list to refresh.");
    expect(empty.className).toContain("text-warn");
    expect(empty.className).not.toContain("text-ok");
    expect(screen.queryByRole("alert")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Refresh catalog" }));
    expect(refreshCatalog).toHaveBeenCalledWith();
    const cleared = screen.getByText("Refreshed openai.");
    expect(cleared.className).toContain("text-ok");
  });

  it("says when an admin refresh names no catalog", async () => {
    const user = userEvent.setup();
    const refreshCatalog = vi.fn(async () => []);
    renderVault([credential()], refreshConfig, {
      "credentials.refreshCatalog": refreshCatalog,
    });

    await user.click(screen.getByRole("button", { name: "Refresh catalog" }));
    expect(refreshCatalog).toHaveBeenCalledWith();
    const status = screen.getByText("No catalog was refreshed.");
    expect(status).toHaveAttribute("role", "status");
    expect(status.className).toContain("text-ok");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows a refused refresh as an alert", async () => {
    const user = userEvent.setup();
    renderVault([credential()], refreshConfig, {
      "credentials.refreshModels": vi.fn(async () => {
        throw new Error("the main VM refused");
      }),
    });

    await user.click(screen.getByRole("button", { name: "Refresh models for a key" }));
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("the main VM refused");
    expect(alert.className).toContain("text-err");
    expect(alert.className).not.toContain("text-warn");
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("shows a refused catalog refresh as an alert", async () => {
    const user = userEvent.setup();
    renderVault([credential()], refreshConfig, {
      "credentials.refreshCatalog": vi.fn(async () => {
        throw new Error("the main VM refused");
      }),
    });

    await user.click(screen.getByRole("button", { name: "Refresh catalog" }));
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("the main VM refused");
    expect(alert.className).toContain("text-warn");
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.getByRole("button", { name: "Refresh catalog" })).toBeEnabled();
  });

  it("treats a host that no-oped the write as no status", async () => {
    const user = userEvent.setup();
    renderVault([credential()], refreshConfig, {
      "credentials.refreshModels": async () => undefined,
      "credentials.refreshCatalog": async () => undefined,
    });

    await user.click(screen.getByRole("button", { name: "Refresh models for a key" }));
    await user.click(screen.getByRole("button", { name: "Refresh catalog" }));
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("drops a previous refresh note when the host returns nothing", async () => {
    const user = userEvent.setup();
    const refreshModels = vi
      .fn()
      .mockResolvedValueOnce([{ harness: "codex", version: "0.159.3" }])
      .mockResolvedValueOnce(undefined);
    const refreshCatalog = vi.fn().mockResolvedValueOnce(["openai"]).mockResolvedValueOnce(undefined);
    renderVault([credential()], refreshConfig, {
      "credentials.refreshModels": refreshModels,
      "credentials.refreshCatalog": refreshCatalog,
    });

    await user.click(screen.getByRole("button", { name: "Refresh models for a key" }));
    expect(screen.getByText("Queued codex 0.159.3.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Refresh models for a key" }));
    expect(screen.queryByText("Queued codex 0.159.3.")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Refresh catalog" }));
    expect(screen.getByText("Refreshed openai.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Refresh catalog" }));
    expect(screen.queryByText("Refreshed openai.")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("offers catalog refresh with no live credentials", () => {
    renderVault([], { allowCatalogRefresh: true, allowAdd: false });
    expect(screen.getByRole("button", { name: "Refresh catalog" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Refresh models/ })).toBeNull();
  });
});

describe("service credentials (Linear)", () => {
  const LINEAR_OPTION: CredentialOption = {
    provider: "linear",
    label: "Linear",
    kinds: ["api_key"],
    delivery: "service",
    taskSecretEnv: [],
  };
  const HF_OPTION: CredentialOption = {
    provider: "huggingface",
    label: "Hugging Face",
    kinds: ["api_key"],
    delivery: "compute",
    taskSecretEnv: ["HF_TOKEN"],
  };

  it("shows service help text, clears the secret on submit, and redacts any echoed error", async () => {
    const user = userEvent.setup();
    const secret = "synthetic-linear-secret-0123456789";
    const add = vi.fn(async () => {
      throw new Error(`refused ${secret}`);
    });
    renderVault([], { showTierNotice: true }, { "credentials.add": add }, [LINEAR_OPTION]);

    expect(
      screen.getByText(/service credential authenticates an external service/i),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /\+ Add credential/ }));
    expect(
      screen.getByText(/external service integrations\. It never runs models/i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/injected into runs/i)).toBeNull();

    expect(screen.getByText("Linear personal API key")).toBeInTheDocument();
    const secretInput = screen.getByRole("textbox", { name: "credential secret" });
    await user.type(secretInput, secret);
    await user.click(screen.getByRole("button", { name: "Store credential" }));

    expect(add).toHaveBeenCalledWith({
      provider: "linear",
      kind: "api_key",
      secret,
    });
    expect((secretInput as HTMLTextAreaElement).value).toBe("");
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("refused [redacted]");
    expect(alert.textContent).not.toContain(secret);
  });

  it("hides Make default on Linear rows even when option metadata is stale or missing, while keeping Hugging Face Make default", () => {
    const linearRow = credential({
      id: "lin-1",
      provider: "linear",
      kind: "api_key",
      label: "linear_key",
      health: "unknown",
      usable: true,
      isDefault: false,
    });
    const hfRow = credential({
      id: "hf-1",
      provider: "huggingface",
      kind: "api_key",
      label: "hf_key",
      health: "unknown",
      usable: true,
      isDefault: false,
    });

    // Empty options simulates missing/stale deployment option metadata.
    const { rerender } = renderVault(
      [linearRow, hfRow],
      { showTierNotice: true, allowEdit: true, allowRevoke: true },
      {},
      [],
    );
    expect(
      screen.getByText(/service credential authenticates an external service/i),
    ).toBeInTheDocument();
    const defaultButtons = screen.getAllByRole("button", { name: "Make default" });
    expect(defaultButtons).toHaveLength(1);
    expect(defaultButtons[0].closest(".border-b")).toHaveTextContent("hf_key");

    // With full options including Linear and HF, Make default remains hidden only on Linear.
    rerender(
      <VaultHarness
        credentials={[linearRow, hfRow]}
        credentialOptions={[LINEAR_OPTION, HF_OPTION]}
        usage={[]}
        vaultConfig={config({ showTierNotice: true, allowEdit: true, allowRevoke: true })}
        capabilities={CAPS}
        actions={{
          "credentials.add": vi.fn(async () => {}),
          "credentials.revoke": vi.fn(async () => {}),
          "credentials.setDefault": vi.fn(async () => {}),
          "credentials.update": vi.fn(async () => {}),
          "credentials.tailnets": vi.fn(async () => []),
          "credentials.checkUsage": vi.fn(async () => []),
          "credentials.refreshModels": vi.fn(async () => []),
          "credentials.refreshCatalog": vi.fn(async () => []),
          "ui.openGuide": vi.fn(),
        }}
      />,
    );
    const updatedButtons = screen.getAllByRole("button", { name: "Make default" });
    expect(updatedButtons).toHaveLength(1);
    expect(updatedButtons[0].closest(".border-b")).toHaveTextContent("hf_key");
  });

  it("keeps Make default hidden and service help copy intact even when cached Linear options carry a stale model delivery", async () => {
    const user = userEvent.setup();
    const staleLinearOption: CredentialOption = {
      provider: "linear",
      label: "Linear",
      kinds: ["api_key"],
      delivery: "native",
      taskSecretEnv: [],
    };
    const linearRow = credential({
      id: "lin-stale",
      provider: "linear",
      kind: "api_key",
      label: "linear_key",
      health: "unknown",
      usable: true,
      isDefault: false,
    });
    const hfRow = credential({
      id: "hf-stale",
      provider: "huggingface",
      kind: "api_key",
      label: "hf_key",
      health: "unknown",
      usable: true,
      isDefault: false,
    });
    renderVault(
      [linearRow, hfRow],
      { showTierNotice: true, allowAdd: true, allowEdit: true, allowRevoke: true },
      {},
      [staleLinearOption, HF_OPTION],
    );

    const defaultButtons = screen.getAllByRole("button", { name: "Make default" });
    expect(defaultButtons).toHaveLength(1);
    expect(defaultButtons[0].closest(".border-b")).toHaveTextContent("hf_key");

    await user.click(screen.getByRole("button", { name: /\+ Add credential/ }));
    expect(
      screen.getByText(/external service integrations\. It never runs models/i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/injected into runs/i)).toBeNull();
  });

  it("wraps the Stored credentials header so Add credential stays reachable on narrow viewports", () => {
    renderVault([credential()], { allowAdd: true, allowEdit: true, allowRevoke: true });
    const addButton = screen.getByRole("button", { name: "+ Add credential" });
    expect(addButton.closest("header")).toHaveClass("flex-wrap");
  });
});
