import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { Credential } from "@/contracts";
import type { PluginSettings } from "@/data/plugin-settings-client";

import { WorkflowProxyLine } from "./workflow-proxy-line";

const USER = "user-1";
const AGY_ID = "c0000000-0000-4000-8000-000000000001";
const PROXY_ID = "c0000000-0000-4000-8000-000000000002";
const KEY_ID = "c0000000-0000-4000-8000-000000000003";
const GONE_ID = "c0000000-0000-4000-8000-000000000004";
const HREF = "/settings?section=plugins&plugin=workflow-refinement";

const mocks = vi.hoisted(() => ({
  usePluginCards: vi.fn(),
  useVault: vi.fn(),
  useRemovedCredential: vi.fn(),
}));

vi.mock("@/lib/identity", () => ({
  useIdentity: () => ({ identity: { userId: USER, role: "contributor" } }),
}));
vi.mock("@/data/plugin-cards-hooks", () => ({
  usePluginCards: (...args: unknown[]) => mocks.usePluginCards(...args),
}));
vi.mock("@/data/hooks", () => ({
  useVault: (...args: unknown[]) => mocks.useVault(...args),
  useRemovedCredential: (...args: unknown[]) => mocks.useRemovedCredential(...args),
}));

/** A `workflow-refinement` card with *credentialId* picked on the `agent` role. */
function card(credentialId: string | null, launch: PluginSettings["launch"] = "everyone"): PluginSettings {
  return {
    plugin: "workflow-refinement",
    title: "Workflow refinement",
    version: "0.1.0",
    description: "Refines workflow runs.",
    external: true,
    ownPicks: true,
    launch,
    clis: ["claude-code", "codex", "antigravity-cli"],
    agent: null,
    model: null,
    credentialId: null,
    agentOptions: {},
    pickedModel: null,
    updatedAt: null,
    roles: [
      {
        role: "agent",
        clis: ["claude-code", "codex", "antigravity-cli"],
        agent: credentialId ? "antigravity-cli" : null,
        model: credentialId ? "gemini-3-pro" : null,
        credentialId,
        agentOptions: {},
        pickedModel: credentialId ? "gemini-3-pro" : null,
      },
    ],
  };
}

/** A vault credential fixture matching the API contract. */
function credential(over: Partial<Credential> = {}): Credential {
  return {
    id: AGY_ID,
    provider: "antigravity",
    kind: "oauth_subscription",
    label: "my-agy-login",
    hint: "token",
    credentialSource: "byo_oauth",
    health: "valid",
    usable: true,
    isDefault: true,
    createdAt: "2026-12-25T00:00:00Z",
    ...over,
  };
}

function stubState({
  cards,
  credentials,
  removed,
  pluginsPending = false,
  pluginsError = false,
  vaultError = null,
}: {
  cards?: readonly PluginSettings[];
  credentials?: readonly Credential[];
  removed?: Credential;
  pluginsPending?: boolean;
  pluginsError?: boolean;
  vaultError?: Error | null;
}) {
  mocks.usePluginCards.mockReturnValue({
    data: cards,
    isPending: pluginsPending,
    isLoading: pluginsPending,
    isError: pluginsError,
    error: pluginsError ? new Error("plugins boom") : null,
  });
  mocks.useVault.mockReturnValue({
    isLoading: credentials === undefined && vaultError === null,
    error: vaultError,
    resources: { credentials },
  });
  mocks.useRemovedCredential.mockReturnValue(removed);
}

beforeEach(() => {
  mocks.usePluginCards.mockReset();
  mocks.useVault.mockReset();
  mocks.useRemovedCredential.mockReset();
});

afterEach(() => {
  cleanup();
});

it("shows an agy pick's name and kind with the link to Settings, Plugins, Workflow refinement", () => {
  stubState({ cards: [card(AGY_ID)], credentials: [credential()] });

  render(<WorkflowProxyLine />);

  expect(screen.getByText("CLI proxy / API keys")).toBeVisible();
  expect(screen.getByText("my-agy-login · OAuth subscription")).toBeVisible();
  expect(screen.getByRole("link", { name: "Settings, Plugins, Workflow refinement" })).toHaveAttribute("href", HREF);
  expect(mocks.useRemovedCredential).toHaveBeenCalledWith(USER, AGY_ID, [credential()]);
});

