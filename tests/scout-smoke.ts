import { scout } from "../agents/scout";

async function main() {
  const result = await scout(
    "tests/fixtures/scout-checkout.py",
    "Negative quantities must raise ValueError."
  );

  console.log("\nSCOUT AGENT RESULT:\n");
  console.log(JSON.stringify(result, null, 2));
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
