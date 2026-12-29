import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { consentCookie } from "../../web/src/lib/analytics-consent.ts";

const privacyPath = new URL("../src/pages/privacy.astro", import.meta.url);
const privacy = readFileSync(privacyPath, "utf8");
const terms = readFileSync(new URL("../src/pages/terms.astro", import.meta.url), "utf8");
const siteFooter = readFileSync(new URL("../src/components/SiteFooter.astro", import.meta.url), "utf8");
const brand = readFileSync(new URL("../src/lib/brand.ts", import.meta.url), "utf8");

// Review note (PR 3170, finding shown invalid): these assertions pin the approved policy wording
// on purpose, so a copy change has to change them too; the last test ties its numbers to code.
test("privacy policy states how the service handles information", /** Checks the agreed privacy disclosures and public navigation. */ () => {
  assert.match(privacy, /<h1>Privacy policy<\/h1>/);
  assert.match(privacy, /The service records evaluation runs and their outputs/);
  assert.match(privacy, /when account recording is enabled we also record requests and prompts sent through the gateway and the model responses it returns; when disabled, we write no new gateway call records from the first call after the gateway has the change/);
  assert.match(privacy, /the service receives an account identifier from your identity provider and stores it to recognize your account/);
  assert.match(privacy, /It also stores your email address when provided for account display/);
  assert.match(privacy, /Your profile can store your name, GitHub username, LinkedIn URL and website address when you provide them/);
  assert.match(privacy, /By using Standard Environments, you agree to this data handling/);
  assert.match(privacy, /If you are not comfortable with this data handling, please do not use the service/);
  assert.match(privacy, /Standard Environments LLC is a Florida limited liability company/);
  assert.match(privacy, /your name, email address, request type and message/);
  assert.match(privacy, /Organization is optional/);
  assert.match(privacy, /Cloudflare Turnstile/);
  assert.match(privacy, /Google Workspace/);
  assert.match(brand, /407 Lincoln Rd\., Suite 6H PMB 1161, Miami Beach, FL 33139/);
  assert.match(privacy, /We do not choose a model provider for you or send information to one on our own/);
  assert.match(privacy, /bring your own key/);
  assert.match(privacy, /When you save a provider key, the service receives it and keeps it in its secret store, with only a reference to it in the database, and uses it to call that provider for your runs and gateway requests/);
  assert.match(privacy, /A provider receives only information you route to it/);
  assert.match(privacy, /evaluation files/);
  assert.match(privacy, /you specify the folder/);
  assert.match(privacy, /we keep no other contents from your repository/i);
  assert.match(privacy, /We have not set a retention period for other information the service records/);
  assert.doesNotMatch(privacy, /\b(?:Harbor|vendor)\b/i);
  assert.doesNotMatch(terms, /\b(?:Harbor|vendor)\b/i);
  assert.doesNotMatch(privacy, /redact|bucket|turning recording off|turn off recording|self-service/i);
  assert.doesNotMatch(privacy, /<a\b(?=[^>]*\bclass="button")[^>]*>/s);
  assert.match(terms, /<a href="\/privacy\/">Privacy Policy<\/a>/);
  assert.doesNotMatch(terms, /<a\b(?=[^>]*\bclass="button")[^>]*>/s);
  assert.match(siteFooter, /\{ label: "Privacy", href: "\/privacy\/" \}/);
  assert.doesNotMatch(siteFooter, /class="button"/);
});

test("privacy policy names what gateway records, usage logs and blog comments keep", /** Checks each disclosure against the sentence the recorder, logs or comment service make true. */ () => {
  for (const heading of ["Gateway call records", "Usage logs", "Blog comments"]) {
    assert.match(privacy, new RegExp(`<h2>${heading}</h2>`));
  }
  for (const sentence of [
    /Account recording is on by default/,
    /your account identifier, the key, job or trial the call belongs to, and the model and provider/,
    /for a failed call, its error code, class and message, plus when it started and ended, its token counts and its cost/,
    /session, agent, thread and trace identifiers and a short list of its request headers, including the user agent/,
    /Gateway call records are kept for 30 days/,
    /deleting your account also requests their removal/,
    /Records deleted after 30 days or on request stay restorable for seven days, then are permanently removed/,
    /The service logs each API request's route, status and timings, with your account identifier when the request is authenticated/,
    /When you are signed in, it also logs each page you open \(its path, without any query string\) and how long the page takes to load/,
    /Gateway call records and usage logs are kept for 30 days, and comment-limit entries are removed as described under Blog comments/,
    /Anyone can post a comment on a published blog post without signing in/,
    /a keyed hash of your IP address, not the address itself, with a count\. The count covers ten minutes\. Expired entries are removed in batches as later comments are posted, so an entry can stay stored for longer than ten minutes/,
    /so an entry can stay stored for longer than ten minutes, and a later comment from the same visitor renews the entry instead of removing it/,
    /under its own terms, except that an administrator can analyze any run they can read, including another member's, with their own provider key/,
    /We keep only the evaluation files from that folder and the settings your manifest gives the import, with the repository's name and commit; we keep no other contents from your repository/,
  ]) {
    assert.match(privacy, sentence);
  }
});

