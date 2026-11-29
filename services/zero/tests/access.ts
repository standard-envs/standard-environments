import {createHmac} from 'node:crypto';
import {handleRequest as handle, type Access} from '../src/handler.ts';
import {TOKEN_AUDIENCE, TOKEN_ISSUER} from '../src/token.ts';

export const SECRET = 'test-signing-secret-of-32-bytes!';
export const ACCOUNT = 'verified-account';
/** The stored list of a signed-in account that holds no grant. */
export const KEYS = ['audience:public', 'audience:signed_in', `user:${ACCOUNT}`, 'bench:open'];

/** A sync token as the API mints it for `ACCOUNT`, with *claims* replacing its own. */
export function signedToken(claims: Record<string, unknown> = {}, secret = SECRET): string {
  const now = Math.floor(Date.now() / 1000);
  const encode = /** One base64url JSON segment. */ (value: object) => Buffer.from(JSON.stringify(value)).toString('base64url');
  const signing = `${encode({alg: 'HS256', typ: 'JWT'})}.${encode({sub: ACCOUNT, aud: TOKEN_AUDIENCE, iss: TOKEN_ISSUER, iat: now, exp: now + 300, jti: 'test', ...claims})}`;
  return `${signing}.${createHmac('sha256', secret).update(signing).digest('base64url')}`;
}
export const TOKEN = signedToken();

/** A viewer whose token verifies under `SECRET` and whose stored list is *keys*. */
export function access(keys: string[] = KEYS): Access {
  return {secret: SECRET, held: async () => keys};
}

/** The handler for a viewer holding `KEYS`, or the *viewer* given. */
export function handleRequest(input: Request, url: string, fetcher?: typeof fetch,
  served?: Parameters<typeof handle>[4], viewer: Access = access()): Promise<Response> {
  return handle(input, url, viewer, fetcher, served);
}
