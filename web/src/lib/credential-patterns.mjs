/**
 * Credential shapes, in plain JS so both the TypeScript app and the Node
 * extraction script import the SAME list.
 *
 * Single-sourced deliberately. Two copies of a pattern list is the same defect
 * that put `ng.dev-identity` in a test while the store had moved to
 * `ge.dev-identity`, and the same one that had the CLI writing `[ng]` while the
 * server read `[ge]`. A redaction list that drifts leaks the shape it forgot.
 */
import secretFilenamePolicy from "../../../packages/ge-cli-core/src/ge_cli_core/secret-filename-policy.json" with { type: "json" };
import sensitiveKeyPolicy from "../../../packages/ge-cli-core/src/ge_cli_core/sensitive-key-policy.json" with { type: "json" };

const SECRET_FILE_NAMES = new RegExp(secretFilenamePolicy.secret_name_pattern);
const SECRET_TEMPLATE_SUFFIXES = secretFilenamePolicy.template_suffixes;
const SENSITIVE_KEYS = new Set(sensitiveKeyPolicy.exact);
const SENSITIVE_KEY_SUFFIXES = sensitiveKeyPolicy.suffixes;
const SAFE_KEYS = new Set(sensitiveKeyPolicy.safe_exact);
const KEY_NORMALIZATION_CONTRACT =
  "decode-json-unicode-escapes;ascii-acronym-boundaries;ascii-camel-boundaries;ascii-lower;non-ascii-delimiters";
if (sensitiveKeyPolicy.key_normalization !== KEY_NORMALIZATION_CONTRACT) {
  throw new Error("unsupported sensitive-key normalization contract");
}

function normalizedKey(key) {
  let decoded = key;
  // JSON keys may be captured before their Unicode escapes are decoded, and
  // may themselves sit inside another JSON string. Each pass consumes at
  // least one escape, so this input-derived bound always terminates.
  for (let index = 0; index <= key.length; index += 1) {
    const updated = decoded.replace(/\\u([0-9a-fA-F]{4})/g, (_match, hex) =>
      String.fromCodePoint(Number.parseInt(hex, 16)),
    );
    if (updated === decoded) break;
    decoded = updated;
  }
  return decoded
    .replace(/([A-Z]+)([A-Z][a-z])/g, "$1_$2")
    .replace(/([a-z0-9])([A-Z])/g, "$1_$2")
    .replace(/[A-Z]/g, (character) => character.toLowerCase())
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/^_+|_+$/g, "");
}

function isRedactionMarker(value) {
  return /^(?:«redacted:[^»]+»|\[redacted:[^\]]+\])$/.test(value);
}

/** Whether *path* is a dotenv template (`<any>.env[.<more>].<suffix>`) checked in linear time. */
function isDotenvTemplateName(path) {
  const slash = path.lastIndexOf("/");
  const name = slash >= 0 ? path.slice(slash + 1) : path;
  for (const suffix of SECRET_TEMPLATE_SUFFIXES) {
    if (name.endsWith(suffix)) {
      const stem = name.slice(0, -suffix.length);
      return stem.endsWith(".env") || stem.slice(0, -1).includes(".env.");
    }
  }
  return false;
}

/** Whether *path* names a file that only ever holds credentials, matching ge_cli_core.secret_scan.secret_name. */
export function isSecretFileName(path) {
  return SECRET_FILE_NAMES.test(path) && !isDotenvTemplateName(path);
}

/** Whether a field name holds credentials under the key policy: sensitive and not listed safe. */
export function isSensitiveKey(key) {
  const normalized = normalizedKey(key);
  return (
    !SAFE_KEYS.has(normalized) &&
    (SENSITIVE_KEYS.has(normalized) ||
      SENSITIVE_KEY_SUFFIXES.some((suffix) => normalized.endsWith(suffix)))
  );
}

export const CREDENTIAL_PATTERNS = sensitiveKeyPolicy.shapes.map(({ name, pattern }) => ({
    name,
    pattern: new RegExp(pattern, "g"),
  }));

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

