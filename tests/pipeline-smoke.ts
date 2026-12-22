import { readFileSync } from "node:fs";
import { scout } from "../agents/scout";
import { redTeam } from "../agents/red-team";

async function main() {

  const requirements =
    "Negative quantities must raise ValueError.";

  const task = await scout(
    "tests/fixtures/scout-checkout.py",
    requirements
  );

  console.log("\nSCOUT OUTPUT:\n");
  console.log(JSON.stringify(task, null, 2));

  if (!task) {
    console.log("No suspected bug. Pipeline stopped.");
    return;
  }

  const plan = await redTeam(task, requirements, readFileSync("tests/fixtures/scout-checkout.py", "utf8"));

  console.log("\nRED TEAM OUTPUT:\n");
  console.log(JSON.stringify(plan, null, 2));
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
