import { pageLabel } from "@/lib/page-label";
import { SITE_SHORT_NAME } from "@/lib/site";
import { MAX_TIMEOUT_MS } from "@/lib/timers";

/** The largest body a bridge passes on a route `uploadBodyLimit` names no limit for. */
const DEFAULT_BODY_BYTES = 257 * 1024 * 1024;

const requestHeaders = ["accept", "content-type", "range", "if-none-match", "if-modified-since", "last-event-id", "idempotency-key"];
/** The API redirects passed on to the browser: a route and the destination shapes it may send. */
const PASSED_REDIRECTS: readonly { route: (path: readonly string[]) => boolean; location: RegExp }[] = [
  // A pinned harness source archive on GitHub.
  {
    route: (path) => path.length === 3 && path[0] === "harnesses" && path[2] === "archive",
    location: /^https:\/\/github\.com\/[A-Za-z0-9_-]+\/[A-Za-z0-9_-][A-Za-z0-9_.-]*\/archive\/[a-f0-9]{40}\.tar\.gz$/,
  },
  // A plugin sign-in (`/sign-in`, or `/sign-in/<name>` from the card's buttons), sent to Google's or GitHub's consent page.
  {
    route: (path) => path[0] === "plugin-events" && path[2] === "sign-in"
      && (path.length === 3 || (path.length === 4 && path[3] !== "callback")),
    location: /^https:\/\/(accounts\.google\.com\/o\/oauth2\/v2\/auth|github\.com\/login\/oauth\/authorize)\?[^#\s]*$/,
  },
];

const responseHeaders = ["content-type", "content-disposition", "x-content-type-options", "content-range", "accept-ranges", "etag", "last-modified", "retry-after", "x-next-cursor", "link", "server-timing"];

let sseShuttingDown = false;
const activeSseClosers = new Set<() => void>();
let sigtermInstalled = false;

/** Close every active proxied body cleanly so Next.js drains before SIGKILL. */
export function closeEventStreamsForShutdown(): void {
  sseShuttingDown = true;
  for (const close of [...activeSseClosers]) close();
}

/** Reset proxy shutdown state between unit tests. */
export function resetEventStreamShutdownForTest(): void {
  sseShuttingDown = false;
  for (const close of [...activeSseClosers]) close();
  activeSseClosers.clear();
  syncSigtermListener();
}

/** Attach one SIGTERM listener only while at least one proxied body is open. */
function syncSigtermListener(): void {
  if (typeof process === "undefined" || typeof process.on !== "function") return;
  if (activeSseClosers.size > 0 && !sigtermInstalled) {
    process.on("SIGTERM", closeEventStreamsForShutdown);
    sigtermInstalled = true;
  } else if (activeSseClosers.size === 0 && sigtermInstalled) {
    process.off("SIGTERM", closeEventStreamsForShutdown);
    sigtermInstalled = false;
  }
}

/** Register a proxied body closer for process shutdown; returns its cleanup callback. */
function registerEventStream(close: () => void, signal: AbortSignal): () => void {
  let active = true;
  /** Remove this stream's shutdown callback and disconnect listener once. */
  const unregister = () => {
    if (!active) return;
    active = false;
    activeSseClosers.delete(close);
    signal.removeEventListener("abort", unregister);
    syncSigtermListener();
  };
  if (signal.aborted) return unregister;
  activeSseClosers.add(close);
  signal.addEventListener("abort", unregister, { once: true });
  syncSigtermListener();
  return unregister;
}

/** True when a Content-Type names an SSE body regardless of HTTP status; bridge and CLI proxy share this test. */
export function isEventStreamContentType(value: string | null): boolean {
  return Boolean(value?.toLowerCase().startsWith("text/event-stream"));
}

/** True when a forwarded response carries an HTTP 2xx Server-Sent Events body. */
function isEventStreamResponse(response: Response): boolean {
  return response.ok && Boolean(response.body) && isEventStreamContentType(response.headers.get("content-type"));
}

/** Close SSE cleanly on shutdown or non-client-abort upstream errors; error other bodies. */
export function withShutdownClose(body: ReadableStream<Uint8Array>, signal: AbortSignal, sse: boolean): ReadableStream<Uint8Array> {
  const reader = body.getReader();
  let closed = false;
  let unregister: () => void = () => undefined;
  return new ReadableStream({
    /** Register shutdown handling when the body starts, or apply it immediately once draining. */
    start(controller) {
      /** End SSE cleanly or error other bodies, and cancel the upstream reader. */
      const closeOnShutdown = () => {
        if (closed) return;
        closed = true;
        unregister();
        if (sse) controller.close();
        else controller.error(new Error("Proxied response interrupted by server shutdown"));
        void reader.cancel().catch(() => undefined);
      };
      if (sseShuttingDown) {
        closeOnShutdown();
        return;
      }
      unregister = registerEventStream(closeOnShutdown, signal);
    },
    /** Forward body bytes; end SSE cleanly on non-client-abort upstream termination and error others. */
    async pull(controller) {
      if (closed) return;
      try {
        const result = await reader.read();
        if (closed) return;
        if (result.done) {
          closed = true;
          unregister();
          controller.close();
          return;
        }
        controller.enqueue(result.value);
      } catch (error) {
        if (closed) return;
        closed = true;
        unregister();
        // Review finding shown invalid: Next logs failed-to-pipe on controller.error; no duplicate log here.
        if (!sse || signal.aborted) controller.error(error);
        else controller.close();
      }
    },
    /** Cancel the upstream reader and release the shutdown registration. */
    async cancel(reason) {
      closed = true;
      unregister();
      await reader.cancel(reason);
    },
  });
}

/**
 * Forwards a browser request with one server-attached identity header (403), or none for
 * the public site's comment reads; `authHeader` is the only difference between bridges.
 */
async function forwardIdentifiedRequest(
  request: Request, path: string[],
  configuration: { origin: string; upstream: string },
  authHeader: [name: string, value: string] | null,
  fetcher: typeof fetch,
  // Each bridge states its policy: whether its identity rides ambient browser credentials
  // (so needs the origin check), and its largest body, else the default.
  { ambient, maxBodyBytes = DEFAULT_BODY_BYTES, lifetimeSignal, wrapEventStream = true }: { ambient: boolean; maxBodyBytes?: number; lifetimeSignal?: AbortSignal; wrapEventStream?: boolean },
): Promise<Response> {
  const error = (status: number, message: string) => Response.json({ detail: message }, {
    status, headers: { "Cache-Control": "no-store" },
  });
  // The origin check guards ambient credentials; a caller-presented key is not one.
  if (ambient && !["GET", "HEAD"].includes(request.method) && request.headers.get("origin") !== configuration.origin) {
    return error(403, "Request origin is not allowed");
  }
  if (path.some((part) => !part || part === "." || part === ".." || part.includes("\\"))) {
    return error(400, "Invalid API path");
  }
  const packUpload = request.method === "POST" && STATE_PACK_UPLOAD_CONTROL.test(path.join("/"));
  const bodyLimit = packUpload ? MAX_SESSION_LIST_BYTES : maxBodyBytes;
  const url = new URL(`/${path.map(encodeURIComponent).join("/")}`, configuration.upstream);
  url.search = new URL(request.url).search;
  const headers = new Headers(authHeader ? [authHeader] : []);
  for (const name of requestHeaders) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  // The page that asked, from the browser's own Referer; the API logs it and decides nothing by it.
  // Review finding shown invalid: like `page_view`'s path it is client-asserted and only counted in logs, never trusted.
  const asking = pageLabel(request.headers.get("referer"));
  if (asking) {
    headers.set("x-ge-page", asking.page);
    if (asking.view) headers.set("x-ge-view", asking.view);
  }
  if (Number(request.headers.get("content-length")) > bodyLimit) return error(413, "Request body is too large");
  let exceeded = false;
  let received = 0;
  const headerDeadline = new AbortController();
  let headerTimer: ReturnType<typeof setTimeout> | undefined;
  // The deadline counts from the end of the upload, so a slow uplink is not a timeout.
  const startDeadline = () => {
    headerTimer ??= setTimeout(() => {
      headerDeadline.abort(new DOMException("API response headers timed out", "TimeoutError"));
    }, 240_000);
  };
  const body = request.body?.pipeThrough(new TransformStream<Uint8Array, Uint8Array>({
    transform(chunk, controller) {
      received += chunk.byteLength;
      if (received > bodyLimit) { exceeded = true; controller.error(new Error("Request too large")); }
      else controller.enqueue(chunk);
    },
    flush() {
      startDeadline();
    },
  }));
  const sendsBody = Boolean(body) && !["GET", "HEAD"].includes(request.method);
  if (!sendsBody) startDeadline();
  try {
    const init: RequestInit & { duplex?: "half" } = {
      method: request.method, headers, cache: "no-store", redirect: "manual",
      signal: AbortSignal.any([request.signal, headerDeadline.signal, ...(lifetimeSignal ? [lifetimeSignal] : [])]),
    };
    if (sendsBody) { init.body = body; init.duplex = "half"; }
    const upstreamStarted = performance.now();
    const upstream = await fetcher(url, init);
    const upstreamMs = performance.now() - upstreamStarted;
    clearTimeout(headerTimer);
    if (upstream.status >= 300 && upstream.status < 400 && upstream.status !== 304) {
      await upstream.body?.cancel();
      const location = upstream.headers.get("location") ?? "";
      if (
        upstream.status === 303 && ["GET", "HEAD"].includes(request.method) &&
        PASSED_REDIRECTS.some((rule) => rule.route(path) && rule.location.test(location))
      ) {
        return new Response(null, { status: 303, headers: {
          Location: location, "Cache-Control": "no-store", Vary: "Cookie",
        } });
      }
      return error(502, "Unexpected API redirect");
    }
    const outgoing = new Headers({ "Cache-Control": "no-store", Vary: "Cookie" });
    for (const name of responseHeaders) {
      const value = upstream.headers.get(name);
      if (value) outgoing.set(name, value);
    }
    outgoing.append("Server-Timing", `upstream;dur=${upstreamMs.toFixed(2)}`);
    // Register the target body for shutdown before reading it inside the redacted error path.
    if (packUpload && path.at(-1) === "target" && upstream.body) {
      const targetBody = withShutdownClose(upstream.body, request.signal, false);
      const bytes = await new Response(targetBody).arrayBuffer();
      return new Response(bytes, { status: upstream.status, headers: outgoing });
    }
    const response = new Response(upstream.body, { status: upstream.status, headers: outgoing });
    // Review findings shown invalid: all proxied bodies use the shutdown closer because untimed
    // cli-proxy and API streams can hold server.close() past Docker's 10 s kill; erroring non-SSE
    // keeps truncation visible (Next logs failed-to-pipe), and per-body copy is accepted.
    if (response.body && (wrapEventStream || !isEventStreamResponse(response))) {
      const sse = isEventStreamContentType(response.headers.get("content-type"));
      return new Response(withShutdownClose(response.body, request.signal, sse), { status: response.status, headers: outgoing });
    }
    return response;
  } catch (cause) {
    if (exceeded) return error(413, "Request body is too large");
    // A client that walked away is not an outage; only log when the upstream failed us.
    if (!request.signal.aborted && !lifetimeSignal?.aborted) {
      if (packUpload) console.error("GE API bridge could not complete a State Pack upload control request");
      else console.error(`GE API bridge could not reach ${configuration.upstream}`, cause);
    }
    const loopback = !packUpload && ["localhost", "127.0.0.1", "[::1]"].includes(new URL(configuration.upstream).hostname);
    return error(502, loopback ? `${SITE_SHORT_NAME} API is unavailable at ${configuration.upstream}` : `${SITE_SHORT_NAME} API is unavailable`);
  } finally {
    clearTimeout(headerTimer);
  }
}

/** Read expiry only for scheduling; AuthKit has already verified this bearer. */
function liveTokenExpiry(token: string): number | null {
  try {
    const payload: unknown = JSON.parse(Buffer.from(token.split(".")[1] ?? "", "base64url").toString("utf8"));
    if (!payload || typeof payload !== "object" || !("exp" in payload)) return null;
    const exp = payload.exp;
    if (typeof exp !== "number" || !Number.isFinite(exp)) return null;
    const expiry = Math.ceil(exp * 1000);
    return Number.isSafeInteger(expiry) ? expiry : null;
  } catch { return null; }
}

// AuthKit 4.6.3 refreshes within 30 seconds for short-lived tokens; the lead is not a setup deadline.
// A slower replacement recovers once at ready after the old stream drops.
const LIVE_EXPIRING_LEAD_MS = 20_000;

/** The end of the first complete SSE frame, treating CRLF as one line ending. */
function liveFrameEnd(text: string): number {
  let line = 0;
  for (let i = 0; i < text.length; i++) {
    if (text[i] !== "\r" && text[i] !== "\n") continue;
    if (text[i] === "\r" && i + 1 === text.length) return -1;
    const end = i + (text[i] === "\r" && text[i + 1] === "\n" ? 2 : 1);
    if (i === line) return end;
    line = end;
    i = end - 1;
  }
  return -1;
}

/** Relay complete frames and announce expiry between them, never inside a split frame. */
function withLiveDeadline(body: ReadableStream<Uint8Array>, clear: () => void, expiry: number, startNotice: (send: () => void) => void, signal: AbortSignal): ReadableStream<Uint8Array> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  const encoder = new TextEncoder();
  let pending = "";
  let announce = false;
  let closed = false;
  let unregister: () => void = () => undefined;
  /** Release both the expiry timers and the process-shutdown registration. */
  const cleanup = () => { unregister(); clear(); };
  return new ReadableStream({
    /** Schedule the notice even when the upstream is idle and drain cleanly on shutdown. */
    start(controller) {
      /** End the downstream chunked response cleanly and cancel the upstream reader. */
      const closeOnShutdown = () => {
        if (closed) return;
        closed = true;
        cleanup();
        controller.close();
        void reader.cancel().catch(() => undefined);
      };
      if (sseShuttingDown) {
        closeOnShutdown();
        return;
      }
      unregister = registerEventStream(closeOnShutdown, signal);
      startNotice(/** Announce expiry at an SSE frame boundary. */ () => {
        if (closed) return;
        // Review: an outstanding read has delivered no bytes to the caller; with no pending frame,
        // the notice precedes its first bytes. A partial frame stays buffered until its boundary.
        if (pending) announce = true;
        else controller.enqueue(encoder.encode(`event: expiring\ndata: ${expiry}\n\n`));
      });
    },
    /** Read until complete SSE frames arrive or the stream ends cleanly. */
    async pull(controller) {
      if (closed) return;
      try {
        for (;;) {
          const result = await reader.read();
          if (closed) return;
          if (result.done) {
            pending += decoder.decode();
            if (pending) controller.enqueue(encoder.encode(pending));
            closed = true;
            cleanup(); controller.close();
            return;
          }
          pending += decoder.decode(result.value, { stream: true });
          let end: number;
          let sent = false;
          while ((end = liveFrameEnd(pending)) >= 0) {
            controller.enqueue(encoder.encode(pending.slice(0, end)));
            pending = pending.slice(end);
            sent = true;
            if (announce) {
              controller.enqueue(encoder.encode(`event: expiring\ndata: ${expiry}\n\n`));
              announce = false;
            }
          }
          if (sent) return;
        }
      } catch (error) {
        if (closed) return;
        closed = true;
        cleanup();
        if (signal.aborted) controller.error(error);
        else controller.close();
      }
    },
    /** Cancel the upstream reader and clear its deadline and shutdown listener. */
    async cancel(reason) { closed = true; cleanup(); await reader.cancel(reason); },
  });
}

