import { describe, it, expect } from "vitest";
import { redTeam } from "../agents/red-team";
import type { BugTask } from "../contracts/types";

const task: BugTask = {
  taskId: "PS-001",
  filePath: "tests/fixtures/scout-checkout.py",
  suspectedBug: "Negative quantities accepted",
  reasoning: "No quantity validation",
  severity: "high",
  status: "pending"
};

const requirements =
  "Negative quantities must raise ValueError.";

const validPlan = {
  testName: "test_negative_quantity",
  input: "checkout(100, -2)",
  expectedBehavior: "Raises ValueError",
  predictedActualBehavior: "Returns -200",
  assertion: "Expect ValueError"
};

describe("Red Team Agent", () => {

  it("generates a valid test plan", async () => {
    const mockLLM = async () =>
      JSON.stringify(validPlan);

    const result = await redTeam(
      task, requirements, "def checkout(): pass", mockLLM
    );

    expect(result.taskId).toBe("PS-001");
    expect(result.testName)
      .toBe("test_negative_quantity");
    expect(result.expectedBehavior)
      .toBe("Raises ValueError");
  });

  it("rejects incomplete test plans", async () => {
    const mockLLM = async () =>
      JSON.stringify({ testName: "test_bug" });

    await expect(
      redTeam(task, requirements, "def checkout(): pass", mockLLM)
    ).rejects.toThrow();
  });

  it("rejects malformed JSON", async () => {
    const mockLLM = async () => "invalid JSON";

    await expect(
      redTeam(task, requirements, "def checkout(): pass", mockLLM)
    ).rejects.toThrow();
  });

  it("rejects empty assertions", async () => {
    const mockLLM = async () =>
      JSON.stringify({
        ...validPlan,
        assertion: ""
      });

    await expect(
      redTeam(task, requirements, "def checkout(): pass", mockLLM)
    ).rejects.toThrow();
  });
});

it('recovers malformed plans, preserving structured values and zero',async()=>{
  let calls=0
  const llm=async()=>++calls===1?'bad':JSON.stringify({...validPlan,input:[12,0],expectedBehavior:0,predictedActualBehavior:{result:1}})
  const plan=await redTeam(task,requirements,'source',llm)
  expect(calls).toBe(2)
  expect(plan.input).toBe('[12,0]')
  expect(plan.expectedBehavior).toBe('0')
  expect(plan.predictedActualBehavior).toBe('{"result":1}')
})
it('caps malformed plan attempts at three',async()=>{
  let calls=0
  await expect(redTeam(task,requirements,'source',async()=>{calls++;return JSON.stringify({...validPlan,expectedBehavior:null})})).rejects.toThrow()
  expect(calls).toBe(3)
})
