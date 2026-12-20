import { execFile } from "node:child_process";
import { promisify } from "node:util";

const execute = promisify(execFile);

export interface TirionResult {
  session_id: string;
  outcome: {
    status: string;
  };
  exit_code: number;
  final_text: string;
  model_steps: number;
  tools: {
    calls: number;
    successes: number;
    errors: number;
    denials: number;
  };
}

export async function runTirion(
  prompt: string,
  workspace: string = process.cwd()
): Promise<TirionResult> {

  const { stdout } = await execute(
    "tirion",
    [
      "--mode", "ask",
      "--prompt-permission-mode", "fail-on-ask",
      "--max-model-requests", "3",
      "--timeout", "180",
      "--format", "result-json",
      "--prompt", prompt
    ],
    {
      cwd: workspace,
      env: {
        ...process.env,
        TIRION_BUILD_PROVIDER_PROFILE: "ollama",
        TIRION_BUILD_BASE_MODEL: "qwen2.5-coder:3b"
      },
      timeout: 210000,
      maxBuffer: 10 * 1024 * 1024
    }
  );

  const result = JSON.parse(stdout) as TirionResult;

  if (
    result.exit_code !== 0 ||
    result.outcome?.status !== "completed" ||
    typeof result.final_text !== "string" ||
    typeof result.session_id !== "string" ||
    result.model_steps < 1
  ) {
    throw new Error("Tirion execution failed");
  }

  return result;
}
