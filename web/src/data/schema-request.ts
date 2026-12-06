import { z } from "zod";

import { ApiRequestError } from "./client";

/** Extract a string detail message from a failed FastAPI HTTP response. */
async function readHttpError(response: Response): Promise<ApiRequestError> {
  const body = await response.json().catch(/** Treat an unreadable error body as missing details. */ () => null);
  return new ApiRequestError(
    typeof body?.detail === "string" ? body.detail : `Request failed (${response.status})`,
    response.status,
  );
}

/** Fetch JSON from a REST endpoint and validate the payload against a Zod schema. */
export async function fetchSchemaJson<T>(
  url: string,
  schema: z.ZodType<T>,
  invalidMessage: string,
  init?: RequestInit,
): Promise<T> {
  const response = await fetch(url, init);
  if (!response.ok) {
    throw await readHttpError(response);
  }
  const payload: unknown = await response.json().catch(/** Let schema validation report malformed JSON. */ () => null);
  const parsed = schema.safeParse(payload);
  if (!parsed.success) {
    throw new Error(invalidMessage);
  }
  return parsed.data;
}

/** Fetch UTF-8 text from a REST endpoint and surface actionable HTTP errors. */
export async function fetchCheckedText(url: string, signal?: AbortSignal): Promise<string> {
  const response = await fetch(url, { signal });
  if (!response.ok) {
    throw await readHttpError(response);
  }
  return response.text();
}
