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
const PORT = "The connection string's port is not between 1 and 65535.";

/** Percent-decode one URI part, or null when the encoding is broken. */
function decoded(value: string): string | null {
  try {
    return decodeURIComponent(value);
  } catch {
    return null;
  }
}

/**
 * Read `postgresql://` or `postgres://` into its fields. The password is empty
 * when the URI omits it, which only a Tailscale host may do.
 */
export function parsePostgresConnectionString(
  value: string,
): ParsedConnection | ConnectionStringError {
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
  const database = decoded(url.pathname.replace(/^\//, ""));
  if (!database) return { error: DATABASE };
  const login = decoded(url.username);
  if (!login) return { error: LOGIN };
  const password = url.password ? decoded(url.password) : "";
  if (password === null) return { error: PASSWORD };
  const tailscale = url.hostname.toLowerCase().endsWith(".ts.net");
  if (!password && !tailscale) return { error: PASSWORD };
  const port = url.port ? Number(url.port) : 5432;
  if (!Number.isInteger(port) || port < 1 || port > 65535)
    return { error: PORT };
  return {
    host: url.hostname.toLowerCase(),
    port,
    database,
    login,
    password,
    tailscale,
  };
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

/** The same URI with its password removed, so a refusal keeps no secret. */
export function withoutPassword(value: string): string {
  // The password ends at the last "@": an unencoded "@" inside it is still the password.
  const text = value.trim();
  const at = text.lastIndexOf("@");
  const scheme = text.match(/^postgres(?:ql)?:\/\//i);
  if (!scheme || at < 0) return value;
  const login = text.slice(scheme[0].length, at).split(":")[0];
  return `${scheme[0]}${login}@${text.slice(at + 1)}`;
}
