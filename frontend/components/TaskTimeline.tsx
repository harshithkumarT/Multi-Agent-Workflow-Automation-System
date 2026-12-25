"use client";

import { useEffect, useMemo, useState } from "react";
import { formatCost, formatCount, formatDuration, formatTime, agentLabel, plural } from "@/lib/format";
import { webUrl } from "@/lib/payload";
import {
  buildTrace,
  toolLabel,
  type AgentStep,
  type EventRow,
  type Handoff,
  type StepItem,
  type StepState,
  type ToolCall,
} from "@/lib/trace";
import type { TaskEvent } from "@/lib/types";
import PlanList from "./PlanList";

// Everything the agents and the web wrote is rendered as plain text, never as markup.

function Time({ iso }: { iso: string }) {
  return (
    <time dateTime={iso} className="tabular-nums">
      {formatTime(iso)}
    </time>
  );
}

/** How long a running step has taken, updated each second. */
function Elapsed({ since }: { since: string }) {
  const [now, setNow] = useState<number | null>(null);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const ms = now === null ? NaN : now - new Date(since).getTime();
  // A server clock ahead of this one must not show a negative time.
  return ms >= 1000 ? <span>{formatDuration(Math.floor(ms / 1000) * 1000)}</span> : null;
}

function Raw({ label, text }: { label: string; text: string }) {
  return (
    <div className="mt-2">
      <p className="text-muted">{label}</p>
      <pre className="mt-1 max-h-72 overflow-y-auto rounded-lg bg-subtle p-3 font-mono text-[0.8125rem] leading-relaxed whitespace-pre-wrap [overflow-wrap:anywhere]">
        {text}
      </pre>
    </div>
  );
}

function WebLink({ url, children }: { url: URL; children: React.ReactNode }) {
  return (
    <a href={url.href} target="_blank" rel="noopener noreferrer" className="link">
      {children}
      <span className="sr-only"> (opens in a new tab)</span>
    </a>
  );
}

const CALL_STATE: Record<ToolCall["state"], string> = {
  running: "Running",
  ok: "OK",
  failed: "Failed",
  unfinished: "No result",
};

function ToolRow({ call }: { call: ToolCall }) {
  const sources = call.sources.flatMap((source) => webUrl(source) ?? []);
  // A page read is already named by its address, so that address is not listed again.
  const page = call.target === null ? null : webUrl(call.target);
  const others = sources.filter((url) => url.href !== page?.href);
  return (
    <div className="rounded-lg border border-line px-3 py-2.5 sm:px-4">
      <div className="flex flex-wrap items-baseline justify-between gap-x-4">
        <p className="min-w-0 flex-1 basis-64 [overflow-wrap:anywhere]">
          <span className="mr-2 whitespace-nowrap text-muted">{toolLabel(call.name)}</span>
          {page && call.state !== "running" && !call.target?.endsWith("…") ? (
            <WebLink url={page}>{call.target}</WebLink>
          ) : (
            call.target
          )}
        </p>
        <p className="shrink-0 text-sm text-muted tabular-nums">
          <span className={call.state === "failed" ? "font-medium text-bad" : undefined}>
            {CALL_STATE[call.state]}
          </span>
          {call.reused && ", reused"}
          {call.durationMs !== null && (
            <span className="ml-3">{formatDuration(call.durationMs)}</span>
          )}
        </p>
      </div>
      {others.length > 0 && (
        <ul aria-label="Sources" className="mt-1.5 space-y-0.5 text-sm">
          {others.map((url) => (
            <li key={url.href} title={url.href} className="truncate text-muted">
              <WebLink url={url}>
                {url.host}
                {url.pathname === "/" ? "" : url.pathname}
              </WebLink>
            </li>
          ))}
        </ul>
      )}
      {(call.rawArguments || call.rawResult) && (
        <details className="mt-0.5 text-sm">
          <summary className="w-fit py-1 text-muted transition-colors duration-150 hover:text-ink">
            Raw call
          </summary>
          {call.rawArguments && <Raw label="Arguments" text={call.rawArguments} />}
          {call.rawResult && <Raw label="Result" text={call.rawResult} />}
        </details>
      )}
    </div>
  );
}

function Labelled({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div>
      <h4 className="section-label">{label}</h4>
      <div className="mt-1 max-w-[68ch] break-words whitespace-pre-wrap">{children}</div>
    </div>
  );
}

