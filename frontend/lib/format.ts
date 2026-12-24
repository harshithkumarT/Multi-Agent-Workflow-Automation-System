// Display helpers shared by the task screens.

export const AGENT_LABELS: Record<string, string> = {
  planner: "Planner",
  researcher: "Researcher",
  reviewer: "Reviewer",
  executor: "Executor",
  approval_gate: "Approval gate",
  sender: "Sender",
  finalize: "Finalize",
};

export function agentLabel(agent: string | null | undefined): string {
  if (!agent) return "System";
  return AGENT_LABELS[agent] ?? agent;
}

const dateTime = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
const time = new Intl.DateTimeFormat(undefined, { timeStyle: "medium" });

export function formatDateTime(iso: string): string {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : dateTime.format(date);
}

export function formatTime(iso: string): string {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : time.format(date);
}

/** The first line of `text`, cut to `limit` characters. */
export function excerpt(text: string, limit = 140): string {
  const flat = text.replace(/\s+/g, " ").trim();
  return flat.length <= limit ? flat : `${flat.slice(0, limit - 1).trimEnd()}…`;
}

export function formatCost(usd: string | number): string {
  const value = typeof usd === "number" ? usd : Number.parseFloat(usd);
  if (!Number.isFinite(value)) return String(usd);
  return `$${value.toFixed(value !== 0 && value < 0.01 ? 4 : 2)}`;
}

export function formatCount(value: number): string {
  return value.toLocaleString();
}
