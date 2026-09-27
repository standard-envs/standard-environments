export function workosEnabled(): boolean {
  const backend = process.env.GE_IDENTITY__BACKEND ?? "dev_header";
  if (backend !== "dev_header" && backend !== "oidc") {
    throw new Error("Unsupported GE identity backend");
  }
  if (backend === "dev_header" && (process.env.GE_ENVIRONMENT_NAME ?? "local") !== "local") {
    throw new Error("Development identity is local-only");
  }
  return backend === "oidc";
}

export function authConfiguration() {
  if ((process.env.GE_ENVIRONMENT_NAME ?? "local") !== "local") {
    for (const name of ["GE_WEB_ORIGIN", "GE_API_INTERNAL_URL"] as const) {
      if (!process.env[name]?.trim()) {
        throw new Error(`${name} is required outside the local environment`);
      }
    }
  }
  const origin = new URL(process.env.GE_WEB_ORIGIN ?? "http://localhost:3000");
  const upstream = new URL(process.env.GE_API_INTERNAL_URL ?? "http://localhost:8001");
  for (const url of [origin, upstream]) {
    if (url.username || url.password || url.search || url.hash || url.pathname !== "/") {
      throw new Error("Authentication URLs must be origins without credentials");
    }
    if (url.protocol !== "https:" && !(url.protocol === "http:" && ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname))) {
      throw new Error("Authentication URLs require HTTPS outside loopback");
    }
  }
  return { origin: origin.origin, upstream: upstream.origin };
}

export function safeReturnPath(value: string | null): string {
  if (!value || !value.startsWith("/") || value.startsWith("//") || /[\\\r\n]/.test(value)) return "/tasks";
  const parsed = new URL(value, "https://ge.invalid");
  return parsed.origin === "https://ge.invalid" && !parsed.pathname.startsWith("/auth/")
    ? `${parsed.pathname}${parsed.search}` : "/tasks";
}

/** The pages a visitor may open; the API decides which reads back them (invite friends). */
export function isPublicPath(path: string): boolean {
  const { pathname } = new URL(path, "https://ge.invalid");
  return pathname === "/benchmarks" || /^\/benchmarks\/[^/]+$/.test(pathname);
}

export function signInHref(returnTo: string): string {
  return `/auth/sign-in?returnTo=${encodeURIComponent(returnTo)}`;
}

/** The API reads a visitor's pages make; without a session the bridge forwards nothing else. */
export function isVisitorApiPath(path: readonly string[]): boolean {
  const [head, id, tail, ...rest] = path;
  if (head === "runs") return id === undefined;
  if (head !== "datasets" || rest.length > 0) return false;
  return id === undefined || tail === undefined || tail === "leaderboard";
}
