// Next binds its socket before it calls register(). Cover requests that arrive during startup.
import instrumentation from "./web/.next/server/instrumentation.js";

await instrumentation.register();
