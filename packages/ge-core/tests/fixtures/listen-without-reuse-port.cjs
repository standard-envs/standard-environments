// Node refuses reusePort on macOS (ENOTSUP). Loaded before reuse-port.cjs, this drops the
// option from each listen, so the shutdown tests still run that file as production has it.
const net = require("node:net");

const listen = net.Server.prototype.listen;

/** Listen as asked, minus reusePort. */
net.Server.prototype.listen = function (options, ...rest) {
  if (options?.reusePort) options = { ...options, reusePort: false };
  return listen.call(this, options, ...rest);
};
