// Turns a task's flat event log into the trace the task page shows: one step per agent
// run, each tool call joined to its result, and each hand-off joined to its decision.
// Pure, so it is tested without a browser (trace.test.ts, run by `npm test`).

import { agentLabel, plural } from "./format.ts";
import { num, str, strings, type Payload } from "./payload.ts";
import type { TaskEvent } from "./types.ts";

/** interrupted: the run stopped without finishing and the agent was started again.
 * stopped: the task was cancelled while the agent was working. */
export type StepState = "running" | "done" | "failed" | "interrupted" | "stopped";

export interface ToolCall {
  callId: string | null;
  name: string;
  /** The search query or page address, read out of the arguments. */
  target: string | null;
  /** unfinished: the step ended before a result arrived. */
  state: "running" | "ok" | "failed" | "unfinished";
  /** The result of an identical earlier call was used. */
  reused: boolean;
  durationMs: number | null;
  sources: string[];
  rawArguments: string | null;
  rawResult: string | null;
}

export type StepItem = { id: number } & (
  | { type: "recalled"; count: number; items: string[] }
  | { type: "plan"; steps: string[]; assumptions: string[]; question: string | null }
  | { type: "note"; text: string }
  | { type: "tool"; call: ToolCall }
  | { type: "findings"; text: string }
  | {
      type: "review";
      approved: boolean;
      forced: boolean;
      confidence: string | null;
      feedback: string | null;
    }
  | { type: "draft"; subject: string | null; openQuestions: number | null }
  | { type: "saved"; chars: number | null }
  | { type: "line"; text: string }
);

export interface AgentStep {
  kind: "step";
  /** The id of the event that opened the step. */
  id: number;
  agent: string;
  /** Why the agent ran again: "Pass 2, after review". */
  qualifier: string | null;
  state: StepState;
  outcome: string;
  startedAt: string;
  durationMs: number | null;
  inputTokens: number | null;
  outputTokens: number | null;
  costUsd: string | null;
  model: string | null;
  /** Something in the step went wrong, so it starts open. */
  problem: boolean;
  items: StepItem[];
}

export interface HandoffDecision {
  decision: string;
  answer: string | null;
  at: string;
}

export interface Handoff {
  kind: "handoff";
  id: number;
  approvalId: string | null;
  about: "clarification" | "send_email";
  question: string | null;
  concerns: number;
  at: string;
  decision: HandoffDecision | null;
  /** The last decision could not be processed, so the human is being asked again. */
  reopened: boolean;
  /** The task ended before anyone decided. */
  closed: boolean;
}

export interface EventRow {
  kind: "event";
  id: number;
  label: string;
  detail: string | null;
  bad: boolean;
  at: string;
}

export type TraceRow = AgentStep | Handoff | EventRow;

// Event text is cut to this many characters by the backend, without a mark.
const EVENT_TEXT_CHARS = 500;
const TOOL_ERROR_PREFIX = "TOOL_ERROR:";

const RUNNING_TEXT: Record<string, string> = {
  planner: "Planning the work",
  researcher: "Researching",
  reviewer: "Checking the findings",
  executor: "Drafting the report and email",
  sender: "Sending the email",
  finalize: "Finishing up",
};

const TASK_ROWS: Record<string, string> = {
  "task.created": "Task submitted",
  "task.started": "Work started",
  "task.completed": "Task completed",
  "task.rejected": "Task ended without sending the email",
  "task.cancelled": "Task cancelled",
  "task.failed": "Task failed",
};

const TOOL_VERBS: Record<string, [running: string, noun: string]> = {
  web_search: ["Searching for", "Web search"],
  fetch_page: ["Reading", "Read page"],
};

export function toolLabel(name: string): string {
  return TOOL_VERBS[name]?.[1] ?? name;
}

/** Marks text the backend cut at its limit, so it does not read as a finished sentence. */
function cutMark(text: string | null): string | null {
  return text !== null && text.length >= EVENT_TEXT_CHARS ? `${text.trimEnd()}…` : text;
}

