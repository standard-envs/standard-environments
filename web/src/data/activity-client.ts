import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";

import { ApiRequestError, requestErrorDetail } from "./client";

/** `ActivityRead` as `routers/activity.py` returns it. */
const activityWireSchema = z.object({
  since: z.string(),
  in_flight: z.array(
    z.object({
      source: z.enum(["jobs", "plugins"]),
      name: z.string(),
      status: z.string(),
      count: z.number().int(),
    }),
  ),
  plugin_use: z.array(z.object({ plugin: z.string(), launches: z.number().int(), users: z.number().int() })),
  plugin_use_by_user: z.array(
    z.object({ plugin: z.string(), user_id: z.string().nullable(), launches: z.number().int() }),
  ),
  oldest_launch_at: z.string().nullable().optional(),
});

export interface InFlight {
  /** `jobs` counts a job kind; `plugins` counts a plugin's runs or chats. */
  readonly source: "jobs" | "plugins";
  readonly name: string;
  readonly status: string;
  readonly count: number;
}

export interface PluginUse {
  readonly plugin: string;
  readonly launches: number;
  readonly users: number;
}

export interface PluginUserUse {
  readonly plugin: string;
  /** Null for an account deleted since its launches. */
  readonly userId: string | null;
  readonly launches: number;
}

export interface Activity {
  readonly since: string;
  readonly inFlight: readonly InFlight[];
  readonly pluginUse: readonly PluginUse[];
  readonly pluginUseByUser: readonly PluginUserUse[];
  /** Earliest launch timestamp inside this snapshot's window, for fallback boundary expiry. */
  readonly oldestLaunchAt?: string | null;
}

/** Work in flight now and plugin launches since `since` (owner only). */
export async function fetchActivity(since: string, signal?: AbortSignal): Promise<Activity> {
  const query = new URLSearchParams({ since });
  const result = await fetch(`${API_BASE_URL}/admin/activity?${query}`, { signal });
  if (!result.ok) {
    const payload: unknown = await result.json().catch(() => null);
    throw new ApiRequestError(requestErrorDetail(payload, result.status, "Activity"), result.status);
  }
  const wire = activityWireSchema.parse(await result.json());
  return {
    since: wire.since,
    inFlight: wire.in_flight,
    pluginUse: wire.plugin_use,
    pluginUseByUser: wire.plugin_use_by_user.map((row) => ({
      plugin: row.plugin,
      userId: row.user_id,
      launches: row.launches,
    })),
    oldestLaunchAt: wire.oldest_launch_at ?? null,
  };
}
