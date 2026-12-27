/** The plugin cards and Harbor checks pick the replica holds, joined as the REST routes answer them. */
import { z } from "zod";

import { harborPickFromReplica, pluginsFromWire, pluginServiceCredentialSchema, type HarborChecksPick, type PluginSettings } from "./plugin-settings-client";

/** One pick's columns, the same in the shared, role and own tables. */
export interface ZeroPickColumns {
  readonly agent?: string | null;
  readonly model?: string | null;
  readonly pickedModel?: string | null;
  readonly agentOptions: unknown;
  readonly credentialId?: string | null;
  readonly viaGateway: boolean;
  readonly updatedAt: number;
}

/** One stored card: its switch and what the API wrote from the shipped manifest. */
export type ZeroPluginCard = { readonly plugin: string; readonly launch: string; readonly card: unknown };
export type ZeroSharedPick = ZeroPickColumns & { readonly plugin: string };
export type ZeroRolePick = ZeroSharedPick & { readonly role: string };
export type ZeroOwnPick = ZeroRolePick & { readonly userId: string };
export type ZeroPluginServiceCredential = {
  readonly userId: string;
  readonly plugin: string;
  readonly slot: string;
  readonly credentialId?: string | null;
};

/** Every plugin row one viewer's replica holds. */
export interface PluginRows {
  readonly cards: readonly ZeroPluginCard[];
  readonly picks: readonly ZeroOwnPick[];
  readonly serviceCredentials?: readonly ZeroPluginServiceCredential[];
  readonly settings: readonly ZeroSharedPick[];
  readonly roles: readonly ZeroRolePick[];
}

/** Who reads: an admin is shown the shared picks of cards not open to everyone, unless a card has own picks. */
export interface PluginViewer {
  readonly userId: string;
  readonly admin: boolean;
}

/** `PICK_PLUGIN` in `services/api/src/ge_api/services/harbor_checks.py`: a card row, not a plugin tile. */
const HARBOR_CARD = "harbor-checks";
/** `DEFAULT_ROLE` in `ge_core.run_plugins`: the one pick of a plugin that declares no roles. */
const DEFAULT_ROLE = "default";

const rolesSchema = z.looseObject({
  own_picks: z.boolean().default(false),
  roles: z.array(z.looseObject({ role: z.string(), clis: z.array(z.string()) })),
  service_credentials: z.array(pluginServiceCredentialSchema).default([]),
});
/** A listed card needs its viewer's service choices to complete the join. */
export function hasPluginServiceCredentials(cards: readonly ZeroPluginCard[]): boolean {
  return cards.some((row) => {
    const stored = rolesSchema.safeParse(row.card);
    return stored.success && stored.data.service_credentials.length > 0;
  });
}

const harborSchema = z.object({ clis: z.array(z.string()) });

/** One pick in the REST wire's fields; no row is nothing picked. */
function pickWire(row: ZeroPickColumns | undefined) {
  return {
    agent: row?.agent ?? null,
    model: row?.model ?? null,
    credential_id: row?.credentialId ?? null,
    agent_options: row?.agentOptions ?? {},
    picked_model: row?.pickedModel ?? null,
    gateway: row?.viaGateway ? "litellm" : null,
  };
}

// Review finding (a removed plugin stays listed), shown invalid: a PR that removes a plugin deletes its
// `plugin_cards` row in a migration (okf/architectures/run-analysis-plugin.md, "Removing a plugin");
// a start never deletes one, since a late older pod would delete a newer release's.
/** The cards *viewer* is listed, as `GET /settings/plugins` and `/mine` answer them. */
export function pluginCardsFromRows(rows: PluginRows, viewer: PluginViewer): PluginSettings[] | undefined {
  const listed = rows.cards
    .filter(/** A plugin's own tile, open to this viewer. */ (row) => row.plugin !== HARBOR_CARD && (viewer.admin || row.launch === "everyone"))
    .toSorted(/** The API lists plugins by name. */ (left, right) => (left.plugin < right.plugin ? -1 : 1));
  const wire = [];
  for (const row of listed) {
    const stored = rolesSchema.safeParse(row.card);
    if (!stored.success) return undefined;
    const own = row.launch === "everyone" || stored.data.own_picks;
    const mine = rows.picks.filter(/** The viewer's own picks for this plugin. */ (pick) => pick.userId === viewer.userId && pick.plugin === row.plugin);
    const roles = own ? mine : rows.roles.filter(/** The shared role picks. */ (pick) => pick.plugin === row.plugin);
    const picked = own
      ? mine.find(/** Their one pick. */ (pick) => pick.role === DEFAULT_ROLE)
      : rows.settings.find(/** The shared pick. */ (pick) => pick.plugin === row.plugin);
    wire.push({
      ...stored.data,
      ...pickWire(picked),
      launch: row.launch,
      updated_at: picked ? new Date(picked.updatedAt).toISOString() : null,
      service_credential_picks: Object.fromEntries(
        (rows.serviceCredentials ?? []).filter(/** Only this viewer's current slots on this card. */ (pick) =>
          pick.userId === viewer.userId && pick.plugin === row.plugin &&
          stored.data.service_credentials.some((slot) => slot.name === pick.slot),
        ).map((pick) => [pick.slot, pick.credentialId ?? null]),
      ),
      roles: stored.data.roles.map(/** A declared role with its saved pick, or none. */ (spec) => ({
        ...spec,
        ...pickWire(roles.find(/** This role's row. */ (pick) => pick.role === spec.role)),
      })),
    });
  }
  return pluginsFromWire(wire);
}

/** The pick `GET /settings/harbor-checks` answers: the shared one for an admin while the switch is not Everyone. */
export function harborPickFromRows(rows: PluginRows, viewer: PluginViewer): HarborChecksPick | undefined {
  const card = rows.cards.find(/** Harbor checks' own card row. */ (row) => row.plugin === HARBOR_CARD);
  const stored = harborSchema.safeParse(card?.card);
  if (!card || !stored.success) return undefined;
  const shared = viewer.admin && card.launch !== "everyone";
  const picked = shared
    ? rows.settings.find(/** The shared pick. */ (pick) => pick.plugin === HARBOR_CARD)
    : rows.picks.find(/** The viewer's own pick. */ (pick) => pick.userId === viewer.userId && pick.plugin === HARBOR_CARD);
  return harborPickFromReplica({ ...pickWire(picked), clis: stored.data.clis, launch: card.launch });
}
