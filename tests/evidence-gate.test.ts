import { describe, it, expect } from "vitest";
import { classifyEvidence } from "../verification/evidence-gate";

describe("Evidence Gate", () => {

  it("recognizes behavioral assertion failure", () => {
    const output = `
FAIL: test_negative_quantity
AssertionError: ValueError not raised
Ran 1 test
FAILED (failures=1)
`;
    expect(
      classifyEvidence(output, 1).verdict
    ).toBe("behavioral_failure");
  });

  it("rejects import errors", () => {
    expect(
      classifyEvidence(
        "ERROR: test_checkout\nImportError: missing module\nRan 1 test\nFAILED (errors=1)",
        1
      ).verdict
    ).toBe("invalid_test");
  });

  it("rejects NameError", () => {
    expect(
      classifyEvidence(
        "ERROR: test_checkout\nNameError: checkout\nRan 1 test\nFAILED (errors=1)",
        1
      ).failureReproduced
    ).toBe(false);
  });

  it("rejects syntax errors", () => {
    expect(
      classifyEvidence(
        "SyntaxError: invalid syntax", 1
      ).verdict
    ).toBe("invalid_test");
  });

  it("rejects zero executed tests", () => {
    expect(
      classifyEvidence("Ran 0 tests\nOK", 0).verdict
    ).toBe("invalid_test");
  });

  it("recognizes a passing test", () => {
    expect(
      classifyEvidence("Ran 1 test\nOK", 0).verdict
    ).toBe("not_reproduced");
  });

  it("rejects unknown execution failures", () => {
    expect(
      classifyEvidence(
        "Ran 1 test\nProcess terminated", 137
      ).verdict
    ).toBe("execution_error");
  });

  it("rejects mixed failures and errors", () => {
    expect(
      classifyEvidence(
        "FAIL: test_a\nAssertionError\nERROR: test_b\nRan 2 tests\nFAILED (failures=1, errors=1)",
        1
      ).verdict
    ).toBe("invalid_test");
  });

});
