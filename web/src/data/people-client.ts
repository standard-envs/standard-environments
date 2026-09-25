import { z } from "zod";

import { ROLES, type Role } from "@/contracts";
import { API_BASE_URL } from "@/lib/api-base";

/** `PeopleRead` as `routers/people.py` returns it. */
const personWireSchema = z.object({
  user_id: z.string(),
  display_name: z.string().nullable(),
  email: z.string().nullable(),
  role: z.enum(ROLES),
  is_active: z.boolean(),
  created_at: z.string(),
});

const peopleWireSchema = z.object({
  people: z.array(personWireSchema),
  deletion_sync: z
    .object({
      checked_at: z.string().nullable(),
      interval_seconds: z.number().int().positive(),
      stale: z.boolean(),
    })
    .nullable(),
});

export interface Person {
  readonly userId: string;
  readonly displayName: string | null;
  readonly email: string | null;
  readonly role: Role;
  readonly isActive: boolean;
  readonly createdAt: string;
}

export interface DeletionSync {
  readonly checkedAt: string | null;
  readonly intervalSeconds: number;
  readonly stale: boolean;
}

export interface People {
  readonly people: readonly Person[];
  /** Null when no WorkOS application is configured. */
  readonly deletionSync: DeletionSync | null;
}

const errorWireSchema = z.object({ detail: z.unknown() });

export class PeopleRequestError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "PeopleRequestError";
  }
}

async function peopleJson(path: string, init?: RequestInit): Promise<unknown> {
  const result = await fetch(`${API_BASE_URL}/admin/people${path}`, init);
  const payload: unknown = await result.json().catch(() => null);
  if (!result.ok) {
    const parsed = errorWireSchema.safeParse(payload);
    const detail = parsed.success ? parsed.data.detail : null;
    throw new PeopleRequestError(
      typeof detail === "string" ? detail : `People request failed with HTTP ${result.status}`,
      result.status,
    );
  }
  return payload;
}

function person(wire: z.infer<typeof personWireSchema>): Person {
  return {
    userId: wire.user_id,
    displayName: wire.display_name,
    email: wire.email,
    role: wire.role,
    isActive: wire.is_active,
    createdAt: wire.created_at,
  };
}

export async function fetchPeople(signal?: AbortSignal): Promise<People> {
  const wire = peopleWireSchema.parse(await peopleJson("", { signal }));
  const sync = wire.deletion_sync;
  return {
    people: wire.people.map(person),
    deletionSync: sync && {
      checkedAt: sync.checked_at,
      intervalSeconds: sync.interval_seconds,
      stale: sync.stale,
    },
  };
}

export async function setPersonRole(userId: string, role: "contributor" | "dev"): Promise<Person> {
  const payload = await peopleJson(`/${encodeURIComponent(userId)}/role`, {
    method: "PUT",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ role }),
  });
  return person(personWireSchema.parse(payload));
}
