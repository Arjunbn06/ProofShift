type Message = {
  role: "system" | "user" | "assistant";
  content: string;
};

type OllamaResponse = {
  message: {
    content: string;
  };
};

export async function askLLM(
  systemPrompt: string,
  userPrompt: string
): Promise<string> {

  const messages: Message[] = [
    { role: "system", content: systemPrompt },
    { role: "user", content: userPrompt }
  ];

  const response = await fetch(
    "http://localhost:11434/api/chat",
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json"
      },
      body: JSON.stringify({
        model: "qwen2.5:3b",
        messages,
        stream: false,
        options: {
          temperature: 0.1
        }
      }),
      signal: AbortSignal.timeout(180000)
    }
  );

  if (!response.ok) {
    throw new Error(`Ollama error: ${response.status}`);
  }

  const data = await response.json() as OllamaResponse;

  return data.message.content;
}
