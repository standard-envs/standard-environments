import { afterEach, describe, expect, it, vi } from "vitest";

import { closeUsageMonth, ComputeUsageRequestError } from "@/data/compute-usage-client";
import { PeopleRequestError, setPersonRole } from "@/data/people-client";
import { executeRunPurge, RunPurgeRequestError } from "@/data/run-purge-client";
import { isReauthenticationRequired, redirectOnReauthRequired } from "./reauth";

const REAUTH_BODY = {
  detail: {
    code: "reauthentication_required",
    message: "Sign in again to complete this admin action.",
    max_age_seconds: 900,
  },
};

const originalLocation = window.location;

/** Build a minimal fetch Response stand-in with *payload* JSON and *status*. */
function response(payload: unknown, status: number): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  } as Response;
}

/** Stub `window.location` with a spy on `assign` so production navigation runs. */
function stubLocation(pathname: string, search = "") {
  const assign = vi.fn();
  Object.defineProperty(window, "location", {
    configurable: true,
    value: { ...originalLocation, pathname, search, assign },
  });
  return assign;
}

afterEach(() => {
  Object.defineProperty(window, "location", {
    configurable: true,
    value: originalLocation,
  });
  vi.unstubAllGlobals();
});

describe("reauthentication redirect", () => {
  it("recognizes only 403 reauthentication_required payloads", () => {
    expect(isReauthenticationRequired(403, REAUTH_BODY)).toBe(true);
    expect(isReauthenticationRequired(401, REAUTH_BODY)).toBe(false);
    expect(isReauthenticationRequired(403, { detail: "forbidden" })).toBe(false);
    expect(isReauthenticationRequired(403, { detail: { code: "other" } })).toBe(false);
  });

  it("calls window.location.assign to /auth/sign-in with returnTo and reauth=1", () => {
    const assign = stubLocation("/settings", "?section=failed-runs");

    expect(redirectOnReauthRequired(403, REAUTH_BODY)).toBe(true);
    expect(assign).toHaveBeenCalledWith(
      `/auth/sign-in?returnTo=${encodeURIComponent("/settings?section=failed-runs")}&reauth=1`,
    );
  });

  it("redirects and preserves detail.message on run purge, people role and compute close", async () => {
    const assign = stubLocation("/settings", "?section=people");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(REAUTH_BODY, 403)));

    const purgeErr = await executeRunPurge("token-1").catch((err) => err);
    expect(purgeErr).toBeInstanceOf(RunPurgeRequestError);
    expect(purgeErr).toMatchObject({
      status: 403,
      code: "reauthentication_required",
      message: "Sign in again to complete this admin action.",
    });

    const roleErr = await setPersonRole("user_amy", "dev").catch((err) => err);
    expect(roleErr).toBeInstanceOf(PeopleRequestError);
    expect(roleErr).toMatchObject({
      status: 403,
      message: "Sign in again to complete this admin action.",
    });

    const closeErr = await closeUsageMonth("2026-09").catch((err) => err);
    expect(closeErr).toBeInstanceOf(ComputeUsageRequestError);
    expect(closeErr).toMatchObject({
      status: 403,
      message: "Sign in again to complete this admin action.",
    });

    const expectedHref = `/auth/sign-in?returnTo=${encodeURIComponent("/settings?section=people")}&reauth=1`;
    expect(assign).toHaveBeenCalledTimes(3);
    expect(assign).toHaveBeenNthCalledWith(1, expectedHref);
    expect(assign).toHaveBeenNthCalledWith(2, expectedHref);
    expect(assign).toHaveBeenNthCalledWith(3, expectedHref);
  });
});
