/** A triggered plugin's sources, edited in Settings › Plugins: read, suggested and saved
 * through the plugin's own functions behind `/plugin-events/<plugin>/sources`. */
import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";

import { ApiRequestError } from "./client";

const valuesSchema = z.record(z.string(), z.unknown());

const viewSchema = z.object({
  rows: z.array(
    z.object({
      values: valuesSchema,
      checks: z.array(z.object({ name: z.string(), ok: z.boolean(), detail: z.string() })),
    }),
  ),
  needs_sign_in: z.boolean(),
  sign_in: z.boolean(),
});

const savedSchema = viewSchema.extend({ revision: z.number() });

const suggestionSchema = z.object({ values: valuesSchema, detail: z.string() });

/** The saved sources, each with whether its provider has what it needs. */
export type SourcesView = z.infer<typeof viewSchema>;
/** A committed source observation, used to wait for its replica revision. */
export type SourcesSaved = z.infer<typeof savedSchema>;
/** A source the plugin found and an admin may add. */
export type SourceSuggestion = z.infer<typeof suggestionSchema>;
/** One source as the form holds it, keyed by field name. */
export type SourceValues = Record<string, unknown>;

/** A save the plugin refused: the field at fault and why. */
export class SourceRefusal extends Error {
  /** Keep the refusal's message and the field it names. */
  constructor(
    message: string,
    readonly field: string,
  ) {
    super(message);
  }
}

/** Decode a stored display without trusting JSON from a different deployed version. */
export function decodeSourcesView(value: unknown): SourcesView | null {
  const parsed = viewSchema.safeParse(value);
  return parsed.success ? parsed.data : null;
}

/** The plugin's sources URL, with an optional trailing part. */
function sourcesUrl(plugin: string, rest = ""): string {
  return `${API_BASE_URL}/plugin-events/${encodeURIComponent(plugin)}/sources${rest}`;
}

/** The response's JSON, or the refusal the API sent. */
async function parsed(response: Response): Promise<unknown> {
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = (payload as { detail?: unknown } | null)?.detail;
    if (response.status === 422 && detail && typeof detail === "object" && "message" in detail) {
      const { message, field } = detail as { message: unknown; field?: unknown };
      throw new SourceRefusal(String(message), typeof field === "string" ? field : "");
    }
    throw new ApiRequestError(typeof detail === "string" ? detail : `Sources request failed (${response.status}).`, response.status);
  }
  return payload;
}

/** Read the legacy saved-list endpoint when the replica cannot answer. */
export async function fetchSources(plugin: string, signal?: AbortSignal): Promise<SourcesView> {
  const response = await fetch(sourcesUrl(plugin), { cache: "no-store", signal });
  return viewSchema.parse(await parsed(response));
}

/** Recheck the provider once and publish its current checks. */
export async function recheckSources(plugin: string, signal?: AbortSignal): Promise<SourcesSaved> {
  const response = await fetch(sourcesUrl(plugin, "/recheck"), { method: "POST", signal });
  return savedSchema.parse(await parsed(response));
}

/** Senders the plugin found that are not sources yet; this reads the provider, so it is slow. */
export async function fetchSourceSuggestions(plugin: string, signal?: AbortSignal): Promise<SourceSuggestion[]> {
  const response = await fetch(sourcesUrl(plugin, "/suggestions"), { cache: "no-store", signal });
  return z.array(suggestionSchema).parse(await parsed(response));
}

/** Save the whole list; the plugin makes what each source needs and returns the new view. */
export async function saveSources(plugin: string, rows: readonly SourceValues[], signal?: AbortSignal): Promise<SourcesSaved> {
  const response = await fetch(sourcesUrl(plugin), {
    method: "PUT",
    signal,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ rows }),
  });
  return savedSchema.parse(await parsed(response));
}
