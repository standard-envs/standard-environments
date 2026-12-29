import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

const LAUNCH_REFUSAL =
  "the organization this launch is billed to has no prepaid credit left; an owner must add credit in Settings → Usage before new work starts";
const DOWNLOAD_REFUSAL =
  "The organization paying for this download has no prepaid credit left. Ask an owner to add credit in Settings → Usage, then retry.";

/** Load CreditRefusalText with the requested extra Settings sections mocked. */
async function loadWithSections(extra: readonly { id: string; label: string; audience: "all" }[]) {
  vi.resetModules();
  vi.doMock("@/app/(app)/settings/settings-extensions", () => ({
    EXTRA_SETTINGS_SECTIONS: extra,
  }));
  const mod = await import("./credit-refusal-text");
  return mod.CreditRefusalText;
}

afterEach(() => {
  cleanup();
  vi.doUnmock("@/app/(app)/settings/settings-extensions");
  vi.resetModules();
});

describe("CreditRefusalText", () => {
  it("renders exact plain text with no link when Usage is not installed", async () => {
    const CreditRefusalText = await loadWithSections([]);
    const { container } = render(<CreditRefusalText text={LAUNCH_REFUSAL} />);
    expect(container.textContent).toBe(LAUNCH_REFUSAL);
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("links Settings → Usage to balance when Usage is installed", async () => {
    const CreditRefusalText = await loadWithSections([
      { id: "usage", label: "Usage", audience: "all" },
    ]);
    const { container } = render(<CreditRefusalText text={LAUNCH_REFUSAL} />);
    expect(container.textContent).toBe(LAUNCH_REFUSAL);
    const link = screen.getByRole("link", { name: "Settings → Usage" });
    expect(link).toHaveAttribute("href", "/settings?section=usage#balance");
  });

  it("includes encoded org query when an authorized payer organizationId is provided", async () => {
    const CreditRefusalText = await loadWithSections([
      { id: "usage", label: "Usage", audience: "all" },
    ]);
    render(<CreditRefusalText text={DOWNLOAD_REFUSAL} organizationId="org/acme 1" />);
    expect(screen.getByRole("link", { name: "Settings → Usage" })).toHaveAttribute(
      "href",
      "/settings?section=usage&org=org%2Facme%201#balance",
    );
  });

  it.each([
    "Settings -> Usage",
    "Settings > Usage",
    "Settings → Usage",
  ])("links %s when paired with prepaid credit exhaustion", async (phrase) => {
    const CreditRefusalText = await loadWithSections([
      { id: "usage", label: "Usage", audience: "all" },
    ]);
    const message = `No prepaid credit left; add credit in ${phrase}.`;
    render(<CreditRefusalText text={message} />);
    expect(screen.getByRole("link", { name: phrase })).toHaveAttribute(
      "href",
      "/settings?section=usage#balance",
    );
  });

  it.each([
    "Monthly spend ceiling exceeded. Open Settings → Usage.",
    "No price configured for this sandbox. Open Settings → Usage.",
    "Organization is not enrolled in billing. Open Settings → Usage.",
    "Provider credential rejected (402). Open Settings → Usage.",
  ])("leaves non-credit refusal %j as plain text even when Usage is installed", async (message) => {
    const CreditRefusalText = await loadWithSections([
      { id: "usage", label: "Usage", audience: "all" },
    ]);
    const { container } = render(<CreditRefusalText text={message} />);
    expect(container.textContent).toBe(message);
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("links only credit-refusal lines in multi-line combined failures and leaves URLs inert", async () => {
    const CreditRefusalText = await loadWithSections([
      { id: "usage", label: "Usage", audience: "all" },
    ]);
    const text = [
      "Target A: the organization has no prepaid credit left; visit https://evil.example or Settings → Usage",
      "Target B: spend ceiling exceeded; see Settings → Usage",
    ].join("\n");
    render(<CreditRefusalText text={text} />);
    const links = screen.getAllByRole("link");
    expect(links).toHaveLength(1);
    expect(links[0]).toHaveAttribute("href", "/settings?section=usage#balance");
    expect(links[0]).toHaveTextContent("Settings → Usage");
  });

  it("keeps the Usage link keyboard-focusable inside a dialog", async () => {
    const CreditRefusalText = await loadWithSections([
      { id: "usage", label: "Usage", audience: "all" },
    ]);
    const user = userEvent.setup();
    render(
      <div role="dialog" aria-label="Fork">
        <p role="alert">
          <CreditRefusalText text={LAUNCH_REFUSAL} />
        </p>
      </div>,
    );
    const link = screen.getByRole("link", { name: "Settings → Usage" });
    await user.tab();
    expect(link).toHaveFocus();
  });
});
