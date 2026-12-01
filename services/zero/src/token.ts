import {createHmac, timingSafeEqual} from 'node:crypto';

/** The audience and issuer of the API's sync token (`TOKEN_AUDIENCE`, `ISSUER` in the API). */
export const TOKEN_AUDIENCE = 'ge-zero';
export const TOKEN_ISSUER = 'ge-api';
/** The fewest bytes a signing secret may hold, as the API's `signing_key` requires. */
export const MIN_SECRET_BYTES = 32;

/** The secret both services sign and check with; refused when unset or under 32 bytes. */
export function signingSecret(environment: NodeJS.ProcessEnv = process.env): string {
  const secret = environment.GE_API_ZERO_SIGNING_SECRET;
  if (!secret || Buffer.byteLength(secret) < MIN_SECRET_BYTES) throw new Error('GE_API_ZERO_SIGNING_SECRET of at least 32 bytes is required');
  return secret;
}

/** A base64url segment as a JSON object; undefined when it is not one. */
function segment(text: string): Record<string, unknown> | undefined {
  try {
    const value: unknown = JSON.parse(Buffer.from(text, 'base64url').toString('utf8'));
    return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : undefined;
  } catch {return undefined;}
}

/** The account a `Bearer` sync token names, checked as the API mints it (`signed_tokens.py`): HS256 under
 *  *secret*, our audience and issuer, unexpired, with `sub`, `exp`, `iat` and `jti`; else undefined. */
export function tokenSubject(authorization: string | null, secret: string, now: number = Date.now()): string | undefined {
  const [scheme, token, ...rest] = (authorization ?? '').split(' ');
  if (scheme?.toLowerCase() !== 'bearer' || !token || rest.length) return undefined;
  const parts = token.split('.');
  if (parts.length !== 3) return undefined;
  const [head, body, signature] = parts;
  if (segment(head)?.alg !== 'HS256') return undefined;
  const expected = createHmac('sha256', secret).update(`${head}.${body}`).digest();
  const given = Buffer.from(signature, 'base64url');
  if (given.length !== expected.length || !timingSafeEqual(given, expected)) return undefined;
  const claims = segment(body);
  if (!claims || claims.iss !== TOKEN_ISSUER) return undefined;
  const audience = Array.isArray(claims.aud) ? claims.aud : [claims.aud];
  if (!audience.includes(TOKEN_AUDIENCE)) return undefined;
  if (typeof claims.exp !== 'number' || claims.exp * 1000 <= now) return undefined;
  // Review finding (a future `iat` or `nbf` passes here and not PyJWT) shown invalid: only the API signs these, with `iat` its own now
  // and no `nbf` (`signed_tokens.py`), so none exists without the secret, and comparing `iat` with this host's clock, which is not the
  // signer's, would refuse a fresh token whenever this clock trails.
  if (typeof claims.iat !== 'number' || typeof claims.jti !== 'string') return undefined;
  return typeof claims.sub === 'string' && claims.sub ? claims.sub : undefined;
}
