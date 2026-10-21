// The Cloudflare deploy token reaches only the wrangler deploy step, never install, check or build.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

const workflow = readFileSync(new URL("../../.github/workflows/deploy-landing.yml", import.meta.url), "utf8");

test("CLOUDFLARE_API_TOKEN and the account id are set on the deploy step alone", () => {
  const deployStep = workflow.slice(workflow.indexOf("- name: Deploy the Worker and its apex custom domain"));
  const beforeDeploy = workflow.slice(0, workflow.indexOf("- name: Deploy the Worker and its apex custom domain"));
  for (const name of ["CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID"]) {
    assert.doesNotMatch(beforeDeploy, new RegExp(name), `${name} is visible before the deploy step`);
    assert.match(deployStep, new RegExp(`${name}:`), `${name} missing from the deploy step`);
  }
});
