import { z } from "zod";

import { defineModule } from "../types";

export const credentialVaultConfigSchema = z.object({
  /**
   * The D14 notice: runs on a BYO credential are for self-testing only and are
   * ineligible for delivery. On by default, because a contributor who learns
   * that at submission time has already wasted a run — and because it is the
   * sentence that makes BYO safe to offer at all.
   */
  showTierNotice: z.boolean().default(true),
  /** Off makes this a read-only inventory, which is what an audit surface
   *  wants. New controls default to the existing behaviour. */
  allowAdd: z.boolean().default(true),
  allowRevoke: z.boolean().default(true),
  /**
   * Narrows what the add form offers, so a deployment that has verified only
   * some providers' terms can offer only those without a code change (SPEC
   * §5.3c owes that verification per provider).
   *
   * Empty means "whatever the server advertises on the agent roster" — not a
   * hardcoded list. Free-form strings rather than an enum for the same reason
   * the wire schema is: the server's provider set grows, and a closed enum
   * here would make a deployment unable to name a provider its own API
   * accepts.
   */
  providers: z.array(z.string().min(1)).default([]),
});

export type CredentialVaultConfig = z.infer<typeof credentialVaultConfigSchema>;

export const credentialVaultManifest = defineModule({
  id: "credential-vault",
  name: "Credentials",
  description:
    "The per-user credential vault, OpenRouter-style: OAuth tokens and provider API keys, stored once and injected into runs as environment variables. Metadata only — no stored secret is ever readable back, by anyone.",
  version: "1.0.0",
  configSchema: credentialVaultConfigSchema,
  requires: ["credentials", "agentRoster"],
  writes: ["credentials.add", "credentials.revoke"],
  load: () => import("./module"),
});
