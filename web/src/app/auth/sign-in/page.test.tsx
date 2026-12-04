import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({ notFound: vi.fn(() => { throw new Error("not-found"); }) }));

import SignIn from "./page";

beforeEach(() => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.stubEnv("GE_ENVIRONMENT_NAME", "local");
});
afterEach(() => vi.unstubAllEnvs());

it("says access is by invitation and continues to the WorkOS handoff with the return path", async () => {
  render(await SignIn({ searchParams: Promise.resolve({ returnTo: "/tasks/123?tab=history" }) }));
  expect(screen.getByRole("heading", { name: "Sign in to standard environments" })).toBeInTheDocument();
  expect(screen.getByText(/Access is by invitation/)).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Continue" })).toHaveAttribute(
    "href", `/auth/start?returnTo=${encodeURIComponent("/tasks/123?tab=history")}`,
  );
});

/** Signing in agrees to the terms, and the terms page is linked from the sign-in page. */
it("says that signing in agrees to the terms, with the terms linked", async () => {
  render(await SignIn({ searchParams: Promise.resolve({}) }));
  const agreement = screen.getByText(/By signing in you agree to the/);
  expect(agreement).toHaveTextContent("By signing in you agree to the Terms");
  expect(agreement).toContainElement(screen.getByRole("link", { name: "Terms" }));
  const terms = screen.getByRole("link", { name: "Terms" });
  expect(terms).toHaveAttribute("href", "https://standardenvs.com/terms/");
  expect(terms).toHaveClass("underline");
  expect(terms).not.toHaveClass("inline-flex");
  expect(terms).not.toHaveClass("font-semibold");
});

it("offers no way in without an account", async () => {
  render(await SignIn({ searchParams: Promise.resolve({}) }));
  expect(screen.getAllByRole("link").map((link) => link.getAttribute("href"))).toEqual(["https://standardenvs.com/terms/", "/auth/start?returnTo=%2Fbenchmarks"]);
});

it("drops a hostile return path before it reaches the handoff link", async () => {
  render(await SignIn({ searchParams: Promise.resolve({ returnTo: "//evil.invalid/x" }) }));
  expect(screen.getByRole("link", { name: "Continue" })).toHaveAttribute("href", "/auth/start?returnTo=%2Fbenchmarks");
});

it("is not a login step in development identity mode", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");
  await expect(SignIn({ searchParams: Promise.resolve({}) })).rejects.toThrow("not-found");
});

it("explains step-up reauthentication and preserves reauth=1 on the handoff link", async () => {
  render(
    await SignIn({
      searchParams: Promise.resolve({ returnTo: "/settings?section=failed-runs", reauth: "1" }),
    }),
  );
  expect(screen.getByText(/Confirm your identity/)).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Continue" })).toHaveAttribute(
    "href",
    `/auth/start?returnTo=${encodeURIComponent("/settings?section=failed-runs")}&reauth=1`,
  );
});
