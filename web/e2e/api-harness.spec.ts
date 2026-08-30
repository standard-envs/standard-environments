import { expect, test } from "@playwright/test";

const API = process.env.GE_P1_109_API_URL as string;
const PROXY = process.env.GE_P1_109_PROXY_URL as string;
const PATH = "/tasks?offset=0&limit=50";
const CONTRIBUTOR = process.env.GE_P1_109_CONTRIBUTOR_ID as string;
const READ_ONLY = process.env.GE_P1_109_READ_ONLY_ID as string;
const BENCHMARK_TASK_ID = "10900000-0000-4000-8000-000000000001";
const CONTRIBUTOR_TASK_ID = "10900000-0000-4000-8000-000000000002";

type TaskPage = {
  items: Array<{ task_id: string }>;
  total: number;
  limit: number;
  offset: number;
};

function taskIds(page: TaskPage): string[] {
  return page.items.map((item) => item.task_id).sort();
}

function auditPrivateHeaders(
  label: string,
  headers: Record<string, string>,
  violations: string[],
) {
  const cacheControl = headers["cache-control"] ?? "";
  const vary = new Set(
    (headers.vary ?? "")
      .split(",")
      .map((value) => value.trim().toLowerCase())
      .filter(Boolean),
  );
  if (!cacheControl.includes("private") || !cacheControl.includes("no-store")) {
    violations.push(`${label} lacks Cache-Control: private, no-store`);
  }
  if (!vary.has("x-dev-user")) {
    violations.push(`${label} lacks Vary: X-Dev-User`);
  }
}

test("isolates the same visible-task URL by principal", async ({ request }) => {
  const readiness = await request.get(`${API}/health/ready`);
  expect(readiness.ok()).toBe(true);
  expect(await readiness.json()).toMatchObject({
    status: "ok",
    database: "ok",
    object_storage: "ok",
  });

  const next = await request.get("/");
  expect(next.ok()).toBe(true);

  const directContributor = await request.get(`${API}${PATH}`, {
    headers: { "X-Dev-User": CONTRIBUTOR },
  });
  const directReadOnly = await request.get(`${API}${PATH}`, {
    headers: { "X-Dev-User": READ_ONLY },
  });
  expect(directContributor.ok()).toBe(true);
  expect(directReadOnly.ok()).toBe(true);
  const contributorAuthority = (await directContributor.json()) as TaskPage;
  const readOnlyAuthority = (await directReadOnly.json()) as TaskPage;
  expect(contributorAuthority.total).toBe(2);
  expect(taskIds(contributorAuthority)).toEqual(
    [BENCHMARK_TASK_ID, CONTRIBUTOR_TASK_ID].sort(),
  );
  expect(readOnlyAuthority.total).toBe(1);
  expect(taskIds(readOnlyAuthority)).toEqual([BENCHMARK_TASK_ID]);

  // Deliberately identical URL: only the principal header changes.
  const contributorResponse = await request.get(`${PROXY}${PATH}`, {
    headers: { "X-Dev-User": CONTRIBUTOR },
  });
  const readOnlyResponse = await request.get(`${PROXY}${PATH}`, {
    headers: { "X-Dev-User": READ_ONLY },
  });
  const repeatedContributorResponse = await request.get(`${PROXY}${PATH}`, {
    headers: { "X-Dev-User": CONTRIBUTOR },
  });
  const contributorPage = (await contributorResponse.json()) as TaskPage;
  const readOnlyPage = (await readOnlyResponse.json()) as TaskPage;
  const repeatedContributorPage =
    (await repeatedContributorResponse.json()) as TaskPage;
  const violations: string[] = [];
  for (const [label, response] of [
    ["direct contributor GET /tasks", directContributor],
    ["direct read-only GET /tasks", directReadOnly],
    ["proxied contributor GET /tasks", contributorResponse],
    ["proxied read-only GET /tasks", readOnlyResponse],
    ["repeated contributor GET /tasks", repeatedContributorResponse],
  ] as const) {
    auditPrivateHeaders(label, response.headers(), violations);
  }
  if (JSON.stringify(contributorPage) !== JSON.stringify(contributorAuthority)) {
    violations.push("contributor proxy rows/total differ from its authority");
  }
  if (JSON.stringify(readOnlyPage) !== JSON.stringify(readOnlyAuthority)) {
    violations.push("read-only proxy rows/total replay another principal");
  }
  if (
    JSON.stringify(repeatedContributorPage) !==
    JSON.stringify(contributorAuthority)
  ) {
    violations.push("repeated contributor rows/total differ from its authority");
  }
  if (contributorResponse.headers()["x-p1-109-cache"] !== "MISS") {
    violations.push("contributor request did not enter the real proxy");
  }
  if (readOnlyResponse.headers()["x-p1-109-cache"] !== "MISS") {
    violations.push("read-only request reused a shared cached response");
  }
  if (repeatedContributorResponse.headers()["x-p1-109-cache"] !== "MISS") {
    violations.push("repeated contributor request reused a cached response");
  }
  for (const [label, response] of [
    ["contributor", contributorResponse],
    ["read-only", readOnlyResponse],
    ["repeated contributor", repeatedContributorResponse],
  ] as const) {
    if (response.headers()["x-p1-109-stored-entries"] !== "0") {
      violations.push(`shared cache stored a ${label} representation`);
    }
  }

  expect(violations, violations.join("; ")).toEqual([]);
});