/** OIDC bridge: the browser holds a WorkOS session, never a bearer token. */
export async function forwardAuthenticatedRequest(
  request: Request, path: string[],
  configuration: { origin: string; upstream: string },
  accessToken: string,
  fetcher: typeof fetch = fetch,
): Promise<Response> {
  if (!accessToken) {
    return Response.json({ detail: "Sign-in required" }, { status: 401, headers: { "Cache-Control": "no-store" } });
  }
  const live = request.method === "GET" && path.length === 2 && path[0] === "live" && path[1] === "stream";
  const expiry = live ? liveTokenExpiry(accessToken) : null;
  const remaining = expiry === null ? null : expiry - Date.now();
  if (live && (remaining === null || remaining <= 0 || remaining > MAX_TIMEOUT_MS)) {
    return Response.json({ detail: "Live session credential has no usable expiry" }, { status: 401, headers: { "Cache-Control": "no-store" } });
  }
  const deadline = live ? new AbortController() : undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let noticeTimer: ReturnType<typeof setTimeout> | undefined;
  /** Release the one-shot expiry deadline after the stream ends or disconnects. */
  function clear() { clearTimeout(timer); clearTimeout(noticeTimer); request.signal.removeEventListener("abort", clear); }
  if (deadline && remaining !== null) {
    timer = setTimeout(/** Abort the upstream when its credential expires. */ () => { clear(); deadline.abort(new DOMException("Live credential expired", "AbortError")); }, remaining);
    request.signal.addEventListener("abort", clear, { once: true });
    if (request.signal.aborted) clear();
  }
  let streaming = false;
  try {
    const response = await forwardIdentifiedRequest(
      request, path, configuration, ["Authorization", `Bearer ${accessToken}`], fetcher, { ambient: true, maxBodyBytes: uploadBodyLimit(request, path), lifetimeSignal: deadline?.signal, wrapEventStream: !live },
    );
    if (!deadline || !isEventStreamResponse(response) || !response.body) return response;
    streaming = true;
    return new Response(withLiveDeadline(response.body, clear, expiry!, /** Schedule the one-shot expiry notice. */ (send) => {
      noticeTimer = setTimeout(send, Math.max(0, expiry! - Date.now() - LIVE_EXPIRING_LEAD_MS));
    }, request.signal), { status: response.status, statusText: response.statusText, headers: response.headers });
  } finally { if (!streaming) clear(); }
}

