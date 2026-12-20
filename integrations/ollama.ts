type Message = {
  role: "system" | "user" | "assistant";
  content: string;
};

type OllamaResponse = {
  message: {
    content: string;
  };
  done_reason?: string;
};

export async function askLLM(
  systemPrompt: string,
  userPrompt: string
): Promise<string> {

  const expectsJSON = /return only JSON/i.test(systemPrompt);

  const messages: Message[] = [
    {
      role: "system",
      content: systemPrompt + "\nBe concise."
    },
    {
      role: "user",
      content: userPrompt
    }
  ];

  const response = await fetch(
    "http://localhost:11434/api/chat",
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json"
      },
      body: JSON.stringify({
        model: "qwen2.5-coder:3b",
        messages,
        stream: false,
        ...(expectsJSON ? { format: "json" } : {}),
        options: {
          temperature: 0.1,
          num_ctx: 8192,
          num_predict: 1024
        }
      }),
      signal: AbortSignal.timeout(180000)
    }
  );

  if (!response.ok) {
    throw new Error(`Ollama error: ${response.status}`);
  }

  const data = await response.json() as OllamaResponse;

  if (data.done_reason === "length") {
    throw new Error("Model output truncated");
  }

  if (!data.message?.content?.trim()) {
    throw new Error("Empty model response");
  }

  return data.message.content;
}
