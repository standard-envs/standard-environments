import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, expect, it, vi } from "vitest";

import { clearPendingWrites, pendingWrites } from "@/lib/pending-writes";
import { profileWriteKey } from "@/data/profile-hooks";
import type { ZeroViewerProfile } from "@/lib/zero-reads";

/** The replica's profile row for this test. */
const replica = vi.hoisted(() => ({ row: undefined as ZeroViewerProfile | undefined }));

vi.mock("@/lib/zero-reads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroViewerProfile: /** The row this test holds. */ () => replica.row,
}));

import { IdentityProvider } from "@/lib/identity";

import { AnalyticsConsentProvider } from "./analytics-consent";
import { ProfileGate } from "./profile-gate";

const IDENTITY = { userId: "friend", role: "contributor" as const, displayName: "", canReview: false };
const PROFILE: ZeroViewerProfile = { userId: "friend", firstName: null, lastName: null, githubUsername: null,
  linkedinUrl: null, websiteUrl: null, profileComplete: false, recordGatewayCalls: true,
  onboardingPending: null, building: null, heardAbout: null };

/** A query client and the verified identity around the gate. */
function wrapper({ children }: { children: ReactNode }) {
  return (
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <IdentityProvider initialIdentity={IDENTITY}>{children}</IdentityProvider>
    </QueryClientProvider>
  );
}

beforeEach(/** Start each test with no replica row. */ () => {
  clearPendingWrites();
  replica.row = undefined;
  vi.unstubAllGlobals();
});

it("adds and removes the name banner as the replica's row changes, with no REST read", /** The banner follows the row. */ async () => {
  replica.row = PROFILE;
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const gate = render(<ProfileGate><div>Page</div></ProfileGate>, { wrapper });
  expect(screen.getByRole("status")).toHaveTextContent("Add your first and last name");

  replica.row = { ...PROFILE, firstName: "Ada", lastName: "Lovelace", profileComplete: true };
  gate.rerender(<ProfileGate><div>Page</div></ProfileGate>);
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(screen.queryByText(/What are you building/)).not.toBeInTheDocument();
  expect(fetchMock).not.toHaveBeenCalled();
});

it("lets a new account with prefilled names skip both questions once", /** A blank save changes only the prompt. */ async () => {
  replica.row = { ...PROFILE, firstName: "Ada", lastName: "Lovelace", profileComplete: true, onboardingPending: true };
  const put = vi.fn<typeof fetch>().mockResolvedValue(Response.json({
    first_name: "Ada", last_name: "Lovelace", github_username: null, linkedin_url: null, website_url: null,
    display_name: "Ada Lovelace", role: "contributor", email: null, profile_complete: true,
    onboarding_pending: false, building: null, heard_about: null,
  }));
  vi.stubGlobal("fetch", put);
  const gate = render(<ProfileGate><div>Page</div></ProfileGate>, { wrapper });
  expect(screen.getByText("Page")).toBeVisible();
  expect(screen.queryByLabelText(/What are you building\?/)).toBeInTheDocument();
  expect(screen.getByLabelText(/What are you building\?/)).not.toBeRequired();
  expect(screen.getByLabelText(/Where did you hear about us\?/)).not.toBeRequired();
  expect(screen.getByLabelText("First name")).toHaveValue("Ada");
  expect(screen.getByLabelText("Last name")).toHaveValue("Lovelace");
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(/** No prompt while the replica still holds the old account. */ () => {
    expect(screen.queryByLabelText(/What are you building/)).not.toBeInTheDocument();
  });
  expect(put).toHaveBeenCalledExactlyOnceWith(expect.stringMatching(/settings\/profile$/), expect.objectContaining({ method: "PUT" }));
  expect(JSON.parse(String(put.mock.calls[0]![1]?.body))).toEqual({
    first_name: "Ada", last_name: "Lovelace", onboarding: { building: "", heard_about: "" },
  });
  expect(pendingWrites(profileWriteKey("friend"))).toHaveLength(1);
  replica.row = { ...replica.row, onboardingPending: false };
  gate.rerender(<ProfileGate><div>Page</div></ProfileGate>);
  expect(pendingWrites(profileWriteKey("friend"))).toHaveLength(0);
  expect(screen.queryByLabelText(/Where did you hear/)).not.toBeInTheDocument();
});

it("explains where answers go when PostHog is configured", /** A Google-only site does not send answers. */ () => {
  replica.row = { ...PROFILE, onboardingPending: true };
  /** Show the welcome form under the deployment's analytics settings. */
  const welcome = (posthogKey: string | null) => (
    <AnalyticsConsentProvider settings={{ gtmId: "GTM-TEST", posthogKey }}>
      <ProfileGate><div>Page</div></ProfileGate>
    </AnalyticsConsentProvider>
  );
  const gate = render(welcome("example"), { wrapper });
  const disclosure = "If you allow analytics, PostHog adds these answers to your profile.";
  expect(screen.getByRole("form", { name: "Welcome" })).toHaveTextContent(disclosure);
  gate.rerender(welcome(null));
  expect(screen.getByRole("form", { name: "Welcome" })).not.toHaveTextContent("PostHog");
});

it("discards unsaved answers on account change", /** Pending accounts must have separate drafts. */ () => {
  replica.row = { ...PROFILE, onboardingPending: true };
  const client = new QueryClient();
  /** Change the verified identity without tearing down the surrounding React tree. */
  function account(userId: string) {
    return (
      <QueryClientProvider client={client}>
        <IdentityProvider initialIdentity={{ ...IDENTITY, userId }}>
          <ProfileGate><div>Page</div></ProfileGate>
        </IdentityProvider>
      </QueryClientProvider>
    );
  }
  const gate = render(account("friend"));
  fireEvent.change(screen.getByLabelText(/What are you building/), { target: { value: "Private plans" } });
  replica.row = { ...replica.row, userId: "another" };
  gate.rerender(account("another"));
  expect(screen.getByLabelText(/What are you building/)).toHaveValue("");
});
