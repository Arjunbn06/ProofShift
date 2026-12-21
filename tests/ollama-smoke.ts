import { askLLM } from "../integrations/ollama";

async function main() {
  const result = await askLLM(
    "You are a software testing engineer. Be concise.",
    "Identify the logical bug in this Python function: def checkout(price, quantity): return price * quantity. Negative quantities are prohibited."
  );

  console.log("\nLLM RESPONSE:\n");
  console.log(JSON.stringify(result));
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
