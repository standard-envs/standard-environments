// Scratch config living OUTSIDE the workspace: runs a trace test against web/src without writing into the repo.
const WEB = "C:/Users/Froredion/Documents/GitHub/general-environments/web";
export default {
  root: "C:/Users/Froredion/Documents/GitHub/loop-engineering/erick-docs/runs/20261018-113751/artifacts/.scratch-web",
  resolve: { alias: { "@": `${WEB}/src`, vitest: `${WEB}/node_modules/vitest` } },
  server: { fs: { strict: false } },
  test: { environment: "node", include: ["src/**/*.test.ts"], server: { deps: { inline: [/general-environments/] } } },
};
