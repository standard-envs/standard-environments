import { describe, expect, it } from "vitest";

import { CREDENTIAL_PATTERNS, isSecretFileName, redactSecrets, replaceShape } from "./credential-patterns.mjs";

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

  it("types replaceShape's text as a string", () => {
    // @ts-expect-error a number is not text; tsc fails here if the argument is untyped
    expect(() => replaceShape("x", /x/, 1, "[x]")).toThrow(TypeError);
  });

  // 2026-11-21 (PR 2568, Greptile): on main 256 KiB of `eyJ-` took 17 s to redact;
  // V8 already ran the PEM case in 48 ms, which this keeps linear.
  for (const unit of ["eyJ-", "-----BEGIN RSA PRIVATE KEY-----\n"]) {
    it(`redacts ${JSON.stringify(unit)} in linear time`, () => {
      /** Redact *size* bytes of the repeated unit. */
      const work = (size: number) => redactSecrets(unit.repeat(Math.floor(size / unit.length)));
      expect(growsLinearly(work, 32 * 1024)).toBe(true);
    });
  }

  it("matches credential-only filenames and skips dotenv templates like ge_cli_core.secret_scan", () => {
    for (const secret of [".env", "app/.env.local", "app/prod.env", ".env.jsonl", "auth.json", "credentials.json", "home/.config/gcloud/application_default_credentials.json", "id_ed25519", "server.key"]) {
      expect(isSecretFileName(secret), secret).toBe(true);
    }
    for (const safe of [".env.example", "app/.env.local.sample", "x.env.template", ".env.dist", "lead.jsonl", "lead/subagents/a.jsonl"]) {
      expect(isSecretFileName(safe), safe).toBe(false);
    }
  });
});

/** Whether *work* at four times *size* takes under 8x its time at *size*: linear work
 * takes about 4x and quadratic 16x. Best of three by the process's CPU time. */
function growsLinearly(work: (size: number) => unknown, size: number): boolean {
  /** The least CPU time of three runs of *work* at *n*. */
  const best = (n: number) =>
    Math.min(
      ...[0, 1, 2].map(() => {
        const started = process.cpuUsage();
        work(n);
        const spent = process.cpuUsage(started);
        return spent.user + spent.system;
      }),
    );
  return best(4 * size) < 8 * best(size);
}
