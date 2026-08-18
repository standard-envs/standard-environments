/**
 * Credential shapes, in plain JS so both the TypeScript app and the Node
 * extraction script import the SAME list.
 *
 * Single-sourced deliberately. Two copies of a pattern list is the same defect
 * that put `ng.dev-identity` in a test while the store had moved to
 * `ge.dev-identity`, and the same one that had the CLI writing `[ng]` while the
 * server read `[ge]`. A redaction list that drifts leaks the shape it forgot.
 */
import sensitiveKeyPolicy from "../../../packages/ge-core/src/ge_core/sensitive-key-policy.json" with { type: "json" };

const SENSITIVE_KEYS = new Set(sensitiveKeyPolicy.exact);
const SENSITIVE_KEY_SUFFIXES = sensitiveKeyPolicy.suffixes;

function normalizedKey(key) {
  return key.toLocaleLowerCase("en-US").replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
}

function isRedactionMarker(value) {
  return /^(?:«redacted:[^»]+»|\[redacted:[^\]]+\])$/.test(value);
}

export function isSensitiveKey(key) {
  const normalized = normalizedKey(key);
  return (
    SENSITIVE_KEYS.has(normalized) ||
    SENSITIVE_KEY_SUFFIXES.some((suffix) => normalized.endsWith(suffix))
  );
}

function keyRegex(key) {
  return key
    .split("_")
    .map((part) => part.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"))
    .join("[-_\\s]+");
}

const EXACT_KEY_PATTERNS = sensitiveKeyPolicy.exact.map(keyRegex);
const SUFFIX_KEY_PATTERNS = sensitiveKeyPolicy.suffixes.map(
  (suffix) =>
    `[A-Za-z0-9]+(?:[-_\\s]+[A-Za-z0-9]+)*[-_\\s]+${keyRegex(suffix.slice(1))}`,
);
const SENSITIVE_KEY_PATTERN = `(?:${[...EXACT_KEY_PATTERNS, ...SUFFIX_KEY_PATTERNS].join("|")})`;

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
    pattern: new RegExp(
      String.raw`((?:\\*")(${SENSITIVE_KEY_PATTERN})(?:\\*")\s*:\s*(?:\\*"))(?!«redacted:)([^"\\]*)((?:\\*"))`,
      "gi",
    ),
  },
];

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

function exactSecretForms(secret, maxLength) {
  const forms = new Set(secret.length <= maxLength ? [secret] : []);
  let encoded = secret;
  while (true) {
    encoded = JSON.stringify(encoded);
    // Shell escaping commonly carries JSON-string contents without the two
    // outer quote characters.
    const shellEncoded = encoded.slice(1, -1);
    if (shellEncoded.length > maxLength) break;
    forms.add(shellEncoded);
    if (encoded.length <= maxLength) forms.add(encoded);
  }
  return [...forms].sort((a, b) => b.length - a.length);
}

function canonicalJson(value) {
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
  if (value !== null && typeof value === "object") {
    return `{${Object.entries(value)
      .sort(([left], [right]) => left.localeCompare(right))
      .map(([key, child]) => `${JSON.stringify(key)}:${canonicalJson(child)}`)
      .join(",")}}`;
  }
  return JSON.stringify(value);
}

function parsedExactSecret(value, exactSecrets) {
  if (value === null || typeof value !== "object") return false;
  const canonical = canonicalJson(value);
  return exactSecrets.some((secret) => {
    if (!isSafeExactSecret(secret)) {
      throw new TypeError("refusing an exact secret below the scrubber safety floor");
    }
    try {
      const parsed = JSON.parse(secret);
      return parsed !== null && typeof parsed === "object" && canonicalJson(parsed) === canonical;
    } catch {
      return false;
    }
  });
}

