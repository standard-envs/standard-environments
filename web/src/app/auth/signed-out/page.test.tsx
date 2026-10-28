import { render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

vi.mock(
  "next/navigation",
  /** Rendering a server page outside Next needs navigation without a mounted router. */
  () => ({
    redirect: vi.fn(
      /** Next's redirect aborts rendering; the sentinel also exposes its destination. */
      (url: string) => {
        throw new Error(`redirect:${url}`);
      },
    ),
  }),
);

import { redirect } from "next/navigation";
import SignedOut from "./page";

afterEach(vi.clearAllMocks);

/** Covers provider callbacks without a reason and stale bookmarks with an obsolete reason. */
it.each([undefined, "other"])("redirects a signed-out visit with reason %s to the site root", async (reason) => {
  await expect(SignedOut({ searchParams: Promise.resolve({ reason }) })).rejects.toThrow("redirect:/");
  expect(redirect).toHaveBeenCalledExactlyOnceWith("/");
});

/** Rejected-account logout supplies this reason so the user can request recovery. */
it("explains the recovery path for an unverified account", async () => {
  render(await SignedOut({ searchParams: Promise.resolve({ reason: "unverified" }) }));
  expect(redirect).not.toHaveBeenCalled();
  expect(screen.getByRole("heading", { name: "Your account could not be verified" })).toBeInTheDocument();
  expect(screen.getByText(/Sign in with another account or ask the operator to restore it/)).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Sign in" })).toHaveAttribute("href", "/auth/sign-in");
});
