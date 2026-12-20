import { describe, it, expect } from "vitest";
import { parseBugTask } from "../contracts/validate";

describe("Bug task validation", () => {
  const validTask = {
    taskId: "PS-001",
    filePath: "checkout.py",
    suspectedBug: "Missing input validation",
    reasoning: "Negative quantities are accepted",
    severity: "high",
    status: "pending"
  };

  it("accepts valid structured data", () => {
    expect(parseBugTask(JSON.stringify(validTask)))
      .toEqual(validTask);
  });

  it("rejects missing fields", () => {
    expect(() => parseBugTask("{}")).toThrow();
  });

  it("rejects invalid severity", () => {
    expect(() => parseBugTask(JSON.stringify({
      ...validTask,
      severity: "unknown"
    }))).toThrow();
  });

  it("rejects malformed JSON", () => {
    expect(() => parseBugTask("not JSON")).toThrow();
  });

  it("accepts fenced JSON", () => {
    expect(parseBugTask(
      "```json\n" + JSON.stringify(validTask) + "\n```"
    )).toEqual(validTask);
  });
});
