// Safe readers for event and approval payloads. A field may be missing (older tasks) or
// model-written, so nothing is assumed about its type.

export type Payload = Record<string, unknown>;

export function str(value: unknown): string | null {
  return typeof value === "string" && value.trim() !== "" ? value : null;
}

export function num(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

export function strings(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => str(item) !== null) : [];
}

export interface Concern {
  source: string | null;
  text: string;
}

/** What the agents were unsure about, from a send approval's payload. */
export function concernsOf(payload: Payload): Concern[] {
  if (!Array.isArray(payload.concerns)) return [];
  return payload.concerns.flatMap((item: unknown) => {
    if (typeof item !== "object" || item === null) return [];
    const { source, text } = item as Payload;
    const words = str(text);
    return words === null ? [] : [{ source: str(source), text: words }];
  });
}

/** The URL if it is a plain web address; null for anything else (javascript:, data:). */
export function webUrl(value: string): URL | null {
  try {
    const url = new URL(value);
    return url.protocol === "http:" || url.protocol === "https:" ? url : null;
  } catch {
    return null;
  }
}
