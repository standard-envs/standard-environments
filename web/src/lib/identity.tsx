"use client";

/** Verified GE identity in authenticated layouts; dev fixtures stay local. */

import { createContext, useContext, useCallback, useMemo, useSyncExternalStore, type ReactNode } from "react";

import type { Identity, Role } from "@/contracts";
import type { ModuleCapabilities } from "@/modules/types";

import * as store from "./identity-store";

const VerifiedIdentity = createContext<Identity | null>(null);
const noSubscription = () => () => {};

/**
 * Capabilities derived from the identity — the single translation between
 * "who you are" and "what the host will let a module do".
 *
 * Reviewing is a capability, not a role (SPEC §6.2): a contributor who has
 * cleared the benchmark's talent filter gets `canReview` without becoming an
 * admin, which is what removes the entire subrole system.
 */
export function capabilitiesFor(identity: Identity): ModuleCapabilities {
  const isOwner = identity.role === "admin";
  const isAdmin = isOwner || identity.role === "dev";
  return {
    canWrite: isAdmin || identity.role === "contributor",
    canReview: isAdmin || identity.canReview,
    isAdmin,
    isOwner,
  };
}

/** The word each role is shown as, one row each; a role is never shown as a person's name. */
const ROLE_LABELS: Readonly<Record<Role, string>> = {
  contributor: "contributor",
  lab: "lab",
  dev: "dev",
  admin: "admin",
};

/** The label every screen prints for a role. */
export function roleLabel(role: Role): string {
  return ROLE_LABELS[role];
}

/** Supply server-verified metadata without exposing session tokens. */
export function IdentityProvider({ children, initialIdentity }: { children: ReactNode; initialIdentity?: Identity }) {
  return <VerifiedIdentity.Provider value={initialIdentity ?? null}>{children}</VerifiedIdentity.Provider>;
}

export interface IdentityContextValue {
  isDevelopment: boolean;
  identity: Identity;
  capabilities: ModuleCapabilities;
  setRole: (role: Role) => void;
  setCanReview: (value: boolean) => void;
}

export function useIdentity(): IdentityContextValue {
  const verified = useContext(VerifiedIdentity);
  const developmentIdentity = useSyncExternalStore(
    verified ? noSubscription : store.subscribe,
    verified ? store.getServerSnapshot : store.getSnapshot,
    store.getServerSnapshot,
  );
  const identity = verified ?? developmentIdentity;

  const setRole = useCallback((role: Role) => {
    if (verified) return;
    store.setIdentity(store.PRESETS[role]);
  }, [verified]);

  const setCanReview = useCallback(
    (canReview: boolean) => {
      if (verified) return;
      store.setIdentity({ ...identity, canReview });
    },
    [identity, verified],
  );

  return useMemo(
    () => ({
      isDevelopment: verified === null,
      identity,
      capabilities: capabilitiesFor(identity),
      setRole,
      setCanReview,
    }),
    [identity, setRole, setCanReview, verified],
  );
}
