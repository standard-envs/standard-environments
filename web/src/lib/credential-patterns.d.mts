// Types for credential-patterns.mjs, so callers that do not compile JS (motion) see what web infers.
// The body is what emitted() in credential-patterns-types.test.ts returns, and that test fails when they differ.
export function isSensitiveKey(key: any): boolean;
/** Whether global exact-value replacement cannot corrupt ordinary output. */
export function isSafeExactSecret(secret: any): boolean;
export function redactSecrets(text: any, exactSecrets?: any[]): string;
/** Scrub JSON source without discarding its original non-secret byte layout. */
export function redactJsonText(text: any, exactSecrets?: any[]): string;
/**
 * Scrub an artifact as data, before JSON escaping changes what the scrubber
 * can see. Numbers are never rewritten; object keys change only when the key
 * itself contains credential material.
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
