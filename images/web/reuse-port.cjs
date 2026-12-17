// Next's server.js calls listen(port, host); this adds reusePort for zero-downtime swaps
// and drains idle/keep-alive/upgraded HTTP sockets on SIGTERM/SIGINT (ge-release.sh).
const net = require("node:net");

const listen = net.Server.prototype.listen;
const trackedServers = new Set();
const STATIC_SEGMENT = /^(?:[a-z]+(?:-[a-z]+)*|v\d+|_next)$/;
const HEX_TOKEN = /^[0-9a-f]{12,}$/i;
const KEY_PREFIX = /^(?:ge-sk|sk)-/i;
let signalHandlersInstalled = false;

/** Return *rawUrl* without its query string and with identifier/token segments replaced by :id. */
function normalizeActivePath(rawUrl) {
  if (typeof rawUrl !== "string") return "";
  const q = rawUrl.indexOf("?");
  const path = q === -1 ? rawUrl : rawUrl.slice(0, q);
  return path
    .split("/")
    .map((segment) =>
      segment === "" ||
      (!HEX_TOKEN.test(segment) && !KEY_PREFIX.test(segment) && STATIC_SEGMENT.test(segment))
        ? segment
        : ":id",
    )
    .join("/");
}

/** Exit with signal status once all tracked listening servers close when no other handler runs. */
function beginAllShutdowns(signal) {
  const alone = process.listenerCount(signal) === 1;
  const pending = [...trackedServers].map((state) => state.shutdown(alone)).filter(Boolean);
  // Review finding (Thread 1, api-transport.ts SIGTERM listener) shown invalid:
  // start-server.js:377-380 installs cleanup on SIGTERM/SIGINT unless NEXT_MANUAL_SIG_HANDLE
  // is set (unset in Dockerfile/compose.yaml), so process.listenerCount(signal) > 1 in
  // production always includes Next's server.close() + exit(143); tested on standalone server.js.
  if (!alone) return;
  const code = signal === "SIGINT" ? 130 : 143;
  if (pending.length === 0) process.exit(code);
  Promise.all(pending).then(/** Exit after all listening servers close. */ () => process.exit(code));
}

/** Count tracked sockets by drain class, oldest active request, and active handles. */
function shutdownCounts(activeBySocket, now) {
  let idle = 0;
  let active = 0;
  let upgraded = 0;
  let oldest = null;
  for (const [socket, responses] of activeBySocket) {
    if (responses.size > 0) {
      active += 1;
      for (const res of responses) {
        if (res.geActive && (!oldest || res.geActive.startedAt < oldest.startedAt)) {
          oldest = res.geActive;
        }
      }
    } else if (socket.parser == null) {
      upgraded += 1;
    } else {
      idle += 1;
    }
  }
  const handles = new Map();
  for (const handle of process._getActiveHandles()) {
    const name = handle && handle.constructor ? handle.constructor.name : "unknown";
    handles.set(name, (handles.get(name) || 0) + 1);
  }
  const listed = [...handles.keys()].sort().map((name) => name + ":" + handles.get(name));
  return {
    idle,
    active,
    upgraded,
    handles: listed.join(","),
    oldestMs: oldest ? Math.max(0, now - oldest.startedAt) : null,
    oldestPath: oldest ? oldest.path : null,
  };
}

/** Register SIGTERM and SIGINT drain handlers once before listening callbacks attach. */
function ensureSignalHandlers() {
  if (signalHandlersInstalled) return;
  signalHandlersInstalled = true;
  process.on("SIGTERM", /** Drain servers on SIGTERM. */ () => beginAllShutdowns("SIGTERM"));
  process.on("SIGINT", /** Drain servers on SIGINT. */ () => beginAllShutdowns("SIGINT"));
}

/** Track sockets on *server* once so SIGTERM/SIGINT drops idle sockets and drains active ones. */
function trackHttpServer(server) {
  if (typeof server.closeIdleConnections !== "function") return;
  ensureSignalHandlers();
  if (!server.__geShutdownState) {
    const activeBySocket = new Map();
    const state = {
      shuttingDown: false,
      closePromise: null,
      shutdownStartedAt: 0,
      /** Reset per-listen shutdown state and re-register this server as active. */
      reset() {
        state.shuttingDown = false;
        state.closePromise = null;
        trackedServers.add(state);
      },
      /** Destroy idle or upgraded sockets, drain active ones via destroySoon, and close if alone. */
      shutdown(closeServer) {
        if (!state.shuttingDown) {
          state.shuttingDown = true;
          state.shutdownStartedAt = Date.now();
          const counts = shutdownCounts(activeBySocket, state.shutdownStartedAt);
          const oldestSuffix =
            counts.oldestPath !== null
              ? " active_oldest_ms=" + counts.oldestMs + " active_path=" + counts.oldestPath
              : "";
          console.log(
            "ge-web sigterm idle=" +
              counts.idle +
              " active=" +
              counts.active +
              " upgraded=" +
              counts.upgraded +
              " handles=" +
              counts.handles +
              oldestSuffix,
          );
          for (const [socket, active] of [...activeBySocket.entries()]) {
            if (active.size === 0) socket.destroy();
          }
        }
        if (!closeServer) return null;
        if (state.closePromise) return state.closePromise;
        if (!server.listening) return null;
        state.closePromise = new Promise(/** Wait for server close. */ (resolve) => {
          server.close(/** Resolve once closed. */ () => resolve());
        });
        return state.closePromise;
      },
    };
    server.__geShutdownState = state;
    server.on("connection", /** Track a new TCP socket or reject it once shutting down. */ (socket) => {
      if (state.shuttingDown) {
        socket.destroy();
        return;
      }
      activeBySocket.set(socket, new Set());
      socket.on("close", /** Drop closed socket state. */ () => activeBySocket.delete(socket));
    });
    server.on("request", /** Track active responses and close the socket once the last ends. */ (req, res) => {
      const socket = res.socket || req.socket;
      const active = socket ? activeBySocket.get(socket) : undefined;
      if (!active) return;
      res.geActive = { path: normalizeActivePath(req.url), startedAt: Date.now() };
      active.add(res);
      res.once("close", /** Destroy the keep-alive socket once its last active response closes. */ () => {
        active.delete(res);
        if (state.shuttingDown && active.size === 0) socket.destroySoon();
      });
    });
    server.on("close", /** Clear server shutdown state when closed so re-listening starts fresh. */ () => {
      if (state.shuttingDown && state.shutdownStartedAt) {
        console.log("ge-web sigterm closed ms=" + (Date.now() - state.shutdownStartedAt));
      }
      trackedServers.delete(state);
      state.shuttingDown = false;
      state.closePromise = null;
    });
  }
  server.__geShutdownState.reset();
}

/** Patch net.Server.prototype.listen with reusePort and HTTP shutdown socket tracking. */
net.Server.prototype.listen = function (port, ...rest) {
  trackHttpServer(this);
  if (typeof port !== "number") return listen.call(this, port, ...rest);
  const host = typeof rest[0] === "string" ? rest.shift() : undefined;
  return listen.call(this, { port, host, reusePort: true }, ...rest);
};
