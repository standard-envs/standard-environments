import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({ notFound: vi.fn(() => { throw new Error("not-found"); }) }));

import SignIn from "./page";

beforeEach(() => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "oidc");
  vi.stubEnv("GE_ENVIRONMENT_NAME", "local");
});
afterEach(() => vi.unstubAllEnvs());

it("says access is by invitation, continues to the WorkOS handoff with the return path and links back to benchmarks", async () => {
  render(await SignIn({ searchParams: Promise.resolve({ returnTo: "/tasks/123?tab=history" }) }));
  expect(screen.getByRole("heading", { name: "Sign in to general environments" })).toBeInTheDocument();
  expect(screen.getByText(/Access is by invitation/)).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Continue" })).toHaveAttribute(
    "href", `/auth/start?returnTo=${encodeURIComponent("/tasks/123?tab=history")}`,
  );
  expect(screen.getByRole("link", { name: "Browse benchmarks" })).toHaveAttribute("href", "/benchmarks");
});

it("drops a hostile return path before it reaches the handoff link", async () => {
  render(await SignIn({ searchParams: Promise.resolve({ returnTo: "//evil.invalid/x" }) }));
  expect(screen.getByRole("link", { name: "Continue" })).toHaveAttribute("href", "/auth/start?returnTo=%2Ftasks");
});

it("is not a login step in development identity mode", async () => {
  vi.stubEnv("GE_IDENTITY__BACKEND", "dev_header");
  await expect(SignIn({ searchParams: Promise.resolve({}) })).rejects.toThrow("not-found");
});
