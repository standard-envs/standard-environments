import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({ notFound: vi.fn(() => { throw new Error("not-found"); }) }));

import SignIn from "./page";

beforeEach(() => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.stubEnv("GE_ENVIRONMENT_NAME", "local");
  vi.stubEnv("GE_WEB_OPEN_SIGN_UP", undefined);
});
afterEach(() => vi.unstubAllEnvs());

it("defaults to invite-only sign-in without a Create account link", async () => {
  render(await SignIn({ searchParams: Promise.resolve({ returnTo: "/tasks/123?tab=history" }) }));
  expect(screen.getByRole("heading", { name: "Sign in to standard environments" })).toBeInTheDocument();
  expect(screen.getByText(/Access is by invitation/)).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "Create account" })).toBeNull();
  expect(screen.getByRole("link", { name: "Continue" })).toHaveAttribute(
    "href", `/auth/start?returnTo=${encodeURIComponent("/tasks/123?tab=history")}`,
  );
});

it("offers sign-in and account creation when GE_WEB_OPEN_SIGN_UP is true", async () => {
  vi.stubEnv("GE_WEB_OPEN_SIGN_UP", "true");
  render(await SignIn({ searchParams: Promise.resolve({ returnTo: "/tasks/123?tab=history" }) }));
  expect(screen.getByRole("heading", { name: "Sign in to standard environments" })).toBeInTheDocument();
  expect(screen.getByText(/Sign in or create an account with Google, GitHub, or an email code/)).toBeInTheDocument();
  expect(screen.queryByText(/Access is by invitation/)).toBeNull();
  expect(screen.getByRole("link", { name: "Continue" })).toHaveAttribute(
    "href", `/auth/start?returnTo=${encodeURIComponent("/tasks/123?tab=history")}`,
  );
  expect(screen.getByRole("link", { name: "Create account" })).toHaveAttribute(
    "href", `/auth/start?screen=sign-up&returnTo=${encodeURIComponent("/tasks/123?tab=history")}`,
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

it("offers sign-in and account creation as plain links when open sign-up is enabled", async () => {
  vi.stubEnv("GE_WEB_OPEN_SIGN_UP", "true");
  render(await SignIn({ searchParams: Promise.resolve({}) }));
  expect(screen.getAllByRole("link").map((link) => link.getAttribute("href"))).toEqual(["https://standardenvs.com/terms/", "/auth/start?returnTo=%2Fbenchmarks", "/auth/start?screen=sign-up&returnTo=%2Fbenchmarks"]);
});

it("drops a hostile return path before it reaches the handoff link", async () => {
  vi.stubEnv("GE_WEB_OPEN_SIGN_UP", "true");
  render(await SignIn({ searchParams: Promise.resolve({ returnTo: "//evil.invalid/x" }) }));
  expect(screen.getByRole("link", { name: "Continue" })).toHaveAttribute("href", "/auth/start?returnTo=%2Fbenchmarks");
  expect(screen.getByRole("link", { name: "Create account" })).toHaveAttribute("href", "/auth/start?screen=sign-up&returnTo=%2Fbenchmarks");
});

it("is not a login step in development identity mode", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");
  await expect(SignIn({ searchParams: Promise.resolve({}) })).rejects.toThrow("not-found");
});

it("explains step-up reauthentication and preserves reauth=1 on the handoff link", async () => {
  vi.stubEnv("GE_WEB_OPEN_SIGN_UP", "true");
  render(
    await SignIn({
      searchParams: Promise.resolve({ returnTo: "/settings?section=failed-runs", reauth: "1" }),
    }),
  );
  expect(screen.getByText(/Confirm your identity/)).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "Create account" })).toBeNull();
  expect(screen.getByRole("link", { name: "Continue" })).toHaveAttribute(
    "href",
    `/auth/start?returnTo=${encodeURIComponent("/settings?section=failed-runs")}&reauth=1`,
  );
});