function unescapeJson(body: string): string {
  // The cut can fall inside an escape ("\u00e"), so drop characters until it parses.
  for (let drop = 0; drop <= 6 && drop <= body.length; drop += 1) {
    try {
      const text = JSON.parse(`"${body.slice(0, body.length - drop)}"`) as string;
      return text.replace(/[\uD800-\uDBFF]$/, "");
    } catch {
      // Try again with one character fewer.
    }
  }
  return body;
}

/** The query or URL in a tool call's `arguments`, which may be JSON cut short. */
export function readableArgument(raw: string | null): string | null {
  if (raw === null) return null;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== "object" || parsed === null) return null;
    const args = parsed as Payload;
    return str(args.query) ?? str(args.url) ?? strings(Object.values(args))[0] ?? null;
  } catch {
    const match = /"(?:query|url)"\s*:\s*"((?:[^"\\]|\\.)*)("?)/.exec(raw);
    if (!match) return null;
    const text = unescapeJson(match[1]);
    return str(match[2] ? text : `${text}…`);
  }
}

function newCall(payload: Payload): ToolCall {
  const rawArguments = str(payload.arguments);
  return {
    callId: str(payload.call_id),
    name: str(payload.name) ?? "Tool",
    target: readableArgument(rawArguments),
    state: "running",
    reused: false,
    durationMs: null,
    sources: [],
    rawArguments,
    rawResult: null,
  };
}

const toolCalls = (step: AgentStep): ToolCall[] =>
  step.items.flatMap((item) => (item.type === "tool" ? [item.call] : []));

/** The call a result belongs to: by call_id, or for older events the first one waiting. */
function callFor(step: AgentStep, payload: Payload): ToolCall | undefined {
  const waiting = toolCalls(step).filter((call) => call.state === "running");
  const callId = str(payload.call_id);
  if (callId !== null) {
    const match = waiting.find((call) => call.callId === callId);
    if (match) return match;
  }
  const unnumbered = waiting.filter((call) => callId === null || call.callId === null);
  return unnumbered.find((call) => call.name === payload.name) ?? unnumbered[0];
}

function finishCall(call: ToolCall, payload: Payload): void {
  const result = str(payload.result);
  const ok =
    typeof payload.ok === "boolean" ? payload.ok : !result?.startsWith(TOOL_ERROR_PREFIX);
  call.state = ok ? "ok" : "failed";
  call.reused = payload.cached === true;
  call.durationMs = num(payload.duration_ms);
  call.sources = [...new Set(strings(payload.sources))];
  call.rawResult = result;
}

function runningOutcome(step: AgentStep): string {
  const current = toolCalls(step).findLast((call) => call.state === "running");
  if (current?.target) {
    const verb = TOOL_VERBS[current.name]?.[0];
    return `${verb ?? `Using ${current.name}:`} ${current.target}`;
  }
  return RUNNING_TEXT[step.agent] ?? "Working";
}

function doneOutcome(step: AgentStep, payload: Payload): string {
  switch (step.agent) {
    case "planner": {
      if (str(payload.clarifying_question)) return "Stopped to ask you a question";
      const steps = num(payload.steps) ?? strings(payload.plan).length;
      return steps > 0 ? `Made a plan of ${plural(steps, "step")}` : "Finished the plan";
    }
    case "researcher": {
      const seen = toolCalls(step);
      const calls = num(payload.tool_calls) ?? seen.length;
      const failed = num(payload.failed) ?? seen.filter((call) => call.state === "failed").length;
      const sources = num(payload.sources);
      const parts = [calls === 0 ? "No tool calls" : plural(calls, "tool call")];
      if (failed > 0) parts.push(`${failed} failed`);
      if (sources !== null) parts.push(plural(sources, "source"));
      return parts.join(", ");
    }
    case "reviewer": {
      const review = step.items.find((item) => item.type === "review");
      if (review?.type === "review" && review.forced) {
        return "Did not approve the findings, but the revision limit was reached";
      }
      const approved = review?.type === "review" ? review.approved : payload.verdict === "approve";
      return approved ? "Approved the findings" : "Asked for another research pass";
    }
    case "executor": {
      const open = num(payload.open_questions) ?? 0;
      return `Drafted the report and email${open > 0 ? `, ${plural(open, "open question")}` : ""}`;
    }
    case "sender":
      return payload.skipped === "cancelled"
        ? "Skipped sending: the task was cancelled"
        : "Sent the email";
    case "finalize":
      if (payload.outcome === "completed") return "Closed the task: email sent";
      if (payload.outcome === "rejected") return "Closed the task: nothing sent";
      return "Closed the task";
    default:
      return "Finished";
  }
}

