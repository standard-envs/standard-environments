import { z } from "zod";

import { ROLES, type Role } from "@/contracts";
import { API_BASE_URL } from "@/lib/api-base";

import { ApiRequestError } from "./client";

/** `PersonNameRead` as `routers/identity.py` returns it. */
const personNamesWireSchema = z.array(
  z.object({ user_id: z.string(), name: z.string().nullable(), role: z.enum(ROLES) }),
);

export interface PersonName {
  /** Null until the account's user saves a name. */
  readonly name: string | null;
  readonly role: Role;
}

/** The API refuses more ids than this in one request. */
export const PERSON_NAMES_LIMIT = 100;

/** Name and role for each id that is an account; other ids are absent from the map. */
export async function fetchPersonNames(
  userIds: readonly string[],
  signal?: AbortSignal,
): Promise<ReadonlyMap<string, PersonName>> {
  const names = new Map<string, PersonName>();
  for (let start = 0; start < userIds.length; start += PERSON_NAMES_LIMIT) {
    const query = new URLSearchParams();
    for (const userId of userIds.slice(start, start + PERSON_NAMES_LIMIT)) {
      query.append("user_id", userId);
    }
    const result = await fetch(`${API_BASE_URL}/identity/names?${query}`, { signal });
    if (!result.ok) throw new ApiRequestError(`Names request failed with HTTP ${result.status}`, result.status);
    for (const row of personNamesWireSchema.parse(await result.json())) {
      names.set(row.user_id, { name: row.name, role: row.role });
    }
  }
  return names;
}
