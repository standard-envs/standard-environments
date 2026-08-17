"use client";

/**
 * Dev identity stub (SPEC D2 — no auth in the prototype).
 *
 * The seam is what matters, not the implementation: one `useIdentity()` and
 * one `capabilitiesFor()`, so adding a provider later is a change to this
 * file. `userId` is an opaque string from day one — the predecessor baked
 * Clerk's id format into a schema CHECK constraint and 17 foreign keys.
 *
 * The role switcher in the top bar exists so capability gating is testable
 * without a login: switch to `lab` and every write callback in every module
 * becomes a no-op, from the host, without any module knowing.
 */

import { useCallback, useMemo, useSyncExternalStore, type ReactNode } from "react";

import type { Identity, Role } from "@/contracts";
import type { ModuleCapabilities } from "@/modules/types";

import * as store from "./identity-store";

/**
 * Capabilities derived from the identity — the single translation between
 * "who you are" and "what the host will let a module do".
 *
 * Reviewing is a capability, not a role (SPEC §6.2): a contributor who has
 * cleared the benchmark's talent filter gets `canReview` without becoming an
 * admin, which is what removes the entire subrole system.
 */
export function capabilitiesFor(identity: Identity): ModuleCapabilities {
  const isAdmin = identity.role === "admin";
  return {
    canWrite: isAdmin || identity.role === "contributor",
    canReview: isAdmin || identity.canReview,
    isAdmin,
  };
}

/**
 * Kept as a component so the tree has an obvious place for a real provider to
 * land. The value itself lives in an external store, which is what lets the
 * localStorage read happen after commit instead of during render.
 */
export function IdentityProvider({ children }: { children: ReactNode }) {
  return <>{children}</>;
}

export interface IdentityContextValue {
  identity: Identity;
  capabilities: ModuleCapabilities;
  setRole: (role: Role) => void;
  setCanReview: (value: boolean) => void;
}

export function useIdentity(): IdentityContextValue {
  const identity = useSyncExternalStore(
    store.subscribe,
    store.getSnapshot,
    store.getServerSnapshot,
  );

  const setRole = useCallback((role: Role) => {
    store.setIdentity(store.PRESETS[role]);
  }, []);

  const setCanReview = useCallback(
    (canReview: boolean) => {
      store.setIdentity({ ...identity, canReview });
    },
    [identity],
  );

  return useMemo(
    () => ({
      identity,
      capabilities: capabilitiesFor(identity),
      setRole,
      setCanReview,
    }),
    [identity, setRole, setCanReview],
  );
}
