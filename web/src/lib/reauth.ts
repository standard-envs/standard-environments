import { reauthHref } from "@/lib/auth-config";

/** Whether an API refusal requires fresh sign-in before retrying an admin action. */
export function isReauthenticationRequired(status: number, payload: unknown): boolean {
  if (status !== 403 || !payload || typeof payload !== "object" || !("detail" in payload)) {
    return false;
  }
  const { detail } = payload as { detail?: unknown };
  return (
    Boolean(detail) &&
    typeof detail === "object" &&
    (detail as { code?: unknown }).code === "reauthentication_required"
  );
}

let navigate: (href: string) => void = (href) => {
  window.location.assign(href);
};

/** Replace the navigation sink in tests; call with no argument to restore default. */
export function setReauthNavigator(fn?: (href: string) => void): void {
  navigate = fn ?? ((href) => window.location.assign(href));
}

/** Send the browser back through WorkOS sign-in (`max_age=0`) when *payload* asks for it. */
export function redirectOnReauthRequired(status: number, payload: unknown): boolean {
  if (!isReauthenticationRequired(status, payload)) return false;
  if (typeof window !== "undefined") {
    navigate(reauthHref(`${window.location.pathname}${window.location.search}`));
  }
  return true;
}
