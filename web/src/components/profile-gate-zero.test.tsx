import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, expect, it, vi } from "vitest";

import type { ZeroViewerProfile } from "@/lib/zero-reads";

/** The replica's profile row for this test. */
const replica = vi.hoisted(() => ({ row: undefined as ZeroViewerProfile | undefined }));

vi.mock("@/lib/zero-reads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroViewerProfile: /** The row this test holds. */ () => replica.row,
}));

import { IdentityProvider } from "@/lib/identity";

import { ProfileGate } from "./profile-gate";

const IDENTITY = { userId: "friend", role: "contributor" as const, displayName: "", canReview: false };
const PROFILE: ZeroViewerProfile = { userId: "friend", firstName: null, lastName: null, githubUsername: null,
  linkedinUrl: null, websiteUrl: null, profileComplete: false, recordGatewayCalls: true };

/** A query client and the verified identity around the gate. */
function wrapper({ children }: { children: ReactNode }) {
  return (
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <IdentityProvider initialIdentity={IDENTITY}>{children}</IdentityProvider>
    </QueryClientProvider>
  );
}

beforeEach(/** Start each test with no replica row. */ () => {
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
  expect(fetchMock).not.toHaveBeenCalled();
});