/**
 * SPEC 402's key shape under any configured prefix (>=4 chars ending in '-'), then 12 hex
 * and the secret: one dot, so a JWT never matches, and no web setting to keep in step.
 */
const API_KEY_SHAPE = /^[A-Za-z0-9_-]{3,}-[0-9a-f]{12}\.[A-Za-z0-9_-]+$/;

/** The platform key a CLI presented as its bearer, or null for anything else. */
export function presentedApiKey(request: Request): string | null {
  const match = /^bearer\s+(\S+)\s*$/i.exec(request.headers.get("authorization") ?? "");
  return match && API_KEY_SHAPE.test(match[1]) ? match[1] : null;
}

/** POST upload routes with no bridge body cap: the API checks the caller, then streams each under its own limits (task bundles,
 *  analyses, archives, docs videos, sandbox setups, and carry-in files). */
const UNLIMITED_POST_UPLOAD_ROUTES = [/^bundles$/, /^bundles\/start-sheet$/, /^rounds\/[^/]+\/analyses$/, /^analyses$/, /^harnesses\/versions$/, /^mcp-catalog\/servers$/, /^docs\/videos$/, /^sandbox-setups$/, /^sandbox-setups\/[^/]+\/revisions$/, /^sandboxes\/[^/]+\/carry-in$/];

