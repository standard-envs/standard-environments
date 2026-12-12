import { z } from "zod";

import { defineModule } from "../types";

export const credentialVaultConfigSchema = z.object({
  /**
   * The funding notice: whose credential pays for the model calls, and what
   * the platform meters. On by default, because "will this cost me twice?" is
   * the first question a contributor has about storing their own key.
   *
   * Note the key name still says "tier" — it predates this copy, when the
   * notice asserted a BYO/platform eligibility tier that the product does not
   * actually have. Kept as-is because renaming it is a layout-config change,
   * not a copy fix.
   */
  showTierNotice: z.boolean().default(true),
  /** Off makes this a read-only inventory, which is what an audit surface
   *  wants. New controls default to the existing behaviour. */
  allowAdd: z.boolean().default(true),
  allowRevoke: z.boolean().default(true),
  /** In-place rename and secret replacement. Off unless a layout asks for it,
   *  like every control added after the panel shipped. */
  allowEdit: z.boolean().default(false),
  /** Off unless a layout asks. The settings page is the one that does. */
  allowUsageCheck: z.boolean().default(false),
  /** Off unless a layout asks. Settings turns this on for each live sign-in. */
  allowModelsRefresh: z.boolean().default(false),
  /** Off unless a layout asks. The settings layout sets this; the module shows it to an admin. */
  allowCatalogRefresh: z.boolean().default(false),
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
    "The per-user credential vault: OAuth tokens and API keys stored once and delivered through the selected provider route. Metadata only — no stored secret is ever readable back.",
  version: "1.0.0",
  configSchema: credentialVaultConfigSchema,
  requires: ["credentials", "credentialOptions", "credentialUsage"],
  writes: [
    "credentials.add",
    "credentials.revoke",
    "credentials.setDefault",
    "credentials.update",
    "credentials.tailnets",
    "credentials.checkUsage",
    "credentials.refreshModels",
    "credentials.refreshCatalog",
    "ui.openGuide",
  ],
  load: () => import("./module"),
});