function elapsed(from: string, to: string): number | null {
  const ms = new Date(to).getTime() - new Date(from).getTime();
  return Number.isFinite(ms) && ms >= 0 ? ms : null;
}

const TERMINAL: Record<string, StepState> = {
  "task.completed": "done",
  "task.rejected": "done",
  "task.cancelled": "stopped",
  "task.failed": "failed",
};

const STOPPED_TEXT: Partial<Record<StepState, string>> = {
  failed: "Stopped by an error",
  stopped: "Stopped: the task was cancelled",
  interrupted: "Interrupted before it finished, then started again",
};

/** The trace of a task, from its events in id order. */
export function buildTrace(events: readonly TaskEvent[]): TraceRow[] {
  const rows: TraceRow[] = [];
  let open: AgentStep | null = null;
  // Finished runs per agent, and what the human said that made an agent run again.
  const finished = new Map<string, number>();
  const reasons = new Map<string, string>();

  const close = (step: AgentStep, state: StepState, outcome?: string) => {
    step.state = state;
    step.outcome = outcome ?? STOPPED_TEXT[state] ?? "Finished";
    for (const call of toolCalls(step)) {
      if (call.state === "running") call.state = "unfinished";
    }
    step.problem =
      state === "failed" ||
      state === "interrupted" ||
      toolCalls(step).some((call) => call.state === "failed") ||
      step.items.some((item) => item.type === "review" && item.forced);
    open = null;
  };

  const start = (event: TaskEvent, agent: string): AgentStep => {
    const before = open;
    let qualifier: string | null = null;
    if (before) {
      // A redelivered job runs the same agent again without finishing the first run.
      const again = before.agent === agent;
      close(before, again ? "interrupted" : "done");
      if (again) {
        const why = before.qualifier?.replace(/(^|, )restarted$/, "");
        qualifier = why ? `${why}, restarted` : "restarted";
      }
    }
    if (qualifier === null) {
      const runs = finished.get(agent) ?? 0;
      const pass = agent === "researcher" ? (num(event.payload.pass) ?? runs + 1) : runs + 1;
      qualifier = reasons.get(agent) ?? null;
      if (qualifier === null && pass > 1) {
        qualifier = agent === "researcher" ? `pass ${pass}, after review` : `pass ${pass}`;
      }
    }
    const step: AgentStep = {
      kind: "step",
      id: event.id,
      agent,
      qualifier,
      state: "running",
      outcome: "",
      startedAt: event.created_at,
      durationMs: null,
      inputTokens: null,
      outputTokens: null,
      costUsd: null,
      model: null,
      problem: false,
      items: [],
    };
    rows.push(step);
    open = step;
    return step;
  };

  /** The step an agent's event belongs to. One whose start is missing opens its own. */
  const stepOf = (event: TaskEvent, fallback: string): AgentStep => {
    const agent = event.agent ?? fallback;
    return open && open.agent === agent ? open : start(event, agent);
  };

  const line = (event: TaskEvent, label: string) => {
    rows.push({
      kind: "event",
      id: event.id,
      label,
      detail: str(event.payload.error),
      bad: event.type === "task.failed",
      at: event.created_at,
    });
  };

  const handoffFor = (payload: Payload): Handoff | undefined => {
    const id = str(payload.approval_id);
    return rows.findLast(
      (row): row is Handoff =>
        row.kind === "handoff" && (id === null || row.approvalId === null || row.approvalId === id),
    );
  };

  const newHandoff = (event: TaskEvent): Handoff => {
    const { payload } = event;
    if (open) close(open, "done");
    const row: Handoff = {
      kind: "handoff",
      id: event.id,
      approvalId: str(payload.approval_id),
      about: payload.kind === "clarification" ? "clarification" : "send_email",
      question: str(payload.question),
      concerns: num(payload.concerns) ?? 0,
      at: event.created_at,
      decision: null,
      reopened: false,
      closed: false,
    };
    rows.push(row);
    return row;
  };

  for (const event of events) {
    const { id, payload } = event;
    switch (event.type) {
      case "agent.started":
        if (event.agent) start(event, event.agent);
        break;

      case "memory.recalled": {
        const items = strings(payload.items);
        const count = num(payload.count) ?? items.length;
        stepOf(event, "planner").items.push({ id, type: "recalled", count, items });
        break;
      }
      case "agent.note": {
        const text = cutMark(str(payload.text));
        if (text) stepOf(event, "researcher").items.push({ id, type: "note", text });
        break;
      }
      case "tool.called":
        stepOf(event, "researcher").items.push({ id, type: "tool", call: newCall(payload) });
        break;
      case "tool.result": {
        const step = stepOf(event, "researcher");
        let call = callFor(step, payload);
        if (!call) {
          call = newCall(payload);
          step.items.push({ id, type: "tool", call });
        }
        finishCall(call, payload);
        break;
      }
      case "review.verdict":
        stepOf(event, "reviewer").items.push({
          id,
          type: "review",
          approved: payload.verdict === "approve",
          forced: payload.forced === true,
          confidence: str(payload.confidence),
          feedback: cutMark(str(payload.feedback)),
        });
        break;
      case "memory.saved":
        stepOf(event, "finalize").items.push({ id, type: "saved", chars: num(payload.chars) });
        break;
      case "side_effect.done":
        stepOf(event, "sender").items.push({
          id,
          type: "line",
          text:
            payload.kind === "send_email"
              ? "Email delivered to the mail server"
              : "Side effect completed",
        });
        break;

      case "agent.completed": {
        if (!event.agent) break;
        const step = stepOf(event, event.agent);
        if (step.agent === "planner") {
          const steps = strings(payload.plan);
          const assumptions = strings(payload.assumptions);
          const question = str(payload.clarifying_question);
          if (steps.length > 0 || assumptions.length > 0 || question) {
            step.items.push({ id, type: "plan", steps, assumptions, question });
          }
        } else if (step.agent === "researcher") {
          const text = cutMark(str(payload.summary));
          if (text) step.items.push({ id, type: "findings", text });
        } else if (step.agent === "executor") {
          const subject = str(payload.email_subject);
          const openQuestions = num(payload.open_questions);
          if (subject || openQuestions) {
            step.items.push({ id, type: "draft", subject, openQuestions });
          }
        }
        step.durationMs = num(payload.duration_ms) ?? elapsed(step.startedAt, event.created_at);
        step.inputTokens = num(payload.input_tokens);
        step.outputTokens = num(payload.output_tokens);
        step.costUsd = str(payload.cost_usd) ?? num(payload.cost_usd)?.toString() ?? null;
        step.model = str(payload.model);
        close(step, "done", doneOutcome(step, payload));
        finished.set(step.agent, (finished.get(step.agent) ?? 0) + 1);
        reasons.delete(step.agent);
        break;
      }

      case "approval.requested":
        newHandoff(event);
        break;
      case "approval.decided": {
        const row = handoffFor(payload) ?? newHandoff(event);
        const decision = str(payload.decision) ?? "unknown";
        const answer = cutMark(str(payload.answer));
        row.decision = { decision, answer, at: event.created_at };
        row.reopened = false;
        if (row.about === "clarification" && answer) reasons.set("planner", "after your answer");
        if (decision === "changes_requested") reasons.set("executor", "after your change request");
        break;
      }
      case "approval.reopened": {
        const row = handoffFor(payload);
        if (row) {
          row.decision = null;
          row.reopened = true;
          reasons.delete(row.about === "clarification" ? "planner" : "executor");
        }
        break;
      }

      default: {
        const end = TERMINAL[event.type];
        if (end) {
          if (open) close(open, end);
          for (const row of rows) {
            if (row.kind === "handoff" && row.decision === null) row.closed = true;
          }
        }
        line(event, TASK_ROWS[event.type] ?? `${agentLabel(event.agent)}: ${event.type}`);
      }
    }
  }

  // `open` is assigned inside closures, which TypeScript's narrowing does not follow.
  const running = open as AgentStep | null;
  if (running) {
    running.outcome = runningOutcome(running);
    running.problem = toolCalls(running).some((call) => call.state === "failed");
  }
  return rows;
}
