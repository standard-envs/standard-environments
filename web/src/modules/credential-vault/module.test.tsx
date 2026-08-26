import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { MIN_CREDENTIAL_LENGTH, type Credential } from "@/contracts";
import * as fixtures from "@/data/fixtures";

import type { ActionMap, ModuleCapabilities } from "../types";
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

const CAPS: ModuleCapabilities = { canWrite: true, canReview: true, isAdmin: true };

function config(overrides: Partial<CredentialVaultConfig> = {}): CredentialVaultConfig {
  return credentialVaultConfigSchema.parse(overrides);
}

function renderVault(
  credentials: readonly Credential[] = fixtures.credentials,
  overrides: Partial<CredentialVaultConfig> = {},
  actions: Partial<ActionMap> = {},
) {
  const add = actions["credentials.add"] ?? vi.fn(async () => {});
  const revoke = actions["credentials.revoke"] ?? vi.fn(async () => {});
  const result = render(
    <CredentialVault
      instanceId="cv"
      config={config(overrides)}
      data={{ credentials }}
      actions={{ "credentials.add": add, "credentials.revoke": revoke }}
      capabilities={CAPS}
    />,
  );
  return { ...result, add, revoke };
}

describe("what the vault shows", () => {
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

  it("marks every stored credential as self-testing only (D14)", () => {
    renderVault();
    // One per row, said on the row rather than once at the top: a contributor
    // reads the row they are about to run with.
    expect(screen.getAllByText("self-testing only")).toHaveLength(
      fixtures.credentials.length,
    );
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
    renderVault(fixtures.credentials, { showTierNotice: false });
    expect(screen.queryByText(/cannot be delivered/)).not.toBeInTheDocument();
  });
});

describe("adding a credential", () => {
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
      // Empty label falls back rather than blocking submit -- the label is the
      // user's convenience, not a constraint the vault needs.
      label: "Untitled",
      secret: "sk-ant-oat01-abcdefgh",
    });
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
    renderVault([], {}, { "credentials.add": add });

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

  it("keeps a deliberate kind when the new provider still offers it", async () => {
    // Changing provider must not quietly downgrade an OAuth choice to a key.
    const user = userEvent.setup();
    const { add } = renderVault([]);

    await user.click(screen.getByRole("button", { name: /Add credential/ }));
    await user.selectOptions(screen.getByLabelText("kind"), "api_key");
    await user.selectOptions(screen.getByLabelText("provider"), "openai");

    expect(screen.getByLabelText("kind")).toHaveValue("api_key");
    void add;
  });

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
      label: "Untitled",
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
