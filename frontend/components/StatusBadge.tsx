import type { TaskStatus } from "@/lib/types";

// Told apart by wording, glyph and weight. Only "awaiting approval" is filled: it is the
// one status that needs the reader. Red is kept for failure.
const QUIET = "text-muted";

const STYLES: Record<TaskStatus, { label: string; glyph: string; className: string }> = {
  queued: { label: "Queued", glyph: "○", className: QUIET },
  running: { label: "Running", glyph: "●", className: "font-medium text-accent" },
  awaiting_approval: {
    label: "Awaiting approval",
    glyph: "",
    className: "rounded-md bg-accent px-2 py-0.5 font-medium text-on-accent",
  },
  completed: { label: "Completed", glyph: "✓", className: "text-ink" },
  rejected: { label: "Rejected", glyph: "–", className: QUIET },
  failed: { label: "Failed", glyph: "✕", className: "font-medium text-bad" },
  cancelled: { label: "Cancelled", glyph: "–", className: QUIET },
};

/** The task status as text; the glyph and weight only reinforce it. */
export default function StatusBadge({
  status,
  needsAnswer = false,
}: {
  status: TaskStatus;
  /** The pending approval is a question from the agents, not a draft to approve. */
  needsAnswer?: boolean;
}) {
  const style = STYLES[status] ?? { label: status, glyph: "", className: QUIET };
  return (
    <span className={`inline-flex items-center text-sm whitespace-nowrap ${style.className}`}>
      {style.glyph && (
        <span aria-hidden="true" className="mr-1.5 w-3 text-center text-xs">
          {style.glyph}
        </span>
      )}
      <span className="sr-only">Status: </span>
      {needsAnswer && status === "awaiting_approval" ? "Needs your answer" : style.label}
    </span>
  );
}