/** Replace registered values first, then anything credential-shaped. */
export function redactSecrets(text, exactSecrets = []) {
  let out = text;
  // Exact values have to go first. A composite Codex auth.json stops matching
  // itself as soon as the JWT shape pass changes the document inside it,
  // leaving its opaque refresh token and account id behind.
  const forms = [];
  for (const secret of new Set(exactSecrets)) {
    if (!isSafeExactSecret(secret)) {
      throw new TypeError(
        `refusing an exact secret below the ${MIN_EXACT_SECRET_LENGTH}-character/five-symbol scrubber floor`,
      );
    }
    forms.push(...exactSecretForms(secret, text.length));
  }
  for (const form of [...new Set(forms)].sort((a, b) => b.length - a.length)) {
    out = out.split(form).join("«redacted:exact-secret»");
  }
  for (const { name, pattern } of CREDENTIAL_PATTERNS) {
    // Keyed patterns capture the surrounding `"key": "` and the closing quote,
    // so the replacement puts them back; shape patterns match the bare value.
    if (name === "keyed-secret") {
      out = out.replace(pattern, (match, prefix, key, _value, suffix) =>
        isSensitiveKey(key) ? `${prefix}«redacted:${name}»${suffix}` : match,
      );
    } else {
      out = out.replace(pattern, `\u00abredacted:${name}\u00bb`);
    }
  }
  return out;
}

/** Scrub JSON source without discarding its original non-secret byte layout. */
export function redactJsonText(text, exactSecrets = []) {
  let out = text;
  const forms = [];
  for (const secret of new Set(exactSecrets)) {
    if (!isSafeExactSecret(secret)) {
      throw new TypeError(
        `refusing an exact secret below the ${MIN_EXACT_SECRET_LENGTH}-character/five-symbol scrubber floor`,
      );
    }
    forms.push(...exactSecretForms(secret, text.length));
  }
  for (const form of [...new Set(forms)].sort((a, b) => b.length - a.length)) {
    // When the matched form is itself a JSON string token (including an object
    // key), retain that token's quotes. The generic text scrubber intentionally
    // emits a bare marker, which is safe for logs but would invalidate JSON.
    const marker = form.startsWith('"') && form.endsWith('"')
      ? JSON.stringify("«redacted:exact-secret»")
      : "«redacted:exact-secret»";
    out = out.split(form).join(marker);
  }
  return redactSecrets(out);
}

/**
 * Scrub an artifact as data, before JSON escaping changes what the scrubber
 * can see. Numbers are never rewritten; object keys change only when the key
 * itself contains credential material.
 */
export function redactArtifact(value, exactSecrets = [], key = null) {
  const keyedContext = key !== null && isSensitiveKey(key);
  if (typeof value === "string") {
    // The key is stronger evidence than any substring pattern. Returning a
    // partial shape-redacted string here could retain the opaque renewable
    // portion of the same credential.
    if (keyedContext) {
      return isRedactionMarker(value) ? value : "«redacted:keyed-secret»";
    }
    return redactSecrets(value, exactSecrets);
  }
  if (Array.isArray(value)) {
    if (parsedExactSecret(value, exactSecrets)) return "«redacted:exact-secret»";
    return value.map((item) => redactArtifact(item, exactSecrets, key));
  }
  if (value !== null && typeof value === "object") {
    if (parsedExactSecret(value, exactSecrets)) return "«redacted:exact-secret»";
    const scrubbed = [];
    const safeKeys = new Set();
    let index = 0;
    for (const [childKey, child] of Object.entries(value)) {
      index += 1;
      let safeKey = redactSecrets(childKey, exactSecrets);
      let collision = index;
      while (safeKeys.has(safeKey)) {
        safeKey = `«redacted:credential-key-${collision}»`;
        collision += 1;
      }
      safeKeys.add(safeKey);
      scrubbed.push([
        safeKey,
        redactArtifact(child, exactSecrets, keyedContext ? key : childKey),
      ]);
    }
    return Object.fromEntries(scrubbed);
  }
  return value;
}

/** Exact-match inventory without ever returning or logging the matched value. */
export function containsExactSecret(value, exactSecrets) {
  const safe = exactSecrets.filter(isSafeExactSecret);
  if (typeof value === "string") {
    return safe.some((secret) =>
      exactSecretForms(secret, value.length).some((form) => value.includes(form)),
    );
  }
  if (Array.isArray(value)) {
    return (
      parsedExactSecret(value, safe) || value.some((item) => containsExactSecret(item, safe))
    );
  }
  if (value !== null && typeof value === "object") {
    if (parsedExactSecret(value, safe)) return true;
    return Object.entries(value).some(
      ([key, item]) => containsExactSecret(key, safe) || containsExactSecret(item, safe),
    );
  }
  return false;
}
