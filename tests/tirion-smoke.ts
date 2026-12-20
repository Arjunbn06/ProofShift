import { runTirion } from "../integrations/tirion";

async function main() {

  console.log("Starting Tirion integration test...");

  const result = await runTirion(
    "Without using tools or modifying files, explain why checkout quantities cannot be negative in one sentence."
  );

  console.log("\nTIRION RESPONSE:");
  console.log(result.final_text);

  console.log("\nSESSION ID:");
  console.log(result.session_id);

  console.log("\nMODEL STEPS:");
  console.log(result.model_steps);

  console.log("\nTOOL CALLS:");
  console.log(result.tools.calls);

  if (result.tools.calls !== 0) {
    throw new Error("Unexpected tool usage");
  }

  console.log("\nIntegration test passed.");
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
