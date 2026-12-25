// Display helpers shared by the task screens.

export const AGENT_LABELS: Record<string, string> = {
  planner: "Planner",
  clarify_gate: "Question",
  researcher: "Researcher",
  reviewer: "Reviewer",
  executor: "Executor",
  approval_gate: "Approval",
  sender: "Sender",
  finalize: "Finalize",
};

export function agentLabel(agent: string | null | undefined): string {
  if (!agent) return "System";
  return AGENT_LABELS[agent] ?? agent;
}

const dateTime = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
const dateOnly = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" });
const time = new Intl.DateTimeFormat(undefined, { timeStyle: "medium" });

export function formatDateTime(iso: string): string {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : dateTime.format(date);
}

export function formatTime(iso: string): string {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : time.format(date);
}

const relative = new Intl.RelativeTimeFormat(undefined, { numeric: "auto", style: "short" });
const MINUTE = 60;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;

/** "5 min. ago", "yesterday"; the plain date once it is over a week old. */
export function formatRelative(iso: string): string {
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return iso;
  // A server clock slightly ahead of this one must not read as the future.
  const seconds = Math.max(0, (Date.now() - then) / 1000);
  if (seconds < MINUTE) return "just now";
  if (seconds < HOUR) return relative.format(-Math.floor(seconds / MINUTE), "minute");
  if (seconds < DAY) return relative.format(-Math.floor(seconds / HOUR), "hour");
  if (seconds < 7 * DAY) return relative.format(-Math.floor(seconds / DAY), "day");
  return dateOnly.format(then);
}

/** `text` on one line, cut to at most `limit` characters, between words if it can be. */
export function excerpt(text: string, limit = 140): string {
  const flat = text.replace(/\s+/g, " ").trim();
  if (flat.length <= limit) return flat;
  const cut = flat.slice(0, limit - 1);
  const space = cut.lastIndexOf(" ");
  return `${(space > limit / 2 ? cut.slice(0, space) : cut).trimEnd()}…`;
}

export function formatCost(usd: string | number): string {
  const value = typeof usd === "number" ? usd : Number.parseFloat(usd);
  if (!Number.isFinite(value)) return String(usd);
  return `$${value.toFixed(value !== 0 && value < 0.01 ? 4 : 2)}`;
}

export function formatCount(value: number): string {
  return value.toLocaleString();
}

export function plural(count: number, word: string): string {
  return `${formatCount(count)} ${word}${count === 1 ? "" : "s"}`;
}

/** "240 ms", "12.4 s", "2 min 5 s". */
export function formatDuration(ms: number): string {
  if (ms < 1000) return `${Math.round(ms)} ms`;
  // Rounded first, so 59.96 s becomes "1 min 0 s" and never "60.0 s".
  if (Math.round(ms / 100) < 600) return `${(ms / 1000).toFixed(1)} s`;
  const seconds = Math.round(ms / 1000);
  return `${Math.floor(seconds / 60)} min ${seconds % 60} s`;
}
