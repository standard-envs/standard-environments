import { describe, expect, it } from "vitest";

import { CREDENTIAL_PATTERNS, redactSecrets, replaceShape } from "./credential-patterns.mjs";

const JWT = "eyJabcdefgh.abcdefgh.abcdefgh";
const PIECES = [
  "eyJ",
  JWT,
  "é",
  "-",
  ".",
  "abcdefgh",
  "x",
  " ",
  "\n",
  "-----BEGIN RSA PRIVATE KEY-----",
  "-----BEGIN PRIVATE KEY-----",
  "-----END RSA PRIVATE KEY-----",
  "-----END ",
  "PRIVATE KEY-----",
  "-----",
];

/** Seeded strings built from the pieces the JWT and PEM shapes start, stop and fail on. */
function texts(count: number): string[] {
  let seed = 20261121;
  /** A small deterministic generator, so a failure names a reproducible text. */
  const next = (limit: number) => {
    seed = (seed * 1103515245 + 12345) % 2147483648;
    return seed % limit;
  };
  return Array.from({ length: count }, () =>
    Array.from({ length: next(41) }, () => PIECES[next(PIECES.length)]).join(""),
  );
}

describe("linear credential shapes", () => {
  for (const name of ["oauth-jwt", "private-key"]) {
    it(`replaces exactly what the ${name} pattern replaces`, () => {
      const { pattern } = CREDENTIAL_PATTERNS.find((shape) => shape.name === name)!;
      for (const text of texts(4000)) {
        expect(replaceShape(name, pattern, text, "[x]"), text).toBe(text.replace(pattern, "[x]"));
      }
    });
  }

  it("masks whole JWTs, including several and ones after `-` or non-ASCII text", () => {
    const { pattern } = CREDENTIAL_PATTERNS.find((shape) => shape.name === "oauth-jwt")!;
    for (const text of [JWT, `${JWT} ${JWT}`, `eyJ-${JWT}`, `éeyJ-${JWT}`, `x ${JWT}.`]) {
      const masked = replaceShape("oauth-jwt", pattern, text, "[x]");
      expect(masked, text).not.toContain(JWT);
      expect(masked, text).toBe(text.replace(pattern, "[x]"));
    }
  });

  // 2026-11-21 (PR 2568, Greptile): on main 256 KiB of `eyJ-` took 17 s to redact;
  // V8 already ran the PEM case in 48 ms, which this keeps linear.
  for (const unit of ["eyJ-", "-----BEGIN RSA PRIVATE KEY-----\n"]) {
    it(`redacts 256 KiB of ${JSON.stringify(unit)} in linear time`, () => {
      const text = unit.repeat(Math.floor((256 * 1024) / unit.length));
      const started = performance.now();
      redactSecrets(text);
      // Review (pre-push, Sonnet) shown invalid: not flaky; linear redaction runs in
      // milliseconds and main's `eyJ-` took 17 s, so 500 ms is far from both.
      expect(performance.now() - started).toBeLessThan(500);
    });
  }
});
