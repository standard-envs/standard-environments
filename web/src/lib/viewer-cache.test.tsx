import { QueryClient, useQuery, useQueryClient } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { useEffect } from "react";
import { afterEach, beforeEach, expect, it } from "vitest";

import type { Identity } from "@/contracts";
import { peopleKeys } from "@/data/people-keys";

import { IdentityProvider } from "./identity";
import * as store from "./identity-store";
import { ViewerQueryClient } from "./viewer-cache";

/** The old viewer's months, read by the first client. */
const OLD_MONTHS = [{ month: "2026-09" }];
/** The new viewer's months, read only after the client is replaced. */
const NEW_MONTHS = [{ month: "2026-10" }];
/** The owner list seeded under the first client. */
const PEOPLE = { people: [], deletionSync: null };

/** A signed-in user for the verified-identity cases. */
const admin: Identity = { userId: "usr-admin", displayName: "Admin", role: "admin", canReview: true };
/** A second signed-in user, whose cache must not be the first user's. */
const other: Identity = { userId: "usr-other", displayName: "Other", role: "admin", canReview: true };

let reads = 0;
let current: QueryClient | undefined;

/** Record the client the provider currently supplies. */
function ClientProbe() {
  const client = useQueryClient();
  useEffect(/** Capture the mounted client for cache assertions. */ () => { current = client; }, [client]);
  return null;
}

/** Read a month list, counting each fetch; a viewer change replaces the whole client, so any key shows it. */
function MonthsProbe() {
  const months = useQuery({
    queryKey: ["months"],
    queryFn: /** Answer the next viewer after a remount. */ async () => {
      reads += 1;
      return reads === 1 ? OLD_MONTHS : NEW_MONTHS;
    },
    staleTime: Infinity,
  });
  return <p>{months.data?.[0]?.month ?? "none"}</p>;
}

/** Seed the owner-only cache the identity change must not carry over. */
function seedPeople(client: QueryClient): void {
  client.setQueryData(peopleKeys.all, PEOPLE);
}

/** Render the viewer-scoped client around the probes through the dev store. */
function renderDevelopment() {
  return render(
    <ViewerQueryClient>
      <ClientProbe />
      <MonthsProbe />
    </ViewerQueryClient>,
  );
}

/** Render the viewer-scoped client around the probes with a verified identity. */
function verifiedView(identity: Identity) {
  return (
    <IdentityProvider initialIdentity={identity}>
      <ViewerQueryClient>
        <ClientProbe />
        <MonthsProbe />
      </ViewerQueryClient>
    </IdentityProvider>
  );
}

beforeEach(/** Reset the store, the fetch counter and the captured client. */ () => {
  window.localStorage.clear();
  store.setIdentity(store.PRESETS.contributor);
  reads = 0;
  current = undefined;
});
afterEach(/** Unmount each rendered tree. */ () => cleanup());

it("gives a changed dev identity a fresh empty cache", /** Prove a role switch cannot show the previous user's rows. */ async () => {
  renderDevelopment();
  expect(await screen.findByText("2026-09")).toBeVisible();
  await waitFor(/** Wait for the client probe's effect. */ () => expect(current).toBeDefined());
  const first = current!;
  seedPeople(first);

  act(/** Switch to the admin fixture. */ () => store.setIdentity(store.PRESETS.admin));

  expect(await screen.findByText("2026-10")).toBeVisible();
  expect(reads).toBe(2);
  await waitFor(/** Wait for the replacement client. */ () => expect(current).not.toBe(first));
  expect(current!.getQueryData(peopleKeys.all)).toBeUndefined();
});

it.each([
  "/benchmarks/custom/11111111-0000-4000-8000-0000000000aa",
  "/benchmarks/benchmark",
])("clears the prior viewer's workflow filters above the remounted benchmark page %s", (path) => {
  window.history.replaceState(null, "", `${path}?view=leaderboard&compare=keep&group_by=seat&kind=team`);
  try {
    renderDevelopment();
    expect(window.location.search).toContain("group_by=seat");
    act(() => store.setIdentity(store.PRESETS.admin));
    expect(window.location.search).toBe("?view=leaderboard&compare=keep");
  } finally { window.history.replaceState(null, "", "/"); }
});

