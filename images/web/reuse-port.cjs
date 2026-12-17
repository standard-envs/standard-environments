// Next's server.js calls listen(port, host); this adds reusePort for zero-downtime swaps
// and drains idle/keep-alive HTTP sockets on SIGTERM/SIGINT (infra/main-vm/ge-release.sh).
const net = require("node:net");

const listen = net.Server.prototype.listen;
const trackedServers = new Set();
let signalHandlersInstalled = false;

/** Exit with signal status once all tracked listening servers close when no other handler runs. */
function beginAllShutdowns(signal) {
  const alone = process.listenerCount(signal) === 1;
  const pending = [...trackedServers].map((state) => state.shutdown(alone)).filter(Boolean);
  if (!alone) return;
  const code = signal === "SIGINT" ? 130 : 143;
  if (pending.length === 0) process.exit(code);
  Promise.all(pending).then(/** Exit after all listening servers close. */ () => process.exit(code));
}

/** Register SIGTERM and SIGINT drain handlers once before listening callbacks attach. */
function ensureSignalHandlers() {
  if (signalHandlersInstalled) return;
  signalHandlersInstalled = true;
  process.on("SIGTERM", /** Drain servers on SIGTERM. */ () => beginAllShutdowns("SIGTERM"));
  process.on("SIGINT", /** Drain servers on SIGINT. */ () => beginAllShutdowns("SIGINT"));
}

/** Track sockets on *server* so SIGTERM/SIGINT drops idle sockets and drains active ones. */
function trackHttpServer(server) {
  if (typeof server.closeIdleConnections !== "function") return;
  ensureSignalHandlers();
  if (server.__geShutdownTracked) return;
  server.__geShutdownTracked = true;
  const activeBySocket = new Map();
  let shuttingDown = false;
  let closePromise = null;
  const state = {
    /** Drop idle sockets, mark active headers Connection: close, and close if alone. */
    shutdown(closeServer) {
      if (!shuttingDown) {
        shuttingDown = true;
        for (const [socket, active] of [...activeBySocket.entries()]) {
          if (active.size === 0) socket.destroy();
          else for (const res of active) if (!res.headersSent) res.setHeader("Connection", "close");
        }
      }
      if (!closeServer) return null;
      if (closePromise) return closePromise;
      if (!server.listening) return null;
      closePromise = new Promise(/** Wait for server close. */ (resolve) => {
        server.close(/** Resolve once closed. */ () => resolve());
      });
      return closePromise;
    },
  };
  trackedServers.add(state);
  server.on("connection", /** Track a new TCP socket or reject it once shutting down. */ (socket) => {
    if (shuttingDown) {
      socket.destroy();
      return;
    }
    activeBySocket.set(socket, new Set());
    socket.on("close", /** Drop closed socket state. */ () => activeBySocket.delete(socket));
  });
  server.on("upgrade", /** Stop tracking sockets upgraded away from HTTP responses. */ (_req, socket) => {
    activeBySocket.delete(socket);
  });
  server.on("request", /** Mark active responses and close the socket once the last ends. */ (req, res) => {
    const socket = res.socket || req.socket;
    if (shuttingDown && !res.headersSent) res.setHeader("Connection", "close");
    const active = socket ? activeBySocket.get(socket) : undefined;
    if (!active) return;
    active.add(res);
    res.once("close", /** Destroy the keep-alive socket once its active response closes. */ () => {
      active.delete(res);
      if (shuttingDown && active.size === 0) socket.destroySoon();
    });
  });
  server.once("close", /** Allow re-tracking if this server listens again after close. */ () => {
    server.__geShutdownTracked = false;
    closePromise = null;
    trackedServers.delete(state);
  });
}

/** Patch net.Server.prototype.listen with reusePort and HTTP shutdown socket tracking. */
net.Server.prototype.listen = function (port, ...rest) {
  trackHttpServer(this);
  if (typeof port !== "number") return listen.call(this, port, ...rest);
  const host = typeof rest[0] === "string" ? rest.shift() : undefined;
  return listen.call(this, { port, host, reusePort: true }, ...rest);
};
