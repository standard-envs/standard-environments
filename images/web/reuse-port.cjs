// Next's server.js calls listen(port, host); this adds reusePort so a release can start
// the new web beside the old one on the same port (infra/main-vm/ge-release.sh).
const net = require("node:net");
const listen = net.Server.prototype.listen;
net.Server.prototype.listen = function (port, ...rest) {
  if (typeof port !== "number") return listen.call(this, port, ...rest);
  const host = typeof rest[0] === "string" ? rest.shift() : undefined;
  return listen.call(this, { port, host, reusePort: true }, ...rest);
};
