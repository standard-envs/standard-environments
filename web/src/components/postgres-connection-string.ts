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
  if (database === null) return { error: ENCODING };
  if (!database) return { error: DATABASE };
  const login = decoded(url.username);
  if (login === null) return { error: ENCODING };
  if (!login) return { error: LOGIN };
  const password = url.password ? decoded(url.password) : "";
  if (password === null) return { error: ENCODING };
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

/**
 * Whether the host is a Tailscale name, read before the rest of the URI is
 * complete, or null when no host can be read yet.
 */
export function tailscaleHostOf(value: string): boolean | null {
  let url: URL;
  try {
    url = new URL(value.trim());
  } catch {
    return null;
  }
  if (url.protocol !== "postgresql:" && url.protocol !== "postgres:")
    return null;
  if (!url.hostname) return null;
  return url.hostname.toLowerCase().endsWith(".ts.net");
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

/**
 * The URI with a password added when its authority names a login and no
 * password. The join sits at the "@" ending the authority, so an encoded "@"
 * in the login stays put.
 */
export function withFieldPassword(value: string, password: string): string {
  if (!password) return value;
  const text = value.trim();
  const scheme = text.match(/^postgres(?:ql)?:\/\//i);
  if (!scheme) return value;
  const rest = text.slice(scheme[0].length);
  const marks = ["/", String.fromCharCode(63), "#"]
    .map((mark) => rest.indexOf(mark))
    .filter((at) => at >= 0);
  const cut = marks.length ? Math.min(...marks) : rest.length;
  const authority = rest.slice(0, cut);
  const at = authority.lastIndexOf("@");
  // A ":" before that "@" is the password already there.
  if (at < 0 || authority.slice(0, at).includes(":")) return value;
  return `${scheme[0]}${authority.slice(0, at)}:${encodeURIComponent(password)}@${authority.slice(at + 1)}${rest.slice(cut)}`;
}

/** The query with every `password` parameter removed and the rest kept. */
function queryWithoutPassword(query: string): string {
  const kept = query
    .replace(/^[?#]/, "")
    .split("&")
    .filter((part) => part.split("=")[0].toLowerCase() !== "password");
  return kept.length ? `?${kept.join("&")}` : "";
}

/**
 * The same URI with its password removed, so a refusal keeps no secret. The
 * userinfo password ends at the last "@" before the path, and a `password`
 * query parameter goes too, with the other parameters left as typed.
 */
export function withoutPassword(value: string): string {
  const text = value.trim();
  const scheme = text.match(/^postgres(?:ql)?:\/\//i);
  if (!scheme) return value;
  const rest = text.slice(scheme[0].length);
  const marks = ["/", String.fromCharCode(63), "#"]
    .map((mark) => rest.indexOf(mark))
    .filter((at) => at >= 0);
  const authority = rest.slice(
    0,
    marks.length ? Math.min(...marks) : rest.length,
  );
  const at = authority.lastIndexOf("@");
  const head = at < 0 ? authority : `${authority.slice(0, at).split(":")[0]}@${authority.slice(at + 1)}`;
  const after = rest.slice(authority.length);
  // A "#" starts the fragment, which stays whole; only the query before it loses `password`.
  const hashAt = after.indexOf("#");
  const before = hashAt < 0 ? after : after.slice(0, hashAt);
  const fragment = hashAt < 0 ? "" : after.slice(hashAt);
  const queryAt = before.indexOf("?");
  const path = queryAt < 0 ? before : before.slice(0, queryAt);
  const query = queryAt < 0 ? "" : queryWithoutPassword(before.slice(queryAt));
  return `${scheme[0]}${head}${path}${query}${fragment}`;
}
