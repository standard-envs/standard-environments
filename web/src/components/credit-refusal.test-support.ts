import { screen, within } from "@testing-library/react";
import { expect } from "vitest";

/** The sentence a launch refused for spent prepaid credit answers with. */
export const CREDIT_REFUSAL =
  "the organization this launch is billed to has no prepaid credit left; an owner must add credit in Settings → Usage before new work starts";

/** Expect *holder* to say the whole refusal and link its Settings → Usage to the balance. */
export function expectUsageLink(holder: HTMLElement) {
  expect(holder.textContent?.toLowerCase()).toContain(CREDIT_REFUSAL.toLowerCase());
  expect(within(holder).getByRole("link", { name: "Settings → Usage" })).toHaveAttribute("href", "/settings?section=usage#balance");
}

/** Wait for the balance link, then `expectUsageLink` on the alert that holds it. */
export async function expectUsageAlert() {
  const link = await screen.findByRole("link", { name: "Settings → Usage" });
  expectUsageLink(link.closest<HTMLElement>("[role=alert]")!);
}