const STATE_PACK_UPLOAD_CONTROL = /^refinement\/eval-artifacts\/state-packs\/[^/]+\/uploads(?:\/[^/]+\/(?:target|finalize|cancel))?$/;
const STATE_ARCHIVE_UPLOAD = /^refinement\/eval-artifacts\/(?:state-packs|state-items)\/[^/]+\/save$/;
// STA-2092 (2027-01-01): the key bridge rejected 1 MiB + 1 byte. In a local test
// the service accepted 2,098,732 gzip bytes and rejected 16,783,290 with 413.
const MAX_STATE_ARCHIVE_BYTES = 16 * 1024 ** 2;

/** POST uploads streamed through the bridge: bundles, overlays, analyses, state archives, live workflow
 *  batches, harness, MCP server and sandbox setup archives, and documentation images and videos. */
const UPLOAD_ROUTES = [...UNLIMITED_POST_UPLOAD_ROUTES, STATE_ARCHIVE_UPLOAD, /^docs\/images$/, /^skill-overlays$/, /^workflows\/[^/]+\/batches$/];
// No replacement upload cap: the old 2-per-identity and 6-total counts had no dated
// incident (STA-499, 2026-12-12). Harness and MCP pushes have no API slot either (STA-489).

/** Routes whose PUT streams one task file of an upload session: only a store that signs
 *  no upload URL (a local one) names them; on GCS a file never comes this way. */
