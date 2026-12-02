import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { test } from "node:test";

const privacyPath = new URL("../src/pages/privacy.astro", import.meta.url);
const terms = readFileSync(new URL("../src/pages/terms.astro", import.meta.url), "utf8");
const siteFooter = readFileSync(new URL("../src/components/SiteFooter.astro", import.meta.url), "utf8");
const css = readFileSync(new URL("../src/styles/landing.css", import.meta.url), "utf8");
const gatewayRoutes = readFileSync(new URL("../../services/api/src/ge_api/db/tables/gateway_routes.py", import.meta.url), "utf8");
const gatewayIndexer = readFileSync(new URL("../../services/worker/src/ge_worker/batch_events.py", import.meta.url), "utf8");
const gatewayCallback = readFileSync(new URL("../../infra/litellm/callbacks/ge_call_records.py", import.meta.url), "utf8");
const apiKeysGuide = readFileSync(new URL("../../services/api/src/ge_api/docs_seed/settings-api-keys.json", import.meta.url), "utf8");
const mainVmRunbook = readFileSync(new URL("../../okf/runbooks/main-vm.md", import.meta.url), "utf8");

test("privacy policy route, contact facts, and navigation are documented", /** Checks the policy route, verified form handling, and button-styled links. */ () => {
  assert.ok(existsSync(privacyPath), "privacy page route is missing");
  const privacy = readFileSync(privacyPath, "utf8");
  assert.match(privacy, /<h1>Privacy policy<\/h1>/);
  assert.match(privacy, /Standard Environments LLC/);
  assert.match(privacy, /Florida limited liability company/);
  assert.match(privacy, /name and email address/);
  assert.match(privacy, /organization/);
  assert.match(privacy, /request type/);
  assert.match(privacy, /message/);
  assert.match(privacy, /Cloudflare Turnstile/);
  assert.match(privacy, /request IP address/);
  assert.match(privacy, /Google Workspace/);
  assert.match(privacy, /CONTACT_EMAIL/);
  assert.match(privacy, /MAILING_ADDRESS/);
  assert.match(privacy, /does not store a copy/);
  assert.match(privacy, /Model calls on the hosted platform/);
  assert.match(privacy, /request as your client sent it, including system prompts and tool definitions/);
  assert.match(privacy, /response, status and user ID/);
  assert.match(privacy, /Token counts, cost and timing values are recorded when present/);
  assert.match(privacy, /records already stored remain until deleted/);
  assert.match(privacy, /Turning recording off stops new call records after the gateway applies the change/);
  assert.doesNotMatch(mainVmRunbook, /The header shows the brand mark on its dark tile in both themes; the blog/);
  assert.match(mainVmRunbook, /The shared `landing\/src\/components\/Header\.astro` header gives each main-navigation link button styling/);
  assert.match(terms, /<a\b(?=[^>]*href="\/privacy\/")(?=[^>]*class="button")[^>]*>privacy policy<\/a>/);
  assert.match(siteFooter, /\{ label: "Privacy", href: "\/privacy\/" \}/);
  assert.match(siteFooter, /<a class="button" href=\{href\}>/);
  assert.match(css, /\.button,\s*\.footer a\s*\{[^}]*padding:\s*8px 14px[^}]*background:\s*var\(--button\)/s);
});

test("the privacy policy describes metadata stored with gateway call records", /** Checks policy and guide copy against gateway call-record fields. */ () => {
  const privacy = readFileSync(privacyPath, "utf8");
  assert.match(privacy, /The callback JSON-serializes each record, then replaces literal occurrences of the active provider API-key value with <code>&lt;redacted&gt;<\/code> only if that value is a string of at least eight characters\./);
  assert.match(privacy, /For an SE key, record metadata stores its public prefix, not its full credential\./);
  assert.match(apiKeysGuide, /The callback JSON-serializes each record, then replaces literal occurrences of the active provider API-key value with the redaction value <redacted> only if that value is a string of at least eight characters\./);
  assert.match(apiKeysGuide, /For an SE key, record metadata stores its public prefix, not its full credential\./);
  assert.match(privacy, /A value that JSON serialization escapes may not be replaced\./);
  assert.match(apiKeysGuide, /A value that JSON serialization escapes may not be replaced\./);
  assert.match(privacy, /The callback does not search request or response content for other credentials, so those may remain in the record\./);
  assert.match(apiKeysGuide, /The callback does not search request or response content for other credentials, so those may remain in the record\./);
  assert.match(privacy, /The call-record bucket has no configured retention period/);
  assert.match(apiKeysGuide, /The call-record bucket has no configured retention period/);
  assert.match(privacy, /the app has no self-service way to view or delete these records/);
  assert.match(apiKeysGuide, /the app has no self-service way to view or delete these records/);
  assert.match(privacy, /status and user ID/);
  assert.match(privacy, /metadata includes key kind/);
  assert.match(privacy, /Other metadata can include fields such as/);
  assert.match(privacy, /job and trial IDs/);
  assert.match(privacy, /saved-key name/);
  assert.match(privacy, /session, agent and parent-agent identifiers/);
  assert.match(privacy, /trace identifiers/);
  assert.match(privacy, /model and provider/);
  assert.match(privacy, /error code/);
  assert.match(privacy, /A failed call can also include an error class and message/);
  assert.match(apiKeysGuide, /A failed call can also include its error code, class and message/);
  assert.match(
    gatewayCallback,
    /"error": None\s*if status == "success"\s*else \{\s*"code": error\.get\("error_code"\),\s*"class": error\.get\("error_class"\),\s*"message": error\.get\("error_message"\) or slo\.get\("error_str"\),/s,
  );
  assert.match(gatewayCallback, /text = json\.dumps\(record, default=str, separators=\(",", ":"\)\)\s*if isinstance\(provider_key, str\) and len\(provider_key\) >= 8:\s*text = text\.replace\(provider_key, "<redacted>"\)/);
  assert.match(gatewayCallback, /"body": client_body\(body, request\.get\(CLIENT_FIELDS\)\)/);
  assert.match(gatewayCallback, /"response": slo\.get\("response"\)/);
  // Runtime prefix mapping is exercised in packages/ge-core/tests/test_ge_call_records.py:
  // test_object_metadata_emits_se_key_trace_timing_cache_and_error_fields.
  assert.match(gatewayRoutes, /Public prefix of the SE key that made the call/);
  for (const field of [
    "user_id",
    "key_kind",
    "se_key_prefix",
    "job_id",
    "trial_id",
    "saved_key",
    "session",
    "agent",
    "parent_agent",
    "trace_id",
    "traceparent",
    "model",
    "provider",
    "status",
    "error_code",
  ]) {
    assert.match(gatewayRoutes, new RegExp(`\\b${field}: Mapped`), `gateway record schema is missing ${field}`);
    assert.match(gatewayIndexer, new RegExp(`"${field}"`), `worker does not index ${field}`);
  }
});
