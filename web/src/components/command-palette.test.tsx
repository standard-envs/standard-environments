import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const push = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));

import { IdentityProvider, VISITOR } from "@/lib/identity";

import { CommandPalette, openCommandPalette } from "./command-palette";

afterEach(() => push.mockClear());

describe("CommandPalette for a visitor", () => {
  it("routes a private page through sign-in and opens Benchmarks directly", () => {
    render(
      <IdentityProvider initialIdentity={VISITOR}>
        <CommandPalette />
      </IdentityProvider>,
    );
    act(() => openCommandPalette());

    fireEvent.click(screen.getByText("Go to Tasks"));
    expect(push).toHaveBeenLastCalledWith("/auth/sign-in?returnTo=%2Ftasks");

    act(() => openCommandPalette());
    fireEvent.click(screen.getByText("Go to Benchmarks"));
    expect(push).toHaveBeenLastCalledWith("/benchmarks");
  });
});