const UPLOAD_PUT_ROUTES = [/^uploads\/[^/]+\/files\/\d+$/];

/** True when *path* is an upload route of either method; `proxy.ts`'s matcher skips exactly these. */
export function isUploadRoute(path: string[]): boolean {
  const route = path.join("/");
  return [...UPLOAD_ROUTES, ...UPLOAD_PUT_ROUTES].some((upload) => upload.test(route));
}

/** True when *request* is a POST to one of `UPLOAD_ROUTES` or a PUT to one of `UPLOAD_PUT_ROUTES`. */
function isUpload(request: Request, path: string[]): boolean {
  const route = path.join("/");
  const routes = { POST: UPLOAD_ROUTES, PUT: UPLOAD_PUT_ROUTES }[request.method] ?? [];
  return routes.some((upload) => upload.test(route));
}

/** Mirrors MAX_BUNDLE_DECOMPRESSED_BYTES in packages/ge-core/src/ge_core/bundle.py: one file's cap. */
const MAX_SESSION_FILE_BYTES = 2 * 1024 ** 3;

/** Mirrors task session file lists and the State Pack control JSON limit. */
const MAX_SESSION_LIST_BYTES = 1024 * 1024;

/** Mirrors MAX_IMAGE_REQUEST_BYTES in services/api/src/ge_api/routers/docs.py. */
const MAX_DOC_IMAGE_REQUEST_BYTES = 8 * 1024 * 1024 + 64 * 1024;

