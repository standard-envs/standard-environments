import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { signOutAccount } from "@/app/auth/actions";

import { IdentityProvider } from "@/lib/identity";

import { ProfileGate } from "./profile-gate";

vi.mock("@/app/auth/actions", () => {
  // Keep sign-out outcomes under each test's control.
  return { signOutAccount: vi.fn() };
});

const EMPTY = {
  first_name: null, last_name: null, linkedin_url: null, github_username: null,
  website_url: null, display_name: null, email: "friend@example.com", role: "dev",
  profile_complete: false,
};

/** Render the actual completion form ahead of a private application page. */
function mount() {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <IdentityProvider initialIdentity={{ userId: "friend", role: "dev", displayName: "", canReview: false }}>
        <ProfileGate><div>Private application page</div></ProfileGate>
      </IdentityProvider>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  // Restore the browser globals replaced by each profile scenario.
  vi.unstubAllGlobals();
});

it("keeps the requested page hidden until the required profile saves successfully", async () => {
  // Saving all required fields releases the original destination.
  vi.stubGlobal("fetch", vi.fn(async (_url, init) => {
    // Return the saved form fields after PUT and the incomplete profile before it.
    return new Response(JSON.stringify(
      init?.method === "PUT" ? {
        ...EMPTY, ...JSON.parse(init.body), display_name: "Ada Lovelace", profile_complete: true,
      } : EMPTY,
    ), { status: 200 });
  }));
  mount();
  expect(screen.queryByText("Private application page")).not.toBeInTheDocument();
  await screen.findByText("friend@example.com");
  expect(screen.getByRole("heading", { name: "Complete your profile" })).toBeInTheDocument();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("First name"), "Ada");
  await user.type(screen.getByLabelText("Last name"), "Lovelace");
  await user.type(screen.getByLabelText("LinkedIn"), "https://www.linkedin.com/in/ada");
  await user.click(screen.getByRole("button", { name: "Save" }));
  await screen.findByText("Private application page");
  expect(screen.queryByRole("heading", { name: "Complete your profile" })).not.toBeInTheDocument();
});

it("keeps the application hidden on a failed read and lets the user retry", async () => {
  // A read failure must not expose protected content.
  const fetch = vi.fn()
    .mockResolvedValueOnce(new Response(JSON.stringify({ detail: "Temporarily unavailable" }), { status: 503 }))
    .mockResolvedValue(new Response(JSON.stringify({ ...EMPTY, profile_complete: true }), { status: 200 }));
  vi.stubGlobal("fetch", fetch);
  mount();
  await screen.findByRole("alert");
  expect(screen.queryByText("Private application page")).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Try again" }));
  await waitFor(() => {
    // Await the successful retry revealing the original destination.
    expect(screen.getByText("Private application page")).toBeInTheDocument();
  });
});


it("shows a sign-out failure and allows another attempt", async () => {
  // Failed sign-out leaves the incomplete profile usable and offers a retry.
  vi.stubGlobal("fetch", vi.fn(async () => {
    // Keep the incomplete profile visible during sign-out attempts.
    return new Response(JSON.stringify(EMPTY), { status: 200 });
  }));
  vi.mocked(signOutAccount).mockRejectedValueOnce(new Error("Network unavailable")).mockResolvedValueOnce(undefined);
  mount();
  await screen.findByText("friend@example.com");
  await userEvent.click(screen.getByRole("button", { name: "Sign out" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not sign out. Please try again.");
  await userEvent.click(screen.getByRole("button", { name: "Sign out" }));
  await waitFor(() => {
    // The retry must submit a second sign-out action.
    expect(signOutAccount).toHaveBeenCalledTimes(2);
  });
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});
