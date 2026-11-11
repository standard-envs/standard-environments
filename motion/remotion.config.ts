import path from "node:path";
import { Config } from "@remotion/cli/config";
import { enableTailwind } from "@remotion/tailwind-v4";

const motion = process.cwd();
const web = path.resolve(motion, "../web");

Config.overrideWebpackConfig(/** Render web components as they are: `@/` is web's source, Next's router and link are stand-ins. */ (config) => {
  const withTailwind = enableTailwind(config);
  const alias = (withTailwind.resolve?.alias ?? {}) as Record<string, string>;
  return {
    ...withTailwind,
    resolve: {
      ...withTailwind.resolve,
      alias: {
        ...alias,
        "@": path.join(web, "src"),
        "next/navigation": path.join(motion, "src/stubs/next-navigation.ts"),
        "next/link": path.join(motion, "src/stubs/next-link.tsx"),
        react: alias.react ?? path.join(motion, "node_modules/react"),
        "react-dom": alias["react-dom"] ?? path.join(motion, "node_modules/react-dom"),
      },
      modules: [path.join(motion, "node_modules"), path.join(web, "node_modules"), "node_modules"],
    },
  };
});
