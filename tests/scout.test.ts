import { describe, it, expect } from "vitest";
import { scout } from "../agents/scout";

const file = "tests/fixtures/scout-checkout.py";
const requirements = "Negative quantities must raise ValueError.";

describe("Scout Agent", () => {

  it("generates a valid bug task", async () => {
    const mockLLM = async () => JSON.stringify({
      found: true,
      suspectedBug: "Missing quantity validation",
      reasoning: "Negative quantities are accepted",
      severity: "high"
    });

    const result = await scout(
      file, requirements, mockLLM
    );

    expect(result?.status).toBe("pending");
    expect(result?.filePath).toBe(file);
    expect(result?.severity).toBe("high");
  });

  it("allows no bug to be found", async () => {
    const mockLLM = async () => '{"found": false}';

    expect(await scout(
      file, requirements, mockLLM
    )).toBeNull();
  });

  it("rejects malformed model output", async () => {
    const mockLLM = async () => "invalid JSON";

    await expect(
      scout(file, requirements, mockLLM)
    ).rejects.toThrow();
  });

  it("generates stable task identifiers", async () => {
    const mockLLM = async () => JSON.stringify({
      found: true,
      suspectedBug: "Missing validation",
      reasoning: "Negative quantity accepted",
      severity: "high"
    });

    const first = await scout(
      file, requirements, mockLLM
    );

    const second = await scout(
      file, requirements, mockLLM
    );

    expect(first?.taskId).toBe(second?.taskId);
  });
});
