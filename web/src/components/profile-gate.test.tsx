import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { IdentityProvider } from "@/lib/identity";

import { ProfileGate } from "./profile-gate";

const EMPTY = {
  first_name: null, last_name: null, linkedin_url: null, github_username: null,
  website_url: null, display_name: null, email: "friend@example.com", role: "dev",
  profile_complete: false, onboarding_pending: null, building: null, heard_about: null,
};

/** Render a private application page behind the gate. */
function mount() {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <IdentityProvider initialIdentity={{ userId: "friend", role: "dev", displayName: "", canReview: false }}>
        <ProfileGate><div>Private application page</div></ProfileGate>
      </IdentityProvider>
    </QueryClientProvider>,
  );
}

/** Answer the profile read with *body* and *status*. */
function profileAnswers(body: unknown, status = 200) {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(body), { status })));
}

afterEach(() => {
  // Restore the browser globals replaced by each profile scenario.
  vi.unstubAllGlobals();
});

it("shows the page to an account with no name, with a banner linking to Profile", async () => {
  // Viewing needs no profile; the banner says what contributing needs.
  profileAnswers(EMPTY);
  mount();
  expect(screen.getByText("Private application page")).toBeInTheDocument();
  const banner = await screen.findByRole("status");
  expect(banner).toHaveTextContent("Add your first and last name");
  const profile = screen.getByRole("link", { name: "Settings → Profile" });
  expect(profile).toHaveAttribute("href", "/settings?section=profile");
  expect(profile).toHaveClass("underline");
  expect(profile).not.toHaveClass("inline-flex");
  expect(profile).not.toHaveClass("font-semibold");
});

it("shows no banner once the profile has a name", async () => {
  // LinkedIn stays empty: a name alone completes the profile.
  profileAnswers({ ...EMPTY, first_name: "Ada", last_name: "Lovelace", profile_complete: true });
  mount();
  await screen.findByText("Private application page");
  await vi.waitFor(() => expect(vi.mocked(fetch)).toHaveBeenCalled());
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
});

it("still shows the page when the profile cannot be read, without a banner", async () => {
  // A failed read must not hide the application or claim the profile is incomplete.
  profileAnswers({ detail: "unavailable" }, 503);
  mount();
  expect(screen.getByText("Private application page")).toBeInTheDocument();
  await vi.waitFor(() => expect(vi.mocked(fetch)).toHaveBeenCalled());
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
});

it("saves names and answers together and keeps them on error", /** Exercise the REST profile and a corrected submission. */ async () => {
  const api = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(Response.json({ ...EMPTY, onboarding_pending: true }))
    .mockResolvedValueOnce(Response.json({ detail: [{ loc: ["body", "first_name"], msg: "Enter your name" }] }, { status: 422 }))
    .mockResolvedValueOnce(Response.json({
      ...EMPTY, first_name: "Jo", last_name: "Lee", display_name: "Jo Lee", profile_complete: true,
      building: "Search", heard_about: "A friend", onboarding_pending: false,
    }));
  vi.stubGlobal("fetch", api);
  mount();
  const first = await screen.findByLabelText("First name", {}, { timeout: 400 });
  expect(first).toBeRequired();
  fireEvent.change(first, { target: { value: " " } });
  fireEvent.change(screen.getByLabelText("Last name"), { target: { value: "Lee" } });
  fireEvent.change(screen.getByLabelText(/What are you building/), { target: { value: "Search" } });
  fireEvent.change(screen.getByLabelText(/Where did you hear/), { target: { value: "A friend" } });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  expect(await screen.findByText("Enter your name")).toBeVisible();
  expect(screen.getByLabelText(/What are you building/)).toHaveValue("Search");
  fireEvent.change(first, { target: { value: "Jo" } });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(/** The accepted save removes the form. */ () => expect(screen.queryByText(/What are you building/)).toBeNull());
  expect(JSON.parse(String(api.mock.calls[2]![1]?.body))).toEqual({
    first_name: "Jo", last_name: "Lee", onboarding: { building: "Search", heard_about: "A friend" },
  });
  expect(screen.getByText("Private application page")).toBeVisible();
});
