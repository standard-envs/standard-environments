/** One Postgres connection read from a single URI. */
export type ParsedConnection = {
  host: string;
  port: number;
  database: string;
  login: string;
  password: string;
  /** True when the host is a Tailscale name. */
  tailscale: boolean;
};

/** Why a connection string was refused. The sentence holds no part of the input. */
export type ConnectionStringError = { error: string };

const SCHEME = "Use a postgresql:// or postgres:// connection string.";
const HOST = "The connection string needs a host.";
const DATABASE = "The connection string needs a database name.";
const LOGIN = "The connection string needs a login.";
const PASSWORD =
  "The connection string needs a password. Add :password after the login.";
const ENCODING =
  "The connection string has a percent sign that is not an encoding.";
const PORT = "The connection string's port is not between 1 and 65535.";

/** Percent-decode one URI part, or null when the encoding is broken. */
function decoded(value: string): string | null {
  try {
    return decodeURIComponent(value);
  } catch {
    return null;
  }
}

/** Read a PostgreSQL URL with a host, including while the user is still typing. */
function postgresUrl(value: string): URL | ConnectionStringError {
  const text = value.trim();
  let url: URL;
  try {
    url = new URL(text);
  } catch {
    // `URL` throws on an empty host and on a port above 65535, which have their own sentences.
    if (/^postgres(ql)?:\/\/[^@]*@:/i.test(text)) return { error: HOST };
    if (/^postgres(ql)?:\/\/[^/]*:\d{5,}\//i.test(text)) return { error: PORT };
    return { error: SCHEME };
  }
  if (url.protocol !== "postgresql:" && url.protocol !== "postgres:")
    return { error: SCHEME };
  if (!url.hostname) return { error: HOST };
  return url;
}

/** Match the API's DNS suffix check without removing the root dot twice on save. */
function isTailscaleHost(hostname: string): boolean {
  return hostname.toLowerCase().replace(/\.$/, "").endsWith(".ts.net");
}

/** Require a public password on save, but let users fill it in after importing fields. */
export function parsePostgresConnectionString(
  value: string,
  options?: { allowMissingPassword: boolean },
): ParsedConnection | ConnectionStringError {
  const url = postgresUrl(value);
  if ("error" in url) return url;
  // Import the fields DatabaseWrite accepts. URI options cannot override the API's TLS policy.
  const database = decoded(url.pathname.replace(/^\//, ""));
  if (database === null) return { error: ENCODING };
  if (!database) return { error: DATABASE };
  const login = decoded(url.username);
  if (login === null) return { error: ENCODING };
  if (!login) return { error: LOGIN };
  const password = url.password ? decoded(url.password) : "";
  if (password === null) return { error: ENCODING };
  const tailscale = isTailscaleHost(url.hostname);
  if (!password && !tailscale && !options?.allowMissingPassword)
    return { error: PASSWORD };
  const port = url.port ? Number(url.port) : 5432;
  if (!Number.isInteger(port) || port < 1 || port > 65535)
    return { error: PORT };
  return {
    // Both input modes rely on the API's _one_name for DNS validation and display its 422 message.
    host: url.hostname.toLowerCase(),
    port,
    database,
    login,
    password,
    tailscale,
  };
}

/**
 * Whether the host is a Tailscale name, read before the rest of the URI is
 * complete, or null when no host can be read yet.
 */
export function tailscaleHostOf(value: string): boolean | null {
  const url = postgresUrl(value);
  return "error" in url ? null : isTailscaleHost(url.hostname);
}

/** The connection as one URI with no password, for showing a saved one. */
export function connectionStringFrom(parts: {
  host: string;
  port: number;
  database: string;
  login: string;
}): string {
  const login = encodeURIComponent(parts.login);
  const database = encodeURIComponent(parts.database);
  return `postgresql://${login}@${parts.host}:${parts.port}/${database}`;
}

/** Supply the field password for a login whose URI has no password. */
export function withFieldPassword(value: string, password: string): string {
  if (!password) return value;
  const url = postgresUrl(value);
  if ("error" in url || !url.username || url.password) return value;
  url.password = encodeURIComponent(password);
  return url.toString();
}

/** Clear userinfo and query passwords after a refusal, discarding unusable URLs. */
export function withoutPassword(value: string): string {
  const url = postgresUrl(value);
  if ("error" in url) return "";
  url.password = "";
  // Snapshot the decoded keys because deleting a parameter changes the iterator.
  for (const key of new Set(url.searchParams.keys())) {
    if (key.toLowerCase() === "password") url.searchParams.delete(key);
  }
  return url.toString();
}
