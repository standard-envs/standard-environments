// The site's name and origins, read from the Worker vars in wrangler.jsonc so pages and the Worker agree.
import { workerVars } from "./site-config";

const vars = workerVars();

/** The company name every title, header and footer shows. */
export const SITE_NAME = vars.SITE_NAME;

/** The public origin canonical links, the feed and link previews use. */
export const SITE_ORIGIN = vars.SITE_ORIGIN;

/** The developer app's origin, where sign-in lives. */
export const APP_ORIGIN = vars.APP_ORIGIN;

/** The app's sign-in screen, which the header, the hero and each post's end block link to. */
export const SIGN_IN_URL = `${APP_ORIGIN}/auth/sign-in`;

/** The app's sign-up screen, which asks WorkOS for its Create account screen when open sign-up is on. */
export const SIGN_UP_URL = `${APP_ORIGIN}/auth/start?screen=sign-up`;

/** The Zero origin the public Benchmarks page opens its socket to. */
export const ZERO_ORIGIN = vars.ZERO_ORIGIN;

/** The address the contact form mails and the terms page names, the Worker's CONTACT_TO. */
export const CONTACT_EMAIL = vars.CONTACT_TO;

// Kept in source, not wrangler.jsonc: the Worker reads CONTACT_TO to mail the form,
// but nothing in the Worker reads a postal address, so only the pages use it.
/** The postal address the terms page names for notices, contact and copyright complaints. */
export const MAILING_ADDRESS = "407 Lincoln Rd., Suite 6H PMB 1161, Miami Beach, FL 33139";
