import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import SignedOut from "./page";

it("explains that authorized work continues and provides a sign-in link", async () => {
  render(await SignedOut({ searchParams: Promise.resolve({}) }));
  expect(screen.getByRole("heading", { name: "You’re signed out" })).toBeInTheDocument();
  expect(screen.getByText(/Already authorized runs continue/)).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Sign in" })).toHaveAttribute("href", "/auth/sign-in");
});

it("explains the recovery path for an unverified account", async () => {
  render(await SignedOut({ searchParams: Promise.resolve({ reason: "unverified" }) }));
  expect(screen.getByRole("heading", { name: "Your account could not be verified" })).toBeInTheDocument();
  expect(screen.getByText(/Sign in with another account or ask the operator to restore it/)).toBeInTheDocument();
});