it.each(["/benchmarks/custom", "/benchmarks/analyses/example"])("leaves other benchmark routes alone on viewer changes (%s)", (path) => {
  window.history.replaceState(null, "", `${path}?kind=team`);
  try {
    renderDevelopment();
    act(() => store.setIdentity(store.PRESETS.admin));
    expect(window.location.search).toBe("?kind=team");
  } finally { window.history.replaceState(null, "", "/"); }
});

it("keeps the cache when the dev identity scope is unchanged", /** A same-user rename or token refresh must not wipe the cache. */ async () => {
  store.setIdentity(store.PRESETS.admin);
  renderDevelopment();
  expect(await screen.findByText("2026-09")).toBeVisible();
  await waitFor(/** Wait for the client probe's effect. */ () => expect(current).toBeDefined());
  const first = current!;
  seedPeople(first);

  act(/** Update the name without changing user, role or review capability. */ () =>
    store.setIdentity({ ...store.PRESETS.admin, displayName: "Renamed Admin" }));

  expect(current).toBe(first);
  expect(reads).toBe(1);
  expect(screen.getByText("2026-09")).toBeVisible();
  expect(first.getQueryData(peopleKeys.all)).toEqual(PEOPLE);
});

it("gives a same-user role change a fresh empty cache", /** Prove role is part of the viewer scope. */ async () => {
  store.setIdentity(store.PRESETS.admin);
  renderDevelopment();
  expect(await screen.findByText("2026-09")).toBeVisible();
  await waitFor(/** Wait for the client probe's effect. */ () => expect(current).toBeDefined());
  const first = current!;
  seedPeople(first);

  act(/** Change only the role, keeping the same user. */ () =>
    store.setIdentity({ ...store.PRESETS.admin, role: "dev" }));

  expect(await screen.findByText("2026-10")).toBeVisible();
  expect(reads).toBe(2);
  await waitFor(/** Wait for the replacement client. */ () => expect(current).not.toBe(first));
  expect(current!.getQueryData(peopleKeys.all)).toBeUndefined();
});

it("gives a same-user canReview change a fresh empty cache", /** Prove review capability is part of the viewer scope. */ async () => {
  store.setIdentity(store.PRESETS.admin);
  renderDevelopment();
  expect(await screen.findByText("2026-09")).toBeVisible();
  await waitFor(/** Wait for the client probe's effect. */ () => expect(current).toBeDefined());
  const first = current!;
  seedPeople(first);

  act(/** Withdraw review capability from the same user. */ () =>
    store.setIdentity({ ...store.PRESETS.admin, canReview: false }));

  expect(await screen.findByText("2026-10")).toBeVisible();
  expect(reads).toBe(2);
  await waitFor(/** Wait for the replacement client. */ () => expect(current).not.toBe(first));
  expect(current!.getQueryData(peopleKeys.all)).toBeUndefined();
});

it("gives a changed verified user a fresh empty cache", /** Cover the real WorkOS identity path, not only the dev switcher. */ async () => {
  const view = render(verifiedView(admin));
  expect(await screen.findByText("2026-09")).toBeVisible();
  await waitFor(/** Wait for the client probe's effect. */ () => expect(current).toBeDefined());
  const first = current!;
  seedPeople(first);

  view.rerender(verifiedView({ ...admin, displayName: "Admin refreshed" }));
  expect(current).toBe(first);
  expect(reads).toBe(1);
  expect(screen.getByText("2026-09")).toBeVisible();
  expect(first.getQueryData(peopleKeys.all)).toEqual(PEOPLE);

  view.rerender(verifiedView(other));

  expect(await screen.findByText("2026-10")).toBeVisible();
  expect(reads).toBe(2);
  await waitFor(/** Wait for the replacement client. */ () => expect(current).not.toBe(first));
  expect(current!.getQueryData(peopleKeys.all)).toBeUndefined();
});
