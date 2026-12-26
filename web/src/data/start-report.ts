/** What a gate run's start did, as the API's gate answers and trial record carry it. */

import { z } from "zod";

import type { GateStart } from "@/contracts";

const lines = z.array(z.string());

export const startWireSchema = z
  .object({
    containers: z.array(
      z.object({
        service: z.string(),
        state: z.string(),
        health: z.string(),
        exit_code: z.number().int().nullable(),
        up: z.boolean(),
        grader: z.boolean(),
        log: lines,
      }),
    ),
    startup: z.object({ passed: z.boolean(), error: z.string().nullable(), log: lines }).nullable(),
    collectors: z.array(
      z.object({
        service: z.string(),
        command: z.string(),
        exit_code: z.number().int().nullable(),
        error: z.string().nullable(),
        log: lines,
      }),
    ),
    missing_files: z.array(z.string()),
  })
  .transform(({ containers, startup, collectors, missing_files }): GateStart => ({
    containers: containers.map(({ exit_code, ...row }) => ({ ...row, exitCode: exit_code })),
    startup,
    collectors: collectors.map(({ exit_code, ...row }) => ({ ...row, exitCode: exit_code })),
    missingFiles: missing_files,
  }));
