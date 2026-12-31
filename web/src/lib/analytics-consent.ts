/**
 * The visitor's one analytics choice (ADR-0112). This file imports nothing, so the public
 * site can use it as it is, and any tracker asks `trackingAllowed()` before it loads.
 */
export type ConsentChoice = "allow" | "deny";

export const CONSENT_HEADING = "Optional analytics";
export const CONSENT_BODY = "With your permission, Google Analytics measures how you find our public pages. PostHog records clicks and sessions on selected app pages. We use this information to fix problems and see which ads work.";

export const CONSENT_COOKIE = "se_consent";
/** Where the visitor came from, kept after Allow until they sign up (ADR-0116). */
const SOURCE_COOKIE = "se_source";
/** What a link says about itself: the five ad tags and Google's ad click ID. */
const LINK_TAGS = ["utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "gclid"];
const REFERRING_SITE = "referring_site";
/** Every field `readSource` can return. */
export const SOURCE_FIELDS: readonly string[] = [...LINK_TAGS, REFERRING_SITE];

/** The leading version lets a later change to what the bar asks for ask everyone again. */
const VERSION = "1";
const SHARED_DOMAIN = "standardenvs.com";
const MAX_AGE_SECONDS = 180 * 24 * 60 * 60;
/** Names Google Analytics, Google Ads and PostHog give the cookies they set, and our own source cookie. */
const TRACKER_COOKIE = /^(?:_ga|_ga_.+|_gid|_gat.*|_gcl_.+|ph_.+|se_source)$/;

const listeners = new Set<() => void>();

/** One cookie's text, or undefined when it is not set. */
export function readCookie(name: string, cookies: string): string | undefined {
  const stored = cookies.split("; ").find(/** Match the whole cookie name. */ (pair) => pair.startsWith(`${name}=`));
  return stored?.slice(name.length + 1);
}

/** The stored choice, or null before one is made or when its version is not this one. */
export function readConsent(cookies: string = document.cookie): ConsentChoice | null {
  const value = readCookie(CONSENT_COOKIE, cookies);
  if (value === `${VERSION}.allow`) return "allow";
  return value === `${VERSION}.deny` ? "deny" : null;
}

/** Whether a host is one of our sites, which share their cookies. */
function ourSite(hostname: string): boolean {
  return hostname === SHARED_DOMAIN || hostname.endsWith(`.${SHARED_DOMAIN}`);
}

/** A cookie's text: shared by both sites on our domain, this host's own anywhere else. */
function siteCookie(name: string, value: string, { hostname, protocol }: { hostname: string; protocol: string }): string {
  return [
    `${name}=${VERSION}.${value}`, "Path=/", `Max-Age=${MAX_AGE_SECONDS}`, "SameSite=Lax",
    ...(ourSite(hostname) ? [`Domain=.${SHARED_DOMAIN}`] : []),
    ...(protocol === "https:" ? ["Secure"] : []),
  ].join("; ");
}

/** The cookie text for a choice. */
export function consentCookie(choice: ConsentChoice, location: { hostname: string; protocol: string }): string {
  return siteCookie(CONSENT_COOKIE, choice, location);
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

/** The stored source, empty for someone who came straight here; null when none was remembered. */
export function readSource(cookies: string = document.cookie): URLSearchParams | null {
  const value = readCookie(SOURCE_COOKIE, cookies);
  return value?.startsWith(`${VERSION}.`) ? new URLSearchParams(value.slice(VERSION.length + 1)) : null;
}

/**
 * Remember where this document's visitor came from, if they may be tracked. An ad or tagged link replaces
 * what was stored; another site only fills an empty source, so a trip through the sign-in page never does.
 */
export function rememberSource(): void {
  if (!trackingAllowed()) return;
  // The address the document opened at: the page may have moved on before the visitor chose.
  const { origin: site, pathname, search } = window.location;
  const opened = new URL(performance.getEntriesByType("navigation")[0]?.name || `${site}${pathname}${search}`);
  // A signed-out visitor to an app page is sent to sign in, with the link they followed in `returnTo`.
  const followed = opened.searchParams.get("returnTo") ?? "";
  const asked = URL.canParse(followed, opened.origin) ? new URL(followed, opened.origin) : opened;
  const source = new URLSearchParams();
  for (const tag of LINK_TAGS) {
    const value = opened.searchParams.get(tag) ?? asked.searchParams.get(tag);
    if (value) source.set(tag, value);
  }
  const tagged = source.size > 0;
  if (URL.canParse(document.referrer)) {
    const { origin, hostname } = new URL(document.referrer);
    if (hostname !== opened.hostname && !ourSite(hostname)) source.set(REFERRING_SITE, origin);
  }
  if (tagged || !readSource()?.size) document.cookie = siteCookie(SOURCE_COOKIE, source.toString(), window.location);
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
