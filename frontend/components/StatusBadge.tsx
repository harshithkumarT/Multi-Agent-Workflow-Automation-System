import type { TaskStatus } from "@/lib/types";

const STYLES: Record<TaskStatus, { label: string; className: string }> = {
  queued: { label: "Queued", className: "border-slate-300 bg-slate-100 text-slate-800" },
  running: { label: "Running", className: "border-blue-300 bg-blue-50 text-blue-900" },
  awaiting_approval: {
    label: "Awaiting approval",
    className: "border-amber-300 bg-amber-50 text-amber-900",
  },
  completed: { label: "Completed", className: "border-green-300 bg-green-50 text-green-900" },
  rejected: { label: "Rejected", className: "border-slate-400 bg-white text-slate-800" },
  failed: { label: "Failed", className: "border-red-300 bg-red-50 text-red-900" },
  cancelled: { label: "Cancelled", className: "border-slate-300 bg-white text-slate-700" },
};

export function statusLabel(status: TaskStatus): string {
  return STYLES[status]?.label ?? status;
}

/** The task status as text; colour only reinforces it. */
export default function StatusBadge({ status }: { status: TaskStatus }) {
  const style = STYLES[status] ?? { label: status, className: "border-slate-300 bg-white text-slate-800" };
  return (
    <span
      className={`inline-flex items-center whitespace-nowrap rounded-full border px-2.5 py-0.5 text-xs font-semibold ${style.className}`}
    >
      <span className="sr-only">Status: </span>
      {style.label}
    </span>
  );
}