function buildPreparedSecrets(secrets) {
  const composites = new Set();
  for (const secret of secrets) {
    try {
      const parsed = JSON.parse(secret);
      if (parsed !== null && typeof parsed === "object") composites.add(canonicalJson(parsed));
    } catch {
      // A scalar token is still eligible for exact text matching.
    }
  }
  return { secrets, composites, maxLength: -1, forms: [] };
}

function prepareExactSecrets(exactSecrets) {
  const secrets = [...new Set(exactSecrets)];
  for (const secret of secrets) {
    if (!isSafeExactSecret(secret)) {
      throw new TypeError(
        `refusing an exact secret below the ${MIN_EXACT_SECRET_LENGTH}-character/five-symbol scrubber floor`,
      );
    }
  }
  return buildPreparedSecrets(secrets);
}

function preparedForms(prepared, maxLength) {
  if (maxLength > prepared.maxLength) {
    prepared.onPrepare?.("forms");
    prepared.forms = [
      ...new Set(prepared.secrets.flatMap((secret) => exactSecretForms(secret, maxLength))),
    ].sort((left, right) => right.length - left.length);
    prepared.maxLength = maxLength;
  }
  return prepared.forms.filter((form) => form.length <= maxLength);
}

function canonicalJson(value) {
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
  if (value !== null && typeof value === "object") {
    return `{${Object.entries(value)
      .sort(([left], [right]) => compareCodePoints(left, right))
      .map(([key, child]) => `${JSON.stringify(key)}:${canonicalJson(child)}`)
      .join(",")}}`;
  }
  return JSON.stringify(value);
}

function compareCodePoints(left, right) {
  const leftPoints = Array.from(left, (character) => character.codePointAt(0));
  const rightPoints = Array.from(right, (character) => character.codePointAt(0));
  const length = Math.min(leftPoints.length, rightPoints.length);
  for (let index = 0; index < length; index += 1) {
    if (leftPoints[index] !== rightPoints[index]) return leftPoints[index] - rightPoints[index];
  }
  return leftPoints.length - rightPoints.length;
}

function precedingBackslashes(text, index) {
  let count = 0;
  for (let cursor = index - 1; cursor >= 0 && text[cursor] === "\\"; cursor -= 1) count += 1;
  return count;
}

function closingQuote(text, start, depth) {
  const span = depth + 1;
  if ((span & (span - 1)) !== 0) return -1;
  for (let cursor = text.indexOf('"', start); cursor >= 0; cursor = text.indexOf('"', cursor + 1)) {
    const backslashes = precedingBackslashes(text, cursor);
    if (backslashes >= depth && (backslashes - depth) % (2 * span) === 0) return cursor;
  }
  return -1;
}

function redactKeyedJsonStrings(text) {
  const parts = [];
  let copied = 0;
  let cursor = 0;
  while (true) {
    const keyOpen = text.indexOf('"', cursor);
    if (keyOpen < 0) break;
    const depth = precedingBackslashes(text, keyOpen);
    const keyClose = closingQuote(text, keyOpen + 1, depth);
    if (keyClose < 0) {
      // This quote is not an opener at a supported JSON encoding depth. It
      // must not prevent a later independent JSON object from being scrubbed.
      cursor = keyOpen + 1;
      continue;
    }
    let separator = keyClose + 1;
    while (/\s/u.test(text[separator] ?? "")) separator += 1;
    if (text[separator] !== ":") {
      cursor = keyOpen + 1;
      continue;
    }
    let valueOpen = separator + 1;
    while (/\s/u.test(text[valueOpen] ?? "")) valueOpen += 1;
    valueOpen += depth;
    if (text[valueOpen] !== '"') {
      cursor = keyOpen + 1;
      continue;
    }
    const valueClose = closingQuote(text, valueOpen + 1, depth);
    if (valueClose < 0) {
      cursor = keyOpen + 1;
      continue;
    }
    const valueEnd = valueClose - depth;
    const key = text.slice(keyOpen + 1, keyClose - depth);
    const value = text.slice(valueOpen + 1, valueEnd);
    if (value.trim() !== "" && isSensitiveKey(key) && !isRedactionMarker(value)) {
      parts.push(text.slice(copied, valueOpen + 1), "«redacted:keyed-secret»");
      copied = valueEnd;
      cursor = valueClose + 1;
    } else if (value.includes('\\"')) {
      // An innocuous key can carry a JSON document as its string value, and
      // that document has its own keys. Resume inside the value so the deeper
      // encoding level is paired rather than skipped.
      cursor = valueOpen + 1;
    } else {
      cursor = valueClose + 1;
    }
  }
  parts.push(text.slice(copied));
  return parts.join("");
}

