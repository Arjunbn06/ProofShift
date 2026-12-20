export type EvidenceVerdict =
  | "behavioral_failure"
  | "invalid_test"
  | "not_reproduced"
  | "execution_error";

export interface EvidenceResult {
  verdict: EvidenceVerdict;
  failureReproduced: boolean;
  reason: string;
}

export function classifyEvidence(
  output: string,
  exitCode: number
): EvidenceResult {

  const summary = output.match(/Ran (\d+) tests?/);

  if (!summary || Number(summary[1]) === 0) {
    return {
      verdict: "invalid_test",
      failureReproduced: false,
      reason: "No executed tests confirmed"
    };
  }

  if (
    /(?:SyntaxError|ImportError|ModuleNotFoundError|NameError|IndentationError):/.test(output) ||
    /^ERROR:/m.test(output) ||
    /errors=[1-9]\d*/.test(output)
  ) {
    return {
      verdict: "invalid_test",
      failureReproduced: false,
      reason: "Test execution contains errors"
    };
  }

  if (exitCode === 0 && /^OK\s*$/m.test(output)) {
    return {
      verdict: "not_reproduced",
      failureReproduced: false,
      reason: "Test passed"
    };
  }

  if (
    exitCode === 1 &&
    /^FAIL:/m.test(output) &&
    /AssertionError/.test(output) &&
    /failures=[1-9]\d*/.test(output)
  ) {
    return {
      verdict: "behavioral_failure",
      failureReproduced: true,
      reason: "Behavioral assertion failed"
    };
  }

  return {
    verdict: "execution_error",
    failureReproduced: false,
    reason: "Unrecognized execution result"
  };
}
