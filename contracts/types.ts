export type TaskStatus =
  | "pending"
  | "test_generated"
  | "evidence_confirmed"
  | "repair_generated"
  | "accepted"
  | "rejected";

export interface BugTask {
  taskId: string;
  filePath: string;
  suspectedBug: string;
  reasoning: string;
  severity: "low" | "medium" | "high";
  status: TaskStatus;
}

export interface Evidence {
  taskId: string;
  testPath: string;
  failureReproduced: boolean;
  output: string;
}

export interface Repair {
  taskId: string;
  patchPath: string;
  changedFiles: string[];
}

export interface Verification {
  taskId: string;
  regressionPassed: boolean;
  evidenceTestPassed: boolean;
  hiddenTestsPassed: boolean;
  qualityGatePassed: boolean;
  accepted: boolean;
}
