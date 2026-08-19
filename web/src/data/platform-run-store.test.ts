import { beforeEach, describe, expect, it } from "vitest";

import {
  forgetPlatformRunJob,
  platformRunStorageKey,
  readPlatformRunJobId,
  rememberPlatformRunJob,
  subscribePlatformRunJob,
} from "./platform-run-store";

const TASK_ID = "a3f9c1d8-4be2-477c-9a1c-3d5e7f9a1b3c";
const FIRST_JOB = "7db115b0-5575-4d8a-a6f1-dd2481988ceb";
const SECOND_JOB = "36af7554-ad7d-4141-b9bb-d31b12933aa0";

beforeEach(() => {
  window.localStorage.clear();
});

describe("platform run storage", () => {
  it("removes a job only when the scoped value still matches it", () => {
    rememberPlatformRunJob(TASK_ID, "dev-contributor", SECOND_JOB);

    expect(
      forgetPlatformRunJob(TASK_ID, "dev-contributor", FIRST_JOB),
    ).toBe(false);
    expect(readPlatformRunJobId(TASK_ID, "dev-contributor")).toBe(SECOND_JOB);
    expect(
      forgetPlatformRunJob(TASK_ID, "dev-contributor", SECOND_JOB),
    ).toBe(true);
    expect(readPlatformRunJobId(TASK_ID, "dev-contributor")).toBeUndefined();
  });

  it("a delayed write for one scope cannot erase another scope", () => {
    rememberPlatformRunJob(TASK_ID, "dev-contributor", FIRST_JOB);
    const contributorKey = window.localStorage.key(0) as string;
    const staleContributorValue = window.localStorage.getItem(contributorKey) as string;

    rememberPlatformRunJob(TASK_ID, "dev-lab", SECOND_JOB);
    // Model tab A committing an older same-scope write after tab B has already
    // persisted its independent scope.
    window.localStorage.setItem(contributorKey, staleContributorValue);

    expect(readPlatformRunJobId(TASK_ID, "dev-contributor")).toBe(FIRST_JOB);
    expect(readPlatformRunJobId(TASK_ID, "dev-lab")).toBe(SECOND_JOB);
  });

  it("synchronizes the current value after subscribing so no write is missed", () => {
    rememberPlatformRunJob(TASK_ID, "dev-contributor", FIRST_JOB);
    const observed: Array<string | undefined> = [];

    const unsubscribe = subscribePlatformRunJob(
      TASK_ID,
      "dev-contributor",
      (jobId) => observed.push(jobId),
    );

    expect(observed).toEqual([FIRST_JOB]);
    unsubscribe();
  });

  it("replaces only the same principal and task when a new run starts", () => {
    rememberPlatformRunJob(TASK_ID, "dev-contributor", FIRST_JOB);
    rememberPlatformRunJob(TASK_ID, "dev-lab", SECOND_JOB);
    rememberPlatformRunJob(TASK_ID, "dev-contributor", SECOND_JOB);

    expect(readPlatformRunJobId(TASK_ID, "dev-contributor")).toBe(SECOND_JOB);
    expect(readPlatformRunJobId(TASK_ID, "dev-lab")).toBe(SECOND_JOB);
    expect(window.localStorage.length).toBe(2);
  });

  it("never returns another principal's remembered job", () => {
    rememberPlatformRunJob(TASK_ID, "dev-contributor", FIRST_JOB);

    expect(readPlatformRunJobId(TASK_ID, "dev-lab")).toBeUndefined();
  });

  it("discards malformed persisted job ids instead of polling them", () => {
    window.localStorage.setItem(
      platformRunStorageKey(TASK_ID, "dev-contributor"),
      JSON.stringify({ version: 2, jobId: "not-a-uuid" }),
    );

    expect(readPlatformRunJobId(TASK_ID, "dev-contributor")).toBeUndefined();
    expect(
      window.localStorage.getItem(
        platformRunStorageKey(TASK_ID, "dev-contributor"),
      ),
    ).toBeNull();
  });
});
