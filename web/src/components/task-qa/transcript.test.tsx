import { describe, expect, it } from "vitest";
import type { QaTurn } from "@/data/task-qa-client";
import { messages } from "./transcript";

describe("restored failed turns", () => {
  it.each(["", "Partial answer."])(
    "keeps the reason visible with answer %j",
    (answer) => {
      const turn: QaTurn & { error: string } = {
        turn_id: "failed-turn",
        message: "Explain this run",
        answer,
        status: "failed",
        context_revision: 1,
        usage: {},
        evidence: [],
        feedback: null,
        error: "Provider rejected the request; reconnect your account.",
      };
      const assistant = messages([turn])[1];
      expect(assistant.content).toEqual([
        { type: "text", text: expect.stringContaining(turn.error) },
      ]);
      if (answer)
        expect(assistant.content).toEqual([
          { type: "text", text: expect.stringContaining(answer) },
        ]);
      expect(assistant.status).toEqual({ type: "incomplete", reason: "error" });
    },
  );
});
