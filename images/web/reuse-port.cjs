// Next's server.js calls listen(port, host); this adds reusePort so a release can start
// the new web beside the old one on the same port (infra/main-vm/ge-release.sh).
const net = require("node:net");

const listen = net.Server.prototype.listen;
const trackedServers = new Set();
let signalHandlersInstalled = false;

/** Close idle, 0-byte, and post-response keep-alive sockets across tracked HTTP servers. */
function beginAllShutdowns(signal) {
  const alone = process.listenerCount(signal) === 1;
  for (const state of [...trackedServers]) state.shutdown(alone);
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
  if (typeof server.closeIdleConnections !== "function" || server.__geShutdownTracked) return;
  server.__geShutdownTracked = true;
  const activeBySocket = new Map();
  let shuttingDown = false;
  const state = {
    /** Drop idle sockets, mark active headers Connection: close, and close if alone. */
    shutdown(closeServer) {
      if (shuttingDown) return;
      shuttingDown = true;
      for (const [socket, active] of [...activeBySocket.entries()]) {
        if (active.size === 0) socket.destroy();
        else for (const res of active) if (!res.headersSent) res.setHeader("Connection", "close");
      }
      if (closeServer && server.listening) server.close();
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
  server.once("close", /** Stop tracking this server after it closes. */ () => trackedServers.delete(state));
}

/** Patch net.Server.prototype.listen with reusePort and HTTP shutdown socket tracking. */
net.Server.prototype.listen = function (port, ...rest) {
  ensureSignalHandlers();
  trackHttpServer(this);
  if (typeof port !== "number") return listen.call(this, port, ...rest);
  const host = typeof rest[0] === "string" ? rest.shift() : undefined;
  return listen.call(this, { port, host, reusePort: true }, ...rest);
};