function parsedExactSecret(value, prepared) {
  // Artifact walks visit every node, so canonicalising a node before knowing
  // whether any composite credential exists is wasted work in the common case.
  if (prepared.composites.size === 0) return false;
  if (value === null || typeof value !== "object") return false;
  return prepared.composites.has(canonicalJson(value));
}

/** Replace registered values first, then anything credential-shaped. */
function redactPrepared(text, prepared) {
  let out = text;
  // Exact values have to go first. A composite Codex auth.json stops matching
  // itself as soon as the JWT shape pass changes the document inside it,
  // leaving its opaque refresh token and account id behind.
  for (const form of preparedForms(prepared, text.length)) {
    out = out.split(form).join("«redacted:exact-secret»");
  }
  for (const { name, pattern } of CREDENTIAL_PATTERNS) {
    out = replaceShape(name, pattern, out, `\u00abredacted:${name}\u00bb`);
  }
  return redactKeyedJsonStrings(out);
}

const JWT_RUN = /[A-Za-z0-9_-]*/y;
const PEM_END = /-----END [A-Z ]*PRIVATE KEY-----/y;

/** Past a failed `\beyJ`'s base64url run, where every later `eyJ` fails too (scrubber.py `_jwt_resume`). */
function jwtResume(text, start) {
  if (start && /\w/.test(text[start - 1])) return start + 1;
  JWT_RUN.lastIndex = start + 3;
  JWT_RUN.exec(text);
  return JWT_RUN.lastIndex;
}

/** The end of the last END line, past which no BEGIN can close (scrubber.py `_pem_window`). */
function pemWindow(text) {
  for (let at = text.lastIndexOf("-----END "); at >= 0; at = text.lastIndexOf("-----END ", at - 1)) {
    PEM_END.lastIndex = at;
    if (PEM_END.exec(text)) return PEM_END.lastIndex;
    if (at === 0) break;
  }
  return 0;
}

/** Shapes whose regex rescans the rest of the text from every failed start (linear_shapes.py `_LINEAR_RULES`). */
const LINEAR_RULES = {
  "oauth-jwt": { literal: "eyJ", resume: jwtResume, window: (text) => text.length },
  "private-key": { literal: "-----BEGIN ", resume: (_text, start) => start + 1, window: pemWindow },
};

/**
 * `text.replace(pattern, marker)`, trying a quadratic shape only where a match can start, in linear time.
 * @param {string} name @param {RegExp} pattern @param {string} text @param {string} marker @returns {string}
 */
export function replaceShape(name, pattern, text, marker) {
  const rule = LINEAR_RULES[name];
  if (!rule) return text.replace(pattern, marker);
  const end = rule.window(text);
  const scope = end === text.length ? text : text.slice(0, end);
  const sticky = new RegExp(pattern.source, "y");
  let out = "";
  let last = 0;
  let at = 0;
  let start;
  while (at < end && (start = text.indexOf(rule.literal, at)) >= 0 && start < end) {
    sticky.lastIndex = start;
    if (sticky.exec(scope)) {
      out += text.slice(last, start) + marker;
      last = at = Math.max(sticky.lastIndex, start + 1);
    } else {
      at = rule.resume(text, start);
    }
  }
  return out + text.slice(last);
}

