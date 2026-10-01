import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import type { AppSelectionCatalog } from "@/data/authoring-client";

import { AppSelector } from "./app-selector";

const CATALOG: AppSelectionCatalog = {
  baseImages: [
    { imageId: "base-a", reference: "registry/base-a@sha256:aa", origin: "platform" },
    { imageId: "base-b", reference: "registry/base-b@sha256:bb", origin: "platform" },
  ],
  apps: [
    {
      appId: "app-sheets",
      slug: "sheets",
      name: "Sheets",
      description: null,
      version: "1.0.0",
      domains: ["finance"],
      tools: [],
      credentials: [],
      isStateful: false,
    },
    {
      appId: "app-ledger",
      slug: "ledger",
      name: "Ledger",
      description: null,
      version: "1.0.0",
      domains: ["finance"],
      tools: [],
      credentials: [],
      isStateful: true,
    },
  ],
};

/** Renders the selector over the fixture catalog, reporting staged choices to `staged`. */
function renderSelector(staged: (value: boolean) => void, initialBaseImageId: string | null) {
  render(
    <AppSelector
      catalog={CATALOG}
      selectedSlugs={[]}
      initialBaseImageId={initialBaseImageId}
      pending={false}
      onApply={vi.fn()}
      onStagedChange={staged}
    />,
  );
}

describe("AppSelector staged choices", () => {
  // Code review, PR 577: choices not yet applied lived only here, so Save version
  // minted the older revision and its redirect discarded them.
  it("reports choices made but not applied, and clears when they match the draft again", async () => {
    const staged = vi.fn();
    const user = userEvent.setup();
    renderSelector(staged, "base-a");

    expect(staged).toHaveBeenLastCalledWith(false);
    await user.click(screen.getByRole("checkbox", { name: "Select Sheets" }));
    expect(staged).toHaveBeenLastCalledWith(true);
    await user.click(screen.getByRole("checkbox", { name: "Select Sheets" }));
    expect(staged).toHaveBeenLastCalledWith(false);
    await user.selectOptions(screen.getByRole("combobox", { name: "Certified base image" }), "base-b");
    expect(staged).toHaveBeenLastCalledWith(true);
  });

  // Code review, PR 577: an unticked state-dump box stayed staged after its stateful
  // app was deselected, hiding the only control that could clear it.
  it("drops the state-dump choice once no stateful app is selected", async () => {
    const staged = vi.fn();
    const user = userEvent.setup();
    renderSelector(staged, "base-a");

    await user.click(screen.getByRole("checkbox", { name: "Select Ledger" }));
    await user.click(screen.getByRole("checkbox", { name: /state dumps/ }));
    await user.click(screen.getByRole("checkbox", { name: "Select Ledger" }));

    expect(staged).toHaveBeenLastCalledWith(false);
  });

  it("does not count the default base image it fell back to as a staged choice", () => {
    const staged = vi.fn();
    renderSelector(staged, null);

    expect(staged).toHaveBeenLastCalledWith(false);
  });
});
