// @vitest-environment node
import type { ReactElement } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

vi.mock("@/lib/auth-session", () => ({
  authenticatedIdentity: vi.fn(),
  IdentityUnavailableError: class IdentityUnavailableError extends Error {},
}));
vi.mock("@/components/app-shell", () => ({ AppShell: ({ children }: { children: unknown }) => children, AccountRecoveryShell: () => null }));

import type { Identity } from "@/contracts";
import { authenticatedIdentity, IdentityUnavailableError } from "@/lib/auth-session";
import { IdentityProvider } from "@/lib/identity";
import { ViewerQueryClient } from "@/lib/viewer-cache";
import { AccountRecoveryShell } from "@/components/app-shell";

import { renderToStaticMarkup } from "react-dom/server";
import { AccountScopedShell } from "@/components/account-scoped-shell";
import { EARLY_MINT_SCRIPT } from "@/lib/early-mint";

import AppLayout from "./layout";

const alice: Identity = { userId: "ge-alice", role: "contributor", displayName: "Alice", canReview: false, email: null };

beforeEach(() => vi.stubEnv("GE_IDENTITY__BACKEND", "oidc"));
afterEach(() => { vi.unstubAllEnvs(); vi.clearAllMocks(); });

async function renderLayout() {
  return (await AppLayout({ children: "page" })) as ReactElement<{ initialIdentity: unknown; children: ReactElement }>;
}

it("asks crawlers to leave private pages and links out of search", /** Check the layout metadata inherited by app pages. */ async () => {
  expect(await import("./layout")).toMatchObject({ metadata: { robots: { index: false, follow: false } } });
});

it("sets the app title template with the em-dash separator matching public docs", /** Ensure app routes get suffixed titles without double-suffixing /docs. */ async () => {
  const { metadata } = await import("./layout");
  expect(metadata.title).toEqual({
    default: "Standard Environments",
    template: "%s — Standard Environments",
  });
});

it("renders a signed-in user with their own identity", async () => {
  vi.mocked(authenticatedIdentity).mockResolvedValue(alice);
  const layout = await renderLayout();
  expect(layout.type).toBe(IdentityProvider);
  expect(layout.props.initialIdentity).toEqual(alice);
  expect(layout.props.children.type).toBe(ViewerQueryClient);
});

it("keeps a neutral shell available while the account check is down, and recovers on the next load", async () => {
  vi.mocked(authenticatedIdentity).mockRejectedValueOnce(new IdentityUnavailableError());
  const layout = await renderLayout();
  expect(layout.type).toBe(AccountRecoveryShell);
  expect(layout.props).toMatchObject({ notice: "Account verification is temporarily unavailable. Reload to try again." });
  expect(layout.props.children).toBeUndefined();
  vi.mocked(authenticatedIdentity).mockResolvedValue(alice);
  const recovered = await renderLayout();
  expect(recovered.type).toBe(IdentityProvider);
  expect(recovered.props.initialIdentity).toMatchObject({ userId: "ge-alice" });
});

it("passes on a redirect or any other failure instead of drawing the recovery shell", async () => {
  for (const failure of [new Error("redirect:/auth/sign-in?returnTo=%2Ftasks"), new Error("could not be verified")]) {
    vi.mocked(authenticatedIdentity).mockRejectedValueOnce(failure);
    await expect(renderLayout()).rejects.toBe(failure);
  }
});

/** The verified layout's tree for a viewer whose identity carries *fields*. */
async function verifiedLayout(fields: Partial<Identity>) {
  vi.mocked(authenticatedIdentity).mockResolvedValue({ ...alice, email: "alice@example.test", ...fields });
  const layout = await renderLayout();
  return (layout.props.children as ReactElement<{ children: unknown[] }>).props.children;
}

it("starts the token mint from one static script ahead of the shell, only for a verified viewer with Zero on", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  const [script, shell] = await verifiedLayout({ canReview: true });
  const element = script as ReactElement<{ "data-scope": string; dangerouslySetInnerHTML: { __html: string } }>;
  expect(element.type).toBe("script");
  expect(element.props["data-scope"]).toBe(JSON.stringify(["ge-alice", "contributor", true]));
  expect(element.props.dangerouslySetInnerHTML.__html).toBe(EARLY_MINT_SCRIPT);
  expect(EARLY_MINT_SCRIPT).not.toMatch(/ge-alice|alice@example\.test/);
  expect((shell as ReactElement).type).toBe(AccountScopedShell);
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "");
  const [disabled] = await verifiedLayout({});
  expect(disabled).toBe(false);
});

it("keeps an opaque account id inert in the script's attribute", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  const [script] = await verifiedLayout({ userId: "</script><script>alert(1)</script>\"" });
  const html = renderToStaticMarkup(script as ReactElement);
  expect(html.match(/<script/g)).toHaveLength(1);
  expect(html).toContain("&lt;/script&gt;&lt;script&gt;alert(1)&lt;/script&gt;");
});

it("never asks for a session on the local identity branch, and emits no early-mint script there", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  const layout = await renderLayout();
  expect(authenticatedIdentity).not.toHaveBeenCalled();
  expect(JSON.stringify(layout, (key, value) => (key === "_owner" || key === "_store" ? undefined : value))).not.toContain("__geEarlyMint");
});
