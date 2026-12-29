/** Google Tag Manager on the public guides, only after Allow (ADR-0112). */

import { rememberSource } from "./analytics-consent.ts";

const SCRIPT_ID = "google-tag-manager";

/** Google's own field for each ad tag in an address, sent apart because the address goes out clean. */
const CAMPAIGN_FIELDS = {
  utm_source: "campaign_source",
  utm_medium: "campaign_medium",
  utm_campaign: "campaign_name",
  utm_term: "campaign_term",
  utm_content: "campaign_content",
} as const;

/** What a public guide's page puts on its outer element; no page has it until STA-1805 serves them. */
export const PUBLIC_GUIDE = "[data-public-guide]";

/** Whether a path is a public guide's address; a guide's `/edit` page is signed in. */
export function isPublicGuide(path: string): boolean {
  return /^\/docs(?:\/[^/]*)?$/.test(path);
}

/** The site a visitor came from and nothing more: a page of ours can name a private benchmark in its path. */
export function cleanReferrer(referrer: string): string {
  return URL.canParse(referrer) ? `${new URL(referrer).origin}/` : "";
}

/** Whether this document already loaded the container. */
export function tagManagerLoaded(): boolean {
  return document.getElementById(SCRIPT_ID) !== null;
}

/** Load container `id` once, remember the visitor's source and send this document's one page view, with no query string. */
export function loadTagManager(id: string): void {
  if (tagManagerLoaded()) return;
  // Here as well as in the app's provider, for the public site, which has no provider.
  rememberSource();
  const { origin, pathname, search } = window.location;
  const layer: object[] = ((window as unknown as { dataLayer?: object[] }).dataLayer ??= []);
  /** Queue one Google command; Google reads commands only from an `arguments` object. */
  function gtag(...command: unknown[]): void;
  function gtag() {
    // eslint-disable-next-line prefer-rest-params
    layer.push(arguments);
  }
  const query = new URLSearchParams(search);
  const campaign = Object.entries(CAMPAIGN_FIELDS).flatMap(/** Keep only the tags this address has. */ ([tag, field]) => query.get(tag) ? [[field, query.get(tag)]] : []);
  // Set before the container starts, so its own Google tag sends nothing with the raw address.
  gtag("set", {
    send_page_view: false,
    page_location: `${origin}${pathname}`,
    page_referrer: cleanReferrer(document.referrer),
    page_title: document.title,
    ...Object.fromEntries(campaign),
  });
  layer.push({ "gtm.start": Date.now(), event: "gtm.js" });
  gtag("event", "page_view", {});
  // Review note (rejected): a separate origin for the container. STA-1749 puts Tag Manager on the guides at
  // this origin, after Allow only; TM-34 records what its publishers could do, and STA-1816 limits who they are.
  const script = document.createElement("script");
  script.id = SCRIPT_ID;
  script.async = true;
  script.src = `https://www.googletagmanager.com/gtm.js?id=${encodeURIComponent(id)}`;
  document.head.append(script);
}

/**
 * Set Google's own off switch for each Analytics property running here. Its cookie, `_ga_<id>`, names it;
 * the container's own list does when another tab already removed that cookie.
 */
export function stopTagManager(): void {
  const fromCookies = [...document.cookie.matchAll(/(?:^|; )_ga_([^=]+)=/g)].map(/** Restore the property's prefix. */ ([, id]) => `G-${id}`);
  const started = (window as unknown as { google_tag_data?: { tidr?: { container?: object } } }).google_tag_data?.tidr?.container ?? {};
  for (const id of [...fromCookies, ...Object.keys(started)]) {
    if (id.startsWith("G-")) Object.assign(window, { [`ga-disable-${id}`]: true });
  }
}

/** Where a plain click on a same-site link goes, or null for a click the browser should handle itself. */
export function fullLoadHref(event: MouseEvent): string | null {
  if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return null;
  const link = event.target instanceof Element ? event.target.closest<HTMLAnchorElement>("a[href]") : null;
  if (!link || link.target === "_blank" || link.hasAttribute("download") || link.origin !== window.location.origin) return null;
  const samePage = link.pathname === window.location.pathname && link.search === window.location.search;
  return samePage && link.hash ? null : link.href;
}