function ItemView({ item }: { item: StepItem }) {
  switch (item.type) {
    case "recalled":
      if (item.count === 0) return <p className="text-muted">No earlier tasks to draw on</p>;
      return (
        <div>
          <h4 className="section-label">Remembered from {plural(item.count, "earlier task")}</h4>
          <ul className="mt-1.5 max-w-[68ch] space-y-2">
            {item.items.map((memory, index) => (
              <li key={index} className="border-l border-control pl-3 break-words">
                {memory}
              </li>
            ))}
          </ul>
        </div>
      );
    case "plan":
      return (
        <div className="space-y-4">
          <PlanList plan={item.steps} assumptions={item.assumptions} />
          {item.question && <Labelled label="Question for you">{item.question}</Labelled>}
        </div>
      );
    case "note":
      return <Labelled label="Note">{item.text}</Labelled>;
    case "tool":
      return <ToolRow call={item.call} />;
    case "findings":
      return <Labelled label="Findings (start)">{item.text}</Labelled>;
    case "review":
      return (
        <div className="space-y-4">
          <p>
            {item.approved ? "Verdict: approved" : "Verdict: revisions needed"}
            {item.confidence && `, ${item.confidence} confidence`}
            {item.forced && ". The revision limit was reached, so the work went on to the draft."}
          </p>
          {item.feedback && <Labelled label="Feedback">{item.feedback}</Labelled>}
        </div>
      );
    case "draft":
      return (
        <div className="space-y-4">
          {item.subject && <Labelled label="Email subject">{item.subject}</Labelled>}
          {item.openQuestions !== null && item.openQuestions > 0 && (
            <p>{plural(item.openQuestions, "open question")} the findings could not settle</p>
          )}
        </div>
      );
    case "saved":
      return (
        <p>
          Saved a summary of this task to memory
          {item.chars !== null && ` (${plural(item.chars, "character")})`}
        </p>
      );
    case "line":
      return <p>{item.text}</p>;
  }
}

const STEP_STATE: Record<StepState, { label: string; className: string } | null> = {
  running: { label: "Running", className: "text-accent" },
  failed: { label: "Failed", className: "font-medium text-bad" },
  interrupted: { label: "Interrupted", className: "" },
  stopped: { label: "Stopped", className: "" },
  done: null,
};

function StepRow({
  step,
  open,
  onToggle,
}: {
  step: AgentStep;
  open: boolean;
  onToggle(open: boolean): void;
}) {
  const panelId = `trace-step-${step.id}`;
  const state = STEP_STATE[step.state];
  const tokens =
    step.inputTokens === null && step.outputTokens === null
      ? null
      : (step.inputTokens ?? 0) + (step.outputTokens ?? 0);
  const expandable = step.items.length > 0 || step.model !== null;

  const heading = (
    <>
      <span className="block">
        <span className="font-medium">{agentLabel(step.agent)}</span>
        {step.qualifier && <span className="ml-2 text-sm text-muted">{step.qualifier}</span>}
      </span>
      <span className="block text-muted [overflow-wrap:anywhere]">{step.outcome}</span>
    </>
  );

  return (
    <>
      <div className="relative -mx-2 flex flex-wrap items-baseline justify-between gap-x-6 rounded-lg px-2 py-1 transition-colors duration-150 has-[button:hover]:bg-subtle">
        <h3 className="min-w-0 flex-1 basis-64 font-normal">
          {expandable ? (
            <button
              type="button"
              aria-expanded={open}
              aria-controls={panelId}
              onClick={() => onToggle(!open)}
              className="flex w-full cursor-pointer items-baseline gap-2 text-left after:absolute after:inset-0"
            >
              <span
                aria-hidden="true"
                className={`w-2.5 shrink-0 text-center text-[0.625rem] text-muted transition-transform duration-150 ${open ? "rotate-90" : ""}`}
              >
                ▶
              </span>
              <span className="min-w-0">{heading}</span>
            </button>
          ) : (
            <span className="block pl-[1.125rem]">{heading}</span>
          )}
        </h3>
        <p className="flex flex-wrap gap-x-4 pl-[1.125rem] text-sm text-muted tabular-nums sm:pl-0">
          {state && <span className={state.className}>{state.label}</span>}
          {step.state === "running" && <Elapsed since={step.startedAt} />}
          {step.durationMs !== null && <span>{formatDuration(step.durationMs)}</span>}
          {tokens !== null && <span>{plural(tokens, "token")}</span>}
          {step.costUsd !== null && <span>{formatCost(step.costUsd)}</span>}
          <Time iso={step.startedAt} />
        </p>
      </div>
      {expandable && (
        // Moving into an open step keeps it open when the agent finishes.
        <div
          id={panelId}
          hidden={!open}
          onFocus={() => onToggle(true)}
          className="mt-2 space-y-4 pb-2 sm:pl-[1.125rem]"
        >
          {step.items.map((item) => (
            <ItemView key={item.id} item={item} />
          ))}
          {step.model && (
            <p className="text-sm text-muted tabular-nums [overflow-wrap:anywhere]">
              {step.model}
              {tokens !== null &&
                `: ${formatCount(step.inputTokens ?? 0)} tokens in, ${formatCount(step.outputTokens ?? 0)} out`}
            </p>
          )}
        </div>
      )}
    </>
  );
}

