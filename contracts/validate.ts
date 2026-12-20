import type { BugTask } from "./types";

export function parseBugTask(raw: string): BugTask {
  const cleaned = raw
    .trim()
    .replace(/^```(?:json)?\s*/i, "")
    .replace(/\s*```$/, "");

  const data = JSON.parse(cleaned);

  if (
    !data ||
    typeof data !== "object" ||
    typeof data.taskId !== "string" ||
    typeof data.filePath !== "string" ||
    typeof data.suspectedBug !== "string" ||
    typeof data.reasoning !== "string" ||
    !["low", "medium", "high"].includes(data.severity) ||
    data.status !== "pending"
  ) {
    throw new Error("Invalid bug task schema");
  }

  return data as BugTask;
}
