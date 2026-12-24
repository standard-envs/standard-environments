import "server-only";

import { connection } from "next/server";

import type { Identity } from "@/contracts";
import { SIGN_IN_UNAVAILABLE } from "@/lib/auth-config";
import { SITE_NAME } from "@/lib/site";

/** GE could not answer the account check; this is not a rejected session. */
export class IdentityUnavailableError extends Error {
  /** Use the same safe account verification message for every transient failure. */
  constructor(cause?: unknown) {
    super(`Your ${SITE_NAME} account could not be verified. Please try again.`, { cause });
  }
}

/** The signed-in viewer's account. This build signs nobody in, so with OIDC configured it refuses. */
export async function authenticatedIdentity(): Promise<Identity> {
  // The web image is built with OIDC configured, so a page prerendered there must not reach the refusal.
  await connection();
  throw new Error(SIGN_IN_UNAVAILABLE);
}
