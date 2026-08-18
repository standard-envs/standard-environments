/**
 * Credential shapes, in plain JS so both the TypeScript app and the Node
 * extraction script import the SAME list.
 *
 * Single-sourced deliberately. Two copies of a pattern list is the same defect
 * that put `ng.dev-identity` in a test while the store had moved to
 * `ge.dev-identity`, and the same one that had the CLI writing `[ng]` while the
 * server read `[ge]`. A redaction list that drifts leaks the shape it forgot.
 */
export const CREDENTIAL_PATTERNS = [
  { name: "anthropic", pattern: /\bsk-ant-[A-Za-z0-9_-]{16,}/g },
  { name: "openai", pattern: /\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}/g },
  { name: "github", pattern: /\bgh[pousr]_[A-Za-z0-9]{16,}/g },
  { name: "aws-access-key", pattern: /\b(?:AKIA|ASIA)[0-9A-Z]{16}\b/g },
  { name: "google", pattern: /\bAIza[0-9A-Za-z_-]{16,}/g },
  { name: "slack", pattern: /\bxox[abprs]-[0-9A-Za-z-]{16,}/g },
  {
    name: "jwt",
    pattern: /\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}/g,
  },
  // `Authorization: Bearer <opaque>` — the header form, whatever the vendor.
  { name: "bearer", pattern: /\b[Bb]earer\s+[A-Za-z0-9._~+/-]{20,}={0,2}/g },
  {
    name: "private-key",
    pattern:
      /-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----/g,
  },
  // Keyed values: an opaque refresh token has no shape a pattern can catch —
  // `rt_live_…` is one vendor's convention, not a standard — but it arrives
  // under a key that names it. This is the half that matters: an access token
  // expires within the hour, a refresh token mints new ones until revoked.
  // Bound to JSON syntax so prose *discussing* refresh_token survives, and the
  // lookahead keeps this off a value an earlier pattern already masked so a JWT
  // keeps the specific `jwt` label.
  {
    name: "keyed-secret",
    pattern:
      /("(?:refresh_token|access_token|id_token|client_secret)"\s*:\s*")(?!«redacted:)([^"\\]{8,})(")/g,
  },
];

/** Replace anything credential-shaped with a labelled marker. */
export function redactSecrets(text) {
  let out = text;
  for (const { name, pattern } of CREDENTIAL_PATTERNS) {
    // Keyed patterns capture the surrounding `"key": "` and the closing quote,
    // so the replacement puts them back; shape patterns match the bare value.
    out =
      name === "keyed-secret"
        ? out.replace(pattern, `$1\u00ab redacted:${name}\u00bb$3`.replace(" ", ""))
        : out.replace(pattern, `\u00abredacted:${name}\u00bb`);
  }
  return out;
}
