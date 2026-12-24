import { agentLabel, formatTime } from "@/lib/format";
import type { TaskEvent } from "@/lib/types";

const DECISIONS: Record<string, string> = {
  approved: "approved",
  rejected: "rejected",
  changes_requested: "changes requested",
};

const OUTCOMES: Record<string, string> = {
  completed: "email sent",
  rejected: "nothing sent",
};

function str(value: unknown): string | null {
  return typeof value === "string" && value !== "" ? value : null;
}

function num(value: unknown): number | null {
  return typeof value === "number" ? value : null;
}

function plural(count: number, word: string): string {
  return `${count} ${word}${count === 1 ? "" : "s"}`;
}

interface Row {
  label: string;
  /** Model- or web-written text, shown as plain text. */
  detail?: string;
  detailLabel?: string;
}

function completedLabel(agent: string | null, payload: Record<string, unknown>): string {
  const name = agentLabel(agent);
  switch (agent) {
    case "planner": {
      const steps = num(payload.steps);
      return steps === null ? `${name} finished the plan` : `${name} made a plan of ${plural(steps, "step")}`;
    }
    case "researcher": {
      const calls = num(payload.tool_calls) ?? 0;
      const failed = num(payload.failed) ?? 0;
      const sources = num(payload.sources) ?? 0;
      return `${name} finished: ${plural(calls, "tool call")}, ${failed} failed, ${plural(sources, "source")}`;
    }
    case "reviewer":
      return `${name} finished: ${payload.verdict === "approve" ? "approved the findings" : "asked for revisions"}`;
    case "executor":
      return `${name} drafted the report and email`;
    case "sender":
      return payload.skipped === "cancelled"
        ? `${name} skipped sending: the task was cancelled`
        : `${name} sent the email`;
    case "finalize": {
      const outcome = str(payload.outcome);
      return `${name} finished${outcome ? `: ${OUTCOMES[outcome] ?? outcome}` : ""}`;
    }
    default:
      return `${name} finished`;
  }
}

export function describeEvent(event: TaskEvent): Row {
  const { payload, agent } = event;
  switch (event.type) {
    case "task.created":
      return { label: "Task submitted" };
    case "task.started":
      return { label: "Work started" };
    case "agent.started": {
      const pass = num(payload.pass);
      const suffix = agent === "researcher" && pass !== null && pass > 1 ? ` (pass ${pass})` : "";
      return { label: `${agentLabel(agent)} started${suffix}` };
    }
    case "agent.completed": {
      const subject = agent === "executor" ? str(payload.email_subject) : null;
      return {
        label: completedLabel(agent, payload),
        detail: subject ?? undefined,
        detailLabel: subject ? "Subject" : undefined,
      };
    }
    case "tool.called":
      // `arguments` is a string, possibly cut short, so it may not be valid JSON.
      return {
        label: `Called ${str(payload.name) ?? "a tool"}`,
        detail: str(payload.arguments) ?? undefined,
        detailLabel: "Arguments",
      };
    case "tool.result":
      return {
        label: `${str(payload.name) ?? "Tool"} returned`,
        detail: str(payload.result) ?? undefined,
        detailLabel: "Result",
      };
    case "review.verdict": {
      const approved = payload.verdict === "approve";
      let label = approved ? "Review: findings approved" : "Review: revisions requested";
      if (payload.forced === true) label += " (revision limit reached, continuing to the draft)";
      return { label, detail: str(payload.feedback) ?? undefined, detailLabel: "Feedback" };
    }
    case "approval.requested":
      return { label: "Waiting for your approval" };
    case "approval.decided": {
      const decision = str(payload.decision);
      return { label: `Decision recorded: ${decision ? (DECISIONS[decision] ?? decision) : "unknown"}` };
    }
    case "approval.reopened":
      return { label: "The decision could not be processed, so the approval was reopened" };
    case "side_effect.done":
      return { label: payload.kind === "send_email" ? "Email delivered to the mail server" : "Side effect completed" };
    case "task.completed":
      return { label: "Task completed" };
    case "task.rejected":
      return { label: "Task ended without sending the email" };
    case "task.cancelled":
      return { label: "Task cancelled" };
    case "task.failed":
      return { label: "Task failed", detail: str(payload.error) ?? undefined, detailLabel: "Error" };
    default:
      return { label: event.type };
  }
}

export default function TaskTimeline({ events }: { events: TaskEvent[] }) {
  if (events.length === 0) {
    return <p className="text-sm text-slate-600">No activity yet.</p>;
  }
  return (
    <ol className="divide-y divide-slate-100">
      {events.map((event) => {
        const row = describeEvent(event);
        return (
          <li key={event.id} className="grid grid-cols-[6.5rem_1fr] gap-3 py-2 text-sm sm:grid-cols-[6.5rem_8rem_1fr]">
            <time dateTime={event.created_at} className="tabular-nums text-slate-600">
              {formatTime(event.created_at)}
            </time>
            <span className="hidden font-medium text-slate-700 sm:block">{agentLabel(event.agent)}</span>
            <div className="min-w-0">
              <p className="text-slate-900">
                <span className="font-medium text-slate-700 sm:hidden">{agentLabel(event.agent)}: </span>
                {row.label}
              </p>
              {row.detail && (
                <details className="mt-1">
                  <summary className="cursor-pointer text-slate-600">{row.detailLabel ?? "Details"}</summary>
                  <pre className="mt-1 whitespace-pre-wrap break-all rounded bg-slate-50 p-2 font-mono text-xs text-slate-800">
                    {row.detail}
                  </pre>
                </details>
              )}
            </div>
          </li>
        );
      })}
    </ol>
  );
}
