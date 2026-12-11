// Written by credential-patterns-types.test.ts from tsc's declarations for the .mjs; do not edit.
// Regenerate from web/ with `pnpm exec vitest run src/lib/credential-patterns-types.test.ts -u`.
// Review (pre-push), shown invalid: `key?: null`, `onPrepare?: null` and the `any`s are what web
// already infers from the .mjs on main (same TS2345 and TS2322); typing the .mjs is another change.
/** Whether *path* names a file that only ever holds credentials, matching ge_cli_core.secret_scan.secret_name. */
export function isSecretFileName(path: any): boolean;
/** Whether a field name holds credentials under the key policy: sensitive and not listed safe. */
export function isSensitiveKey(key: any): boolean;
/** Whether global exact-value replacement cannot corrupt ordinary output. */
export function isSafeExactSecret(secret: any): boolean;
/**
 * `text.replace(pattern, marker)`, trying a quadratic shape only where a match can start, in linear time.
 * @param {string} name @param {RegExp} pattern @param {string} text @param {string} marker @returns {string}
 */
export function replaceShape(name: string, pattern: RegExp, text: string, marker: string): string;
/** Replace each registered exact secret in text, then anything credential-shaped, with a marker. */
export function redactSecrets(text: any, exactSecrets?: any[]): string;
/** Scrub JSON source without discarding its original non-secret byte layout. */
export function redactJsonText(text: any, exactSecrets?: any[]): string;
/**
 * Scrub an artifact as data, before JSON escaping changes what the scrubber can see.
 * Numbers are never rewritten; a key changes only when it holds credential material.
 */
export function redactArtifact(value: any, exactSecrets?: any[], key?: null): any;
/** Exact-match inventory without ever returning or logging the matched value. */
export function containsExactSecret(value: any, exactSecrets: any, { onPrepare }?: {
    onPrepare?: null | undefined;
}): any;
export const CREDENTIAL_PATTERNS: {
    name: string;
    pattern: RegExp;
}[];
