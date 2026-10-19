import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
/** @type {{ name: string, exports: Record<string, {default: string}> }} */
const zeroPackage = require("./node_modules/@rocicorp/zero/package.json");
const webRoot = path.dirname(fileURLToPath(import.meta.url));

// Shared service queries must use the client's private Zero symbols, including every exported subpath.
export const zeroRuntimeAliases = Object.fromEntries(
  Object.entries(zeroPackage.exports).map(([specifier, entry]) => [
    specifier === "." ? zeroPackage.name : `${zeroPackage.name}${specifier.slice(1)}`,
    path.resolve(webRoot, "node_modules", zeroPackage.name, entry.default),
  ]),
);
