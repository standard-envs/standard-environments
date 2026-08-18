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
      /("(?:refresh_token|access_token|id_token|client_secret|account_id)"\s*:\s*")(?!«redacted:)([^"\\]{8,})(")/g,
  },
];

const SENSITIVE_KEYS = new Set([
  "refresh_token",
  "access_token",
  "id_token",
  "client_secret",
  // A Codex auth.json carries this beside its renewable token. It is not an
  // authentication factor by itself, but it is credential material and must
  // not survive when the rest of that file is scrubbed.
  "account_id",
]);

const MIN_EXACT_SECRET_LENGTH = 8;
const MIN_EXACT_SECRET_VARIETY = 5;

/** Whether global exact-value replacement cannot corrupt ordinary output. */
export function isSafeExactSecret(secret) {
  return (
    typeof secret === "string" &&
    secret.length >= MIN_EXACT_SECRET_LENGTH &&
    new Set(secret).size >= MIN_EXACT_SECRET_VARIETY
  );
}

/** Replace registered values first, then anything credential-shaped. */
export function redactSecrets(text, exactSecrets = []) {
  let out = text;
  // Exact values have to go first. A composite Codex auth.json stops matching
  // itself as soon as the JWT shape pass changes the document inside it,
  // leaving its opaque refresh token and account id behind.
  for (const secret of [...new Set(exactSecrets)].sort((a, b) => b.length - a.length)) {
    if (!isSafeExactSecret(secret)) {
      throw new TypeError(
        `refusing an exact secret below the ${MIN_EXACT_SECRET_LENGTH}-character/five-symbol scrubber floor`,
      );
    }
    out = out.split(secret).join("«redacted:exact-secret»");
  }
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

/**
 * Scrub an artifact as data, before JSON escaping changes what the scrubber
 * can see. Object keys and numbers are deliberately never rewritten.
 */
export function redactArtifact(value, exactSecrets = [], key = null) {
  if (typeof value === "string") {
    const redacted = redactSecrets(value, exactSecrets);
    if (redacted !== value) return redacted;
    return key !== null && SENSITIVE_KEYS.has(key) && value.length >= MIN_EXACT_SECRET_LENGTH
      ? "«redacted:keyed-secret»"
      : value;
  }
  if (Array.isArray(value)) {
    return value.map((item) => redactArtifact(item, exactSecrets));
  }
  if (value !== null && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value).map(([childKey, child]) => [
        childKey,
        redactArtifact(child, exactSecrets, childKey),
      ]),
    );
  }
  return value;
}

/** Exact-match inventory without ever returning or logging the matched value. */
export function containsExactSecret(value, exactSecrets) {
  const safe = exactSecrets.filter(isSafeExactSecret);
  if (typeof value === "string") return safe.some((secret) => value.includes(secret));
  if (Array.isArray(value)) return value.some((item) => containsExactSecret(item, safe));
  if (value !== null && typeof value === "object") {
    const canonical = JSON.stringify(value);
    if (
      safe.some((secret) => {
        try {
          return JSON.stringify(JSON.parse(secret)) === canonical;
        } catch {
          return false;
        }
      })
    ) {
      return true;
    }
    return Object.values(value).some((item) => containsExactSecret(item, safe));
  }
  return false;
}
