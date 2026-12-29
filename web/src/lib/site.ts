/** The product name a browser tab and a link preview show. */
export const SITE_NAME = "Standard Environments";

/** The short form product labels carry, such as "SE Analyze". */
export const SITE_SHORT_NAME = "SE";

/** The in-app analyst's name on its tab, buttons and reports. */
export const ANALYZE_NAME = `${SITE_SHORT_NAME} Analyze`;

/** The one-line summary under that name in search results and link previews. */
export const SITE_DESCRIPTION = "Task authoring, execution, and grading.";

/**
 * The public landing site; wrangler.jsonc SITE_ORIGIN must name the same origin (site.test.ts).
 * Review note (rejected): the blog route's GE_PUBLIC_SITE_ORIGIN override is a local-landing knob
 * for drafts. It stays there on purpose, so a local landing server does not move this agreement link.
 */
export const LANDING_ORIGIN = "https://standardenvs.com";

/** The landing site's terms of service page. */
export const TERMS_URL = `${LANDING_ORIGIN}/terms/`;

/** The landing site's privacy policy. */
export const PRIVACY_URL = `${LANDING_ORIGIN}/privacy/`;

/**
 * The privacy page's account of what analytics sees, which the consent bar's Details opens.
 * Review note (rejected): the section is missing today. STA-1809 adds it, and no bar shows until
 * GE_WEB_GTM_ID is set, which waits for it (ADR-0112).
 */
export const SITE_ANALYTICS_URL = `${PRIVACY_URL}#site-analytics`;