/** Replace each registered exact secret in text, then anything credential-shaped, with a marker. */
export function redactSecrets(text, exactSecrets = []) {
  return redactPrepared(text, prepareExactSecrets(exactSecrets));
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
 * Scrub an artifact as data, before JSON escaping changes what the scrubber can see.
 * Numbers are never rewritten; a key changes only when it holds credential material.
 */
export function redactArtifact(value, exactSecrets = [], key = null) {
  return redactArtifactPrepared(value, prepareExactSecrets(exactSecrets), key);
}

function redactArtifactPrepared(value, prepared, key = null) {
  const keyedContext = key !== null && isSensitiveKey(key);
  if (typeof value === "string") {
    // The key is stronger evidence than any substring pattern. Returning a
    // partial shape-redacted string here could retain the opaque renewable
    // portion of the same credential.
    if (keyedContext && value.trim() !== "") {
      return isRedactionMarker(value) ? value : "«redacted:keyed-secret»";
    }
    return redactPrepared(value, prepared);
  }
  if (Array.isArray(value)) {
    if (parsedExactSecret(value, prepared)) return "«redacted:exact-secret»";
    return value.map((item) => redactArtifactPrepared(item, prepared, key));
  }
  if (value !== null && typeof value === "object") {
    if (parsedExactSecret(value, prepared)) return "«redacted:exact-secret»";
    const scrubbed = [];
    const entries = Object.entries(value).map(([childKey, child]) => ({
      childKey,
      child,
      safeKey: redactPrepared(childKey, prepared),
    }));
    const groups = new Map();
    for (const entry of entries) {
      const keys = groups.get(entry.safeKey) ?? [];
      keys.push(entry.childKey);
      groups.set(entry.safeKey, keys);
    }
    const occupiedKeys = new Set(groups.keys());
    const collidingEntries = entries
      .filter(({ safeKey }) => groups.get(safeKey).length > 1)
      .sort((left, right) => {
        const safeOrder = compareCodePoints(String(left.safeKey), String(right.safeKey));
        return safeOrder || compareCodePoints(left.childKey, right.childKey);
      });
    const collisionNames = new Map();
    let nextRank = 1;
    for (const entry of collidingEntries) {
      let candidate;
      do {
        candidate = `«redacted:credential-key-${nextRank}»`;
        nextRank += 1;
      } while (occupiedKeys.has(candidate));
      collisionNames.set(entry, candidate);
      occupiedKeys.add(candidate);
    }
    for (const entry of entries) {
      const { childKey, child, safeKey: preparedKey } = entry;
      const safeKey = collisionNames.get(entry) ?? preparedKey;
      scrubbed.push([
        safeKey,
        redactArtifactPrepared(child, prepared, keyedContext ? key : childKey),
      ]);
    }
    return Object.fromEntries(scrubbed);
  }
  return value;
}

/** Exact-match inventory without ever returning or logging the matched value. */
export function containsExactSecret(value, exactSecrets, { onPrepare = null } = {}) {
  const prepared = buildPreparedSecrets([
    ...new Set(exactSecrets.filter(isSafeExactSecret)),
  ]);
  prepared.onPrepare = onPrepare;
  onPrepare?.("context");
  return containsExactSecretPrepared(value, prepared);
}

function containsExactSecretPrepared(value, prepared) {
  if (typeof value === "string") {
    return preparedForms(prepared, value.length).some((form) => value.includes(form));
  }
  if (Array.isArray(value)) {
    return (
      parsedExactSecret(value, prepared) ||
      value.some((item) => containsExactSecretPrepared(item, prepared))
    );
  }
  if (value !== null && typeof value === "object") {
    if (parsedExactSecret(value, prepared)) return true;
    return Object.entries(value).some(
      ([key, item]) =>
        containsExactSecretPrepared(key, prepared) ||
        containsExactSecretPrepared(item, prepared),
    );
  }
  return false;
}
