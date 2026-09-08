/**
 * Every data client resolves here in both identity backends (ticket 403):
 * the `/api/ge` bridge decides what to attach (a WorkOS bearer token under
 * `oidc`, `X-Dev-User` from the `ge-dev-user` cookie under `dev_header`), so
 * the browser itself sends neither.
 */
export const API_BASE_URL = "/api/ge";