/** Checks the privacy anchor and the distinction between optional analytics and operational counts. */
test("the privacy policy explains the choice and what it controls", () => {
  const analytics = privacy.match(/<h2 id="site-analytics">Site analytics<\/h2>([\s\S]*?)<h2>/)?.[1];
  assert.ok(analytics, "the consent card needs a Site analytics section");
  assert.match(analytics, /only after you choose Allow analytics/);
  assert.match(analytics, /Google Analytics.*public pages/);
  assert.match(analytics, /PostHog.*signed-in app/);
  assert.match(analytics, /hide what you type.*API keys, billing, traces, private benchmarks or account pages/);
  assert.match(analytics, /Cloudflare Web Analytics counts visits on all pages without cookies/);
  assert.match(analytics, /Server logs still record which pages you open when you are signed in/);
  assert.match(analytics, /Analytics choices.*footer/);
  const cookie = consentCookie("allow", { hostname: "standardenvs.com", protocol: "https:" });
  const maxAge = cookie.match(/\bMax-Age=(\d+)\b/);
  const duration = analytics.match(/we keep it in a cookie for (\d+) days/i);
  assert.ok(maxAge && duration, "the cookie and policy must state a retention period");
  assert.equal(Number(duration[1]) * 86400, Number(maxAge[1]), "policy days must match cookie Max-Age");
});

/** Check the version dates for the benchmark disclaimer update. */
test("the Terms display the effective and updated dates of the revised text", () => {
  assert.match(terms, /Effective Date: December 29, 2026<br \/>Last Updated: December 29, 2026/);
});

/** Checks that the warranty section explains the limits of benchmark results. */
test("the terms explain what benchmark scores can tell you", () => {
  const disclaimers = terms.match(/<h2 id="disclaimers">Disclaimers<\/h2>([\s\S]*?)<h2/)?.[1];
  assert.match(disclaimers, /Benchmark results describe the tasks and conditions tested/);
  assert.match(disclaimers, /do not guarantee how a model, harness or workflow will perform/);
});

test("privacy policy numbers and defaults match the code that makes them true", /** Fails when a window, retention period or default the page states stops matching its source. */ () => {
  const read = /** Reads one repository file from the landing tests folder. */ (path) => readFileSync(new URL(`../../${path}`, import.meta.url), "utf8");
  assert.match(read("services/api/src/ge_api/services/blog_comments.py"), /^CLIENT_WINDOW_SECONDS, CLIENT_WINDOW_LIMIT = 600, \d+$/m, "the ten-minute comment limit");
  assert.match(read("infra/control-plane/dev/dashboard.tf"), /retention_days\s*=\s*30\b/, "the 30-day usage log retention");
  assert.match(read("services/api/migrations/versions/20261110_gateway_call_records.py"), /"record_gateway_calls",[\s\S]*?server_default=sa\.true\(\)/, "recording on by default");
  assert.match(read("infra/litellm/callbacks/ge_call_records.py"), /KEPT_HEADERS = \(\s*"user-agent",/, "the user agent among the kept headers");
  assert.match(read("services/api/src/ge_api/performance.py"), /finally:[\s\S]*?"user": timings\.user_id,[\s\S]*?logger\.info\("api_request %s"/, "every API request logged, with the caller's id when known");
  assert.match(read("services/api/src/ge_api/services/blog_comments.py"), /elif bucket\.expires_at <= now:\s*bucket\.accepted = 1\s*bucket\.expires_at = now \+ timedelta\(seconds=seconds\)/, "a returning visitor's expired entry is renewed in place");
  assert.match(read("services/api/src/ge_api/plugin_inputs.py"), /async def public_inputs[\s\S]*?JobSubmission\.submitted_by\.is_distinct_from\(launcher\)/, "an analysis can read another member's run");
  assert.match(read("services/api/src/ge_api/services/repo_imports.py"), /imported = RepoImport\([\s\S]*?gate_evidence=evidence,[\s\S]*?allow_globs=allow,/, "an import keeps its manifest's settings");
  assert.match(read("services/api/src/ge_api/services/repo_imports.py"), /tree = await github\.tree\(token, source\.full_name, tree_sha\)\s+listing = folder_files\(\s*tree, source\.gate_evidence, package=await _package\(session, import_id, tree\)/, "a folder read lists only that folder's tree");
});
