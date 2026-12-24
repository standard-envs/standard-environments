import { DEFAULT_APP_PATH } from "./app-path";
import { SITE_SHORT_NAME } from "./site";

/** What this build answers when OIDC is configured: it has no sign-in, and never falls back to a development user. */
export const SIGN_IN_UNAVAILABLE = `This build of ${SITE_SHORT_NAME} has no sign-in. To run it locally, set GE_IDENTITY__BACKEND=dev_header.`;

export function workosEnabled(): boolean {
  const backend = process.env.GE_IDENTITY__BACKEND ?? "dev_header";
  if (backend !== "dev_header" && backend !== "oidc") {
    throw new Error(`Unsupported ${SITE_SHORT_NAME} identity backend`);
  }
  if (backend === "dev_header" && (process.env.GE_ENVIRONMENT_NAME ?? "local") !== "local") {
    throw new Error("Development identity is local-only");
  }
  return backend === "oidc";
}

export function authConfiguration() {
  if ((process.env.GE_ENVIRONMENT_NAME ?? "local") !== "local") {
    for (const name of ["GE_WEB_ORIGIN", "GE_API_INTERNAL_URL"] as const) {
      if (!process.env[name]?.trim()) {
        throw new Error(`${name} is required outside the local environment`);
      }
    }
  }
  const origin = new URL(process.env.GE_WEB_ORIGIN ?? "http://localhost:3000");
  const upstream = new URL(process.env.GE_API_INTERNAL_URL ?? "http://localhost:8001");
  for (const url of [origin, upstream]) {
    if (url.username || url.password || url.search || url.hash || url.pathname !== "/") {
      throw new Error("Authentication URLs must be origins without credentials");
    }
    if (url.protocol !== "https:" && !(url.protocol === "http:" && ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname))) {
      throw new Error("Authentication URLs require HTTPS outside loopback");
    }
  }
  return { origin: origin.origin, upstream: upstream.origin };
}

/** Whether this deployment's WorkOS environment allows open self sign-up. */
export function openSignUpEnabled(): boolean {
  return process.env.GE_WEB_OPEN_SIGN_UP?.trim().toLowerCase() === "true";
}

export function safeReturnPath(value: string | null): string {
  if (!value || !value.startsWith("/") || value.startsWith("//") || /[\\\r\n]/.test(value)) return DEFAULT_APP_PATH;
  const parsed = new URL(value, "https://ge.invalid");
  return parsed.origin === "https://ge.invalid" && !parsed.pathname.startsWith("/auth/")
    ? `${parsed.pathname}${parsed.search}` : DEFAULT_APP_PATH;
}

// These links open pages only a build that signs people in has. It imports them from here, as does
// `reauth.ts`, whose redirect the local development identity never triggers.
export function signInHref(returnTo: string): string {
  return `/auth/sign-in?returnTo=${encodeURIComponent(returnTo)}`;
}

/** Start sign-up and return to a safe local path after authentication. */
export function signUpHref(returnTo: string): string {
  return `/auth/start?screen=sign-up&returnTo=${encodeURIComponent(safeReturnPath(returnTo))}`;
}

/** Sign-in path that forces WorkOS reauthentication (`max_age=0`) and returns safely. */
export function reauthHref(returnTo: string): string {
  return `/auth/sign-in?returnTo=${encodeURIComponent(safeReturnPath(returnTo))}&reauth=1`;
}
