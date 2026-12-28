/**
 * The visitor's one analytics choice (ADR-0112). This file imports nothing, so the public
 * site can use it as it is, and any tracker asks `trackingAllowed()` before it loads.
 */
export type ConsentChoice = "allow" | "deny";

export const CONSENT_COOKIE = "se_consent";

/** The leading version lets a later change to what the bar asks for ask everyone again. */
const VERSION = "1";
const SHARED_DOMAIN = "standardenvs.com";
const MAX_AGE_SECONDS = 180 * 24 * 60 * 60;
/** Names Google Analytics, Google Ads and PostHog give the cookies they set. */
const TRACKER_COOKIE = /^(?:_ga|_ga_.+|_gid|_gat.*|_gcl_.+|ph_.+)$/;

const listeners = new Set<() => void>();

/** The stored choice, or null before one is made or when its version is not this one. */
export function readConsent(cookies: string = document.cookie): ConsentChoice | null {
  const stored = cookies.split("; ").find(/** Match the whole cookie name. */ (pair) => pair.startsWith(`${CONSENT_COOKIE}=`));
  const value = stored?.slice(CONSENT_COOKIE.length + 1);
  if (value === `${VERSION}.allow`) return "allow";
  return value === `${VERSION}.deny` ? "deny" : null;
}

/** The cookie text for a choice: shared by both sites on our domain, this host's own anywhere else. */
export function consentCookie(choice: ConsentChoice, { hostname, protocol }: { hostname: string; protocol: string }): string {
  const shared = hostname === SHARED_DOMAIN || hostname.endsWith(`.${SHARED_DOMAIN}`);
  return [
    `${CONSENT_COOKIE}=${VERSION}.${choice}`, "Path=/", `Max-Age=${MAX_AGE_SECONDS}`, "SameSite=Lax",
    ...(shared ? [`Domain=.${SHARED_DOMAIN}`] : []),
    ...(protocol === "https:" ? ["Secure"] : []),
  ].join("; ");
}

/** Save the choice, remove tracker cookies unless it is Allow, and tell this page's subscribers. */
export function writeConsent(choice: ConsentChoice): void {
  document.cookie = consentCookie(choice, window.location);
  if (choice !== "allow") clearTrackerCookies();
  for (const listener of listeners) listener();
}

/** Expire Google's and PostHog's cookies on this host and on each parent domain they may be set on. */
export function clearTrackerCookies(hostname: string = window.location.hostname): void {
  const labels = hostname.split(".");
  const domains = labels.slice(0, -1).map(/** Name the domain that starts at this label. */ (_, index) => `; Domain=${labels.slice(index).join(".")}`);
  for (const pair of document.cookie.split("; ")) {
    const name = pair.split("=")[0]!;
    if (!TRACKER_COOKIE.test(name)) continue;
    for (const domain of ["", ...domains]) document.cookie = `${name}=; Path=/; Max-Age=0${domain}`;
  }
}

/** Whether this browser is driven by a program, such as our own agents' headless Chrome. */
export function automatedBrowser(): boolean {
  return navigator.webdriver === true || navigator.userAgent.includes("HeadlessChrome");
}

/** Whether a tracker may load now: the visitor chose Allow and is not one of our agents. */
export function trackingAllowed(): boolean {
  return readConsent() === "allow" && !automatedBrowser();
}

/** Run `listener` after a choice here, and on focus, when another tab or site may have changed it. */
export function onConsentChange(listener: () => void): () => void {
  listeners.add(listener);
  window.addEventListener("focus", listener);
  return /** Stop notifying this listener. */ () => {
    listeners.delete(listener);
    window.removeEventListener("focus", listener);
  };
}
