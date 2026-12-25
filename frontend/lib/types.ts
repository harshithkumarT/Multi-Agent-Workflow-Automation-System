// Mirrors backend/src/app/schemas.py. UUIDs and datetimes arrive as strings;
// Decimal (cost_usd) is serialised as a string.

export const TASK_STATUSES = [
  "queued",
  "running",
  "awaiting_approval",
  "completed",
  "rejected",
  "failed",
  "cancelled",
] as const;
export type TaskStatus = (typeof TASK_STATUSES)[number];

export const ACTIVE_TASK_STATUSES: readonly TaskStatus[] = [
  "queued",
  "running",
  "awaiting_approval",
];

export const APPROVAL_STATUSES = [
  "pending",
  "approved",
  "rejected",
  "changes_requested",
] as const;
export type ApprovalStatus = (typeof APPROVAL_STATUSES)[number];

export type Decision = Exclude<ApprovalStatus, "pending">;

export interface User {
  id: string;
  email: string;
  created_at: string;
}

export interface TaskCreate {
  prompt: string;
  recipient_email: string;
}

export interface TaskOut {
  id: string;
  prompt: string;
  recipient_email: string;
  status: TaskStatus;
  created_at: string;
  updated_at: string;
}

export interface TaskPage {
  items: TaskOut[];
  next_cursor: string | null;
}

/** send_email: approve the draft. clarification: answer the planner's question. */
export type ApprovalKind = "send_email" | "clarification";

/** What the human is shown. For send_email, the draft exactly as it will be sent and what
 * the agents were unsure about; for clarification, the question and the plan so far.
 * Approvals from before a field existed do not have it. */
export interface ApprovalPayload {
  kind?: string;
  report?: string;
  email_subject?: string;
  email_body?: string;
  concerns?: { source: "reviewer" | "researcher" | "executor"; text: string }[];
  question?: string;
  plan?: string[];
  assumptions?: string[];
  [key: string]: unknown;
}

export interface ApprovalOut {
  id: string;
  task_id: string;
  kind: ApprovalKind;
  payload: ApprovalPayload;
  status: ApprovalStatus;
  feedback: string | null;
  decided_by: string | null;
  decided_at: string | null;
  created_at: string;
}

export interface ApprovalItem extends ApprovalOut {
  task_prompt: string;
  recipient_email: string;
}

export interface ApprovalPage {
  items: ApprovalItem[];
  next_cursor: string | null;
}

export interface TaskResult {
  report?: string;
  email_subject?: string;
  send_result?: unknown;
  sources?: string[];
  [key: string]: unknown;
}

export interface TaskDetail extends TaskOut {
  result: TaskResult | null;
  error: string | null;
  revision_count: number;
  total_input_tokens: number;
  total_output_tokens: number;
  cost_usd: string;
  /** Change requests already made, and how many the workflow accepts before a further
   * request ends the task without sending. */
  change_request_count: number;
  max_change_requests: number;
  pending_approval: ApprovalOut | null;
}

export interface DecisionRequest {
  decision: Decision;
  feedback?: string | null;
}

export const TASK_EVENT_TYPES = [
  "task.created",
  "task.started",
  "agent.started",
  "agent.completed",
  "agent.note",
  "memory.recalled",
  "memory.saved",
  "tool.called",
  "tool.result",
  "review.verdict",
  "approval.requested",
  "approval.decided",
  "approval.reopened",
  "side_effect.done",
  "task.completed",
  "task.failed",
  "task.rejected",
  "task.cancelled",
] as const;
export type TaskEventType = (typeof TASK_EVENT_TYPES)[number];

export const TERMINAL_EVENT_TYPES: readonly string[] = [
  "task.completed",
  "task.failed",
  "task.rejected",
  "task.cancelled",
];

/** One row of the task's append-only event log, as the SSE stream sends it. */
export interface TaskEvent {
  id: number;
  // A string, not TaskEventType: a newer backend may send types this UI does not know.
  type: string;
  agent: string | null;
  payload: Record<string, unknown>;
  created_at: string;
}