/** Mirrors MAX_LIVE_STREAM_BYTES in packages/ge-core/src/ge_core/live_trajectory.py: one live batch's cap. */
const MAX_LIVE_BATCH_BYTES = 64 * 1024 * 1024;

/** The body an upload session's file PUT or file list may carry, whoever sends it; undefined leaves a route its default cap. */
function uploadBodyLimit(request: Request, path: string[]): number | undefined {
  const route = path.join("/");
  // Bundles and archives parse on arrival with no compressed cap here; docs/videos has no cap (owner's call).
  if (request.method === "POST" && UNLIMITED_POST_UPLOAD_ROUTES.some((upload) => upload.test(route))) return Number.POSITIVE_INFINITY;
  if (request.method === "POST" && STATE_ARCHIVE_UPLOAD.test(route)) return MAX_STATE_ARCHIVE_BYTES;
  if (request.method === "POST" && route === "docs/images") return MAX_DOC_IMAGE_REQUEST_BYTES;
  if (request.method === "POST" && /^workflows\/[^/]+\/batches$/.test(route)) return MAX_LIVE_BATCH_BYTES;
  if (request.method === "PUT" && UPLOAD_PUT_ROUTES.some((upload) => upload.test(route))) return MAX_SESSION_FILE_BYTES;
  return request.method === "POST" && route === "uploads" ? MAX_SESSION_LIST_BYTES : undefined;
}

/** Body bytes a not-yet-verified key may send to any route but an upload (the API parses first). */
const API_KEY_BODY_BYTES = 1024 * 1024;

/** API-key bridge (TM-01): forwards the CLI's own key unchanged; the API verifies it. */
export async function forwardApiKeyRequest(
  request: Request, path: string[],
  configuration: { origin: string; upstream: string },
  apiKey: string,
  fetcher: typeof fetch = fetch,
): Promise<Response> {
  const limit = isUpload(request, path) ? uploadBodyLimit(request, path) : API_KEY_BODY_BYTES;
  return forwardIdentifiedRequest(
    request, path, configuration, ["Authorization", `Bearer ${apiKey}`], fetcher, { ambient: false, maxBodyBytes: limit },
  );
}

/**
 * Dev bridge (403, local-only): the role switcher's cookie becomes `X-Dev-User`
 * here, server-side; the browser never sets the header itself.
 */
export async function forwardDevHeaderRequest(
  request: Request, path: string[],
  configuration: { origin: string; upstream: string },
  devUserId: string,
  fetcher: typeof fetch = fetch,
): Promise<Response> {
  if (!devUserId) {
    return Response.json({ detail: "No development identity selected" }, {
      status: 400, headers: { "Cache-Control": "no-store" },
    });
  }
  return forwardIdentifiedRequest(
    request, path, configuration, ["X-Dev-User", devUserId], fetcher, { ambient: true, maxBodyBytes: uploadBodyLimit(request, path) },
  );
}

/**
 * Public-site bridge: the Worker presents a draft or review-link token from an HttpOnly cookie, its own
 * signature on a public comment post, or none on a comment read; the API verifies each token itself.
 */
export async function forwardBearerRequest(
  request: Request, path: string[],
  configuration: { origin: string; upstream: string },
  token: string | null,
  fetcher: typeof fetch = fetch,
): Promise<Response> {
  return forwardIdentifiedRequest(
    request, path, configuration, token ? ["Authorization", `Bearer ${token}`] : null, fetcher,
    { ambient: false, maxBodyBytes: path[0] === "blog" && path[1] === "comments" && request.method === "POST" ? 64 * 1024 : API_KEY_BODY_BYTES },
  );
}
