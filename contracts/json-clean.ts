export function cleanJSON(raw: string): string {
  let text = raw.trim();
  if (text.startsWith("```")) {
    text = text.slice(3);
    if (text.slice(0, 4).toLowerCase() === "json") {
      text = text.slice(4);
    }
    text = text.trim();
  }
  if (text.endsWith("```")) {
    text = text.slice(0, -3).trimEnd();
  }
  return text;
}
