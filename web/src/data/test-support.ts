/**
 * The bridge origin every data client resolves to in both identity backends
 * (ticket 403) -- tests assert against this instead of repeating the string.
 */
export const API_BASE = "/api/ge";
export const apiUrl = (path: string): string => `${API_BASE}${path}`;