function handoffTitle(row: Handoff): string {
  if (row.about === "clarification") return "Asked you a question";
  const waiting = row.decision === null && !row.closed;
  const concerns = row.concerns > 0 ? ` (${plural(row.concerns, "concern")})` : "";
  return `${waiting ? "Waiting for" : "Asked for"} your approval${concerns}`;
}

function decisionText({ about, decision }: Handoff): string {
  if (decision?.answer) return "You answered";
  const clarification = about === "clarification";
  switch (decision?.decision) {
    case "approved":
      return clarification ? "You let the agents continue without an answer" : "You approved the email";
    case "rejected":
      return clarification ? "You stopped the task" : "You rejected the email";
    case "changes_requested":
      return "You asked for changes";
    default:
      return "Decision recorded";
  }
}

function HandoffRow({ row }: { row: Handoff }) {
  const waiting = row.decision === null && !row.closed;
  return (
    <div
      className={`rounded-[0.625rem] border px-4 py-3 sm:px-5 sm:py-4 ${waiting ? "border-accent" : "border-control"}`}
    >
      <div className="flex flex-wrap items-baseline justify-between gap-x-6">
        <h3 className={`font-semibold ${waiting ? "text-accent" : ""}`}>{handoffTitle(row)}</h3>
        <p className="text-sm text-muted">
          <Time iso={row.at} />
        </p>
      </div>
      {row.question && (
        <p className="mt-1 max-w-[68ch] break-words whitespace-pre-wrap">{row.question}</p>
      )}
      {row.reopened && (
        <p className="mt-1 text-muted">Your last decision could not be processed. Please decide again.</p>
      )}
      {row.decision && (
        <div className="mt-3 border-t border-line pt-3">
          <div className="flex flex-wrap items-baseline justify-between gap-x-6">
            <p className="font-medium">{decisionText(row)}</p>
            <p className="text-sm text-muted">
              <Time iso={row.decision.at} />
            </p>
          </div>
          {row.decision.answer && (
            <p className="mt-1 max-w-[68ch] break-words whitespace-pre-wrap">{row.decision.answer}</p>
          )}
        </div>
      )}
      {row.closed && <p className="mt-1 text-muted">The task ended before you decided.</p>}
    </div>
  );
}

function EventLine({ row }: { row: EventRow }) {
  return (
    <div className="py-1 pl-[1.125rem]">
      <div className="flex flex-wrap items-baseline justify-between gap-x-6">
        <p className={row.bad ? "font-medium text-bad" : undefined}>{row.label}</p>
        <p className="text-sm text-muted">
          <Time iso={row.at} />
        </p>
      </div>
      {row.detail && <p className="max-w-[68ch] break-words whitespace-pre-wrap">{row.detail}</p>}
    </div>
  );
}

/** The run trace: what each agent did, in order, and where it handed off to the human. */
export default function TaskTimeline({ events }: { events: TaskEvent[] }) {
  const rows = useMemo(() => buildTrace(events), [events]);
  // Steps the reader opened or closed; the others follow their state.
  const [choices, setChoices] = useState<Record<number, boolean>>({});

  if (rows.length === 0) {
    return <p className="text-muted">No activity yet.</p>;
  }
  return (
    <ol className="ml-1 border-l border-line text-[0.9375rem]">
      {rows.map((row) => {
        const live = row.kind === "step" && row.state === "running";
        return (
          <li key={row.id} className="event-in relative pb-4 pl-5 last:pb-0 sm:pl-6">
            <span
              aria-hidden="true"
              className={`absolute top-3 -left-[4.5px] size-2 rounded-full ring-4 ring-canvas ${live ? "animate-pulse bg-accent" : "bg-control"}`}
            />
            {row.kind === "step" ? (
              <StepRow
                step={row}
                open={choices[row.id] ?? (live || row.problem)}
                onToggle={(open) =>
                  setChoices((current) =>
                    current[row.id] === open ? current : { ...current, [row.id]: open },
                  )
                }
              />
            ) : row.kind === "handoff" ? (
              <HandoffRow row={row} />
            ) : (
              <EventLine row={row} />
            )}
          </li>
        );
      })}
    </ol>
  );
}