it("shows a removed credential using the Plugins page's own wording", () => {
  const gone = credential({ id: GONE_ID, label: "old-agy-login", usable: false, revokedAt: "2026-12-25T12:00:00Z" });
  stubState({ cards: [card(GONE_ID)], credentials: [], removed: gone });

  render(<WorkflowProxyLine />);

  expect(screen.getByText("old-agy-login — removed")).toBeVisible();
  expect(screen.getByRole("link", { name: "Settings, Plugins, Workflow refinement" })).toHaveAttribute("href", HREF);
});

it("renders nothing and reads neither plugins nor credentials for a non-owner", () => {
  stubState({ cards: [card(AGY_ID)], credentials: [credential()] });

  const { container } = render(<WorkflowProxyLine owned={false} />);

  expect(container).toBeEmptyDOMElement();
  expect(mocks.usePluginCards).not.toHaveBeenCalled();
  expect(mocks.useVault).not.toHaveBeenCalled();
  expect(mocks.useRemovedCredential).not.toHaveBeenCalled();
});

it("shows CLI API proxy and API key kinds for non-agy picks", () => {
  stubState({
    cards: [card(PROXY_ID)],
    credentials: [credential({ id: PROXY_ID, provider: "openai", kind: "api_proxy", label: "team-proxy" })],
  });
  const first = render(<WorkflowProxyLine />);
  expect(screen.getByText("team-proxy · CLI API proxy")).toBeVisible();
  first.unmount();

  stubState({
    cards: [card(KEY_ID)],
    credentials: [credential({ id: KEY_ID, provider: "anthropic", kind: "api_key", label: "anthropic-key" })],
  });
  render(<WorkflowProxyLine />);
  expect(screen.getByText("anthropic-key · API key")).toBeVisible();
});

it("marks an unusable live credential and a missing credential", () => {
  stubState({
    cards: [card(AGY_ID)],
    credentials: [credential({ usable: false, health: "expired" })],
  });
  const first = render(<WorkflowProxyLine />);
  expect(screen.getByText("my-agy-login · OAuth subscription · Unavailable")).toBeVisible();
  first.unmount();

  stubState({ cards: [card(GONE_ID)], credentials: [], removed: undefined });
  render(<WorkflowProxyLine />);
  expect(screen.getByText("Credential unavailable")).toBeVisible();
});

it("shows Uses your defaults when nothing is picked and Off when switched off", () => {
  stubState({ cards: [card(null)], credentials: [] });
  const first = render(<WorkflowProxyLine />);
  expect(screen.getByText("Uses your defaults")).toBeVisible();
  first.unmount();

  stubState({ cards: [card(AGY_ID, "off")], credentials: [credential()] });
  render(<WorkflowProxyLine />);
  expect(screen.getByText("Off")).toBeVisible();
  expect(mocks.useRemovedCredential).toHaveBeenCalledWith(USER, undefined, [credential()]);
});

it("renders nothing when the workflow-refinement card is absent", () => {
  stubState({ cards: [], credentials: [] });

  const { container } = render(<WorkflowProxyLine />);

  expect(container).toBeEmptyDOMElement();
});

it("shows loading while plugins or credentials are still pending", () => {
  stubState({ cards: undefined, credentials: [], pluginsPending: true });
  const first = render(<WorkflowProxyLine />);
  expect(screen.getByRole("status")).toHaveTextContent("CLI proxy / API keys · loading…");
  first.unmount();

  stubState({ cards: [card(AGY_ID)], credentials: undefined });
  render(<WorkflowProxyLine />);
  expect(screen.getByRole("status")).toHaveTextContent("loading…");
});

it("shows errors from plugins and from credentials", () => {
  stubState({ cards: undefined, credentials: [], pluginsError: true });
  const first = render(<WorkflowProxyLine />);
  expect(screen.getByRole("alert")).toHaveTextContent("Could not read the plugins.");
  first.unmount();

  stubState({ cards: [card(AGY_ID)], credentials: undefined, vaultError: new Error("boom") });
  render(<WorkflowProxyLine />);
  expect(screen.getByRole("alert")).toHaveTextContent("Could not load credentials.");
});
