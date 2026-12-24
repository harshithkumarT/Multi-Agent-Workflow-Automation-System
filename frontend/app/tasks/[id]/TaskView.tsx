"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import AgentGraph from "@/components/AgentGraph";
import ApprovalPanel, { type DecidedInfo } from "@/components/ApprovalPanel";
import Markdown from "@/components/Markdown";
import { Empty, ErrorNotice, Loading } from "@/components/Notice";
import StatusBadge from "@/components/StatusBadge";
import TaskTimeline from "@/components/TaskTimeline";
import { api, ApiError, errorMessage, notifyApprovalsChanged } from "@/lib/api";
import { formatCost, formatCount, formatDateTime } from "@/lib/format";
import { useTaskEvents } from "@/lib/useTaskEvents";
import { ACTIVE_TASK_STATUSES, type TaskDetail, type TaskEvent } from "@/lib/types";

// Events after which the task row (status, approval, result, totals) has changed.
const REFRESH_ON = new Set([
  "task.started",
  "agent.completed",
  "approval.requested",
  "approval.decided",
  "approval.reopened",
  "task.completed",
  "task.failed",
  "task.rejected",
  "task.cancelled",
]);

const APPROVAL_EVENTS = new Set(["approval.requested", "approval.decided", "approval.reopened"]);

// Event-triggered refetches wait this long, so a burst of events costs one request.
const REFRESH_DEBOUNCE_MS = 250;
// While events are not arriving live, the task is re-read this often.
const POLL_MS = 10_000;

function decidedText(info?: DecidedInfo): string | null {
  if (info?.alreadyDecided) return "This was already decided. The page shows the current state.";
  switch (info?.decision) {
    case "approved":
      return "Approved. The email is being sent.";
    case "rejected":
      return "Rejected. The email will not be sent.";
    case "changes_requested":
      return info.withinLimit === false
        ? "Change request recorded. It was past the limit, so the task ends without sending."
        : "Change request sent. The agents are revising the draft.";
    default:
      return null;
  }
}

function lastIdOf(events: TaskEvent[], types: Set<string>): number {
  for (let i = events.length - 1; i >= 0; i -= 1) {
    if (types.has(events[i].type)) return events[i].id;
  }
  return 0;
}

/** Links only for web URLs; anything else (javascript:, data:) is shown as text. */
function isWebUrl(value: string): boolean {
  try {
    const { protocol } = new URL(value);
    return protocol === "http:" || protocol === "https:";
  } catch {
    return false;
  }
}

interface PageNotice {
  text: string;
  /** decision: about the approval `approvalId`; conflict: a 409 on it; cancel: the task. */
  kind: "decision" | "conflict" | "cancel";
  approvalId: string | null;
}

/**
 * Whether a fresh read of the task makes the notice stale. A decision's own transition
 * (awaiting_approval -> running) keeps it; a new draft to review, or the end of the task
 * after a decision, replaces it. A 409 notice stays until a new draft appears.
 */
function noticeIsStale(notice: PageNotice, task: TaskDetail): boolean {
  if (notice.kind === "cancel") return false;
  const pending = task.pending_approval;
  if (pending && pending.id !== notice.approvalId) return true;
  return notice.kind === "decision" && !ACTIVE_TASK_STATUSES.includes(task.status);
}

const asText = (value: unknown): string | null =>
  typeof value === "string" && value !== "" ? value : null;

function Section({
  title,
  children,
}: {
  title: string;
  children: React.ReactNode;
}) {
  return (
    <section aria-label={title} className="rounded-lg border border-slate-200 bg-white p-5">
      <h2 className="mb-3 text-lg font-semibold text-slate-900">{title}</h2>
      {children}
    </section>
  );
}

export default function TaskView({ id }: { id: string }) {
  const [task, setTask] = useState<TaskDetail | null>(null);
  const [loadError, setLoadError] = useState<unknown>(null);
  const notFound = loadError instanceof ApiError && loadError.status === 404;
  const { events, connection, retry } = useTaskEvents(id, { enabled: !notFound });
  const [reload, setReload] = useState(0);
  const [pollTick, setPollTick] = useState(0);
  const [notice, setNotice] = useState<PageNotice | null>(null);
  const noticeRef = useRef<HTMLParagraphElement>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const hadNotice = useRef(false);
  const loadedOnce = useRef(false);
  const [confirmCancel, setConfirmCancel] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [cancelError, setCancelError] = useState<string | null>(null);

  // Re-read the task whenever an event says it changed, or after an action here.
  const refreshKey = lastIdOf(events, REFRESH_ON);
  useEffect(() => {
    if (notFound) return;
    const controller = new AbortController();
    const load = () =>
      api.getTask(id, { signal: controller.signal }).then(
        (detail) => {
          loadedOnce.current = true;
          setTask(detail);
          setNotice((current) => (current && noticeIsStale(current, detail) ? null : current));
          setLoadError(null);
        },
        (err) => {
          if (!controller.signal.aborted) setLoadError(err);
        },
      );
    const timer = setTimeout(load, loadedOnce.current ? REFRESH_DEBOUNCE_MS : 0);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [id, refreshKey, reload, pollTick, notFound]);

  // Without live events the status would go stale: poll until the stream is back.
  const status = task?.status;
  const unfinished = status !== undefined && ACTIVE_TASK_STATUSES.includes(status);
  const polling = unfinished && connection !== "live" && !notFound;
  useEffect(() => {
    if (!polling) return;
    const timer = setInterval(() => setPollTick((n) => n + 1), POLL_MS);
    return () => clearInterval(timer);
  }, [polling]);

  // The nav bar's pending count follows approvals made or reopened anywhere.
  const approvalKey = lastIdOf(events, APPROVAL_EVENTS);
  useEffect(() => {
    if (approvalKey > 0) notifyApprovalsChanged();
  }, [approvalKey]);

  // A new notice takes focus. When one goes away while focused, focus moves to the
  // heading rather than falling back to the document body.
  useEffect(() => {
    if (notice) {
      noticeRef.current?.focus();
    } else if (hadNotice.current) {
      const focused = document.activeElement;
      if (focused === null || focused === document.body) headingRef.current?.focus();
    }
    hadNotice.current = notice !== null;
  }, [notice]);

  function onDecided(info?: DecidedInfo) {
    const text = decidedText(info);
    setNotice(
      text
        ? {
            text,
            kind: info?.alreadyDecided ? "conflict" : "decision",
            approvalId: info?.approvalId ?? null,
          }
        : null,
    );
    setReload((n) => n + 1);
  }

  async function cancel() {
    setCancelling(true);
    setCancelError(null);
    try {
      await api.cancelTask(id);
      setNotice({ text: "Task cancelled.", kind: "cancel", approvalId: null });
      notifyApprovalsChanged();
    } catch (err) {
      // 409: the task finished, or its email has already been sent; the API says which.
      setCancelError(
        err instanceof ApiError && err.status === 409
          ? err.message || "The task has already finished, so it cannot be cancelled."
          : errorMessage(err),
      );
    } finally {
      setCancelling(false);
      setConfirmCancel(false);
      setReload((n) => n + 1);
    }
  }

  if (task === null) {
    if (loadError === null) return <Loading>Loading task…</Loading>;
    return (
      <div className="mx-auto max-w-5xl px-4 py-8">
        {notFound ? (
          <Empty title="Task not found">
            It may have been removed, or the link is wrong.{" "}
            <Link href="/tasks" className="font-medium text-blue-700 underline">
              Back to your tasks
            </Link>
          </Empty>
        ) : (
          <ErrorNotice error={loadError} onRetry={() => setReload((n) => n + 1)} />
        )}
      </div>
    );
  }

  const active = ACTIVE_TASK_STATUSES.includes(task.status);
  const report = asText(task.result?.report);
  const emailSubject = asText(task.result?.email_subject);
  const sources = Array.isArray(task.result?.sources)
    ? task.result.sources.filter((source): source is string => typeof source === "string")
    : [];

  return (
    <div className="mx-auto max-w-5xl space-y-6 px-4 py-8">
      <p>
        <Link href="/tasks" className="text-sm font-medium text-blue-700 underline">
          Back to your tasks
        </Link>
      </p>

      <header className="space-y-3">
        <div className="flex flex-wrap items-center gap-3">
          <h1 ref={headingRef} tabIndex={-1} className="text-2xl font-semibold text-slate-900">
            Task
          </h1>
          <div role="status" aria-live="polite">
            <StatusBadge status={task.status} />
          </div>
          {active && (
            <span className="flex items-center gap-2 text-sm text-slate-600">
              {connection === "live"
                ? "Live updates on"
                : connection === "connecting"
                  ? "Connecting to live updates…"
                  : connection === "reconnecting"
                    ? "Live updates paused, reconnecting. The status still refreshes every 10 seconds."
                    : "Live updates stopped. The status still refreshes every 10 seconds."}
              {(connection === "reconnecting" || connection === "stopped") && (
                <button type="button" onClick={retry} className="font-medium text-blue-700 underline">
                  Retry now
                </button>
              )}
            </span>
          )}
          {active && (
            <div className="ml-auto flex items-center gap-2">
              {confirmCancel ? (
                <>
                  <span className="text-sm text-slate-800">Cancel this task?</span>
                  <button
                    type="button"
                    onClick={cancel}
                    disabled={cancelling}
                    className="rounded bg-red-700 px-3 py-1.5 text-sm font-medium text-white hover:bg-red-800 disabled:cursor-not-allowed disabled:opacity-60"
                  >
                    {cancelling ? "Cancelling…" : "Yes, cancel"}
                  </button>
                  <button
                    type="button"
                    onClick={() => setConfirmCancel(false)}
                    disabled={cancelling}
                    className="rounded border border-slate-300 px-3 py-1.5 text-sm font-medium text-slate-800 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-60"
                  >
                    Keep running
                  </button>
                </>
              ) : (
                <button
                  type="button"
                  onClick={() => setConfirmCancel(true)}
                  className="rounded border border-red-600 px-3 py-1.5 text-sm font-medium text-red-800 hover:bg-red-50"
                >
                  Cancel task
                </button>
              )}
            </div>
          )}
        </div>
        <p className="whitespace-pre-wrap break-words text-slate-900">{task.prompt}</p>
        <dl className="flex flex-wrap gap-x-8 gap-y-1 text-sm">
          <div className="flex gap-2">
            <dt className="text-slate-600">Email goes to</dt>
            <dd className="text-slate-900">{task.recipient_email}</dd>
          </div>
          <div className="flex gap-2">
            <dt className="text-slate-600">Submitted</dt>
            <dd className="text-slate-900">
              <time dateTime={task.created_at}>{formatDateTime(task.created_at)}</time>
            </dd>
          </div>
        </dl>
        {cancelError && (
          <p role="alert" className="text-sm text-red-700">
            {cancelError}
          </p>
        )}
        {notice && (
          <p
            ref={noticeRef}
            tabIndex={-1}
            role="status"
            className="rounded border border-blue-200 bg-blue-50 px-3 py-2 text-sm text-blue-900"
          >
            {notice.text}
          </p>
        )}
        {loadError !== null && (
          <p role="alert" className="text-sm text-red-700">
            Could not refresh the task: {errorMessage(loadError)}
          </p>
        )}
      </header>

      {task.status === "failed" && (
        <div role="alert" className="rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-900">
          <p className="font-medium">The task failed.</p>
          <p className="mt-1 whitespace-pre-wrap break-words">{task.error ?? "No error message was recorded."}</p>
        </div>
      )}

      {task.pending_approval && (
        <ApprovalPanel
          key={task.pending_approval.id}
          approval={task.pending_approval}
          recipientEmail={task.recipient_email}
          changeRequestCount={task.change_request_count}
          maxChangeRequests={task.max_change_requests}
          onDecided={onDecided}
        />
      )}

      <Section title="Agents">
        <AgentGraph events={events} />
      </Section>

      {report && (
        <Section title="Report">
          {emailSubject && (
            <p className="mb-3 text-sm text-slate-700">
              <span className="font-medium">Email subject:</span> {emailSubject}
            </p>
          )}
          <Markdown>{report}</Markdown>
          {sources.length > 0 && (
            <>
              <h3 className="mt-4 text-sm font-semibold text-slate-900">Sources</h3>
              <ul className="mt-1 list-disc space-y-1 pl-5 text-sm">
                {sources.map((source) => (
                  <li key={source} className="break-all">
                    {isWebUrl(source) ? (
                      <a href={source} target="_blank" rel="noopener noreferrer nofollow" className="text-blue-700 underline">
                        {source}
                      </a>
                    ) : (
                      source
                    )}
                  </li>
                ))}
              </ul>
            </>
          )}
        </Section>
      )}

      <Section title="Usage">
        <dl className="grid grid-cols-2 gap-4 text-sm sm:grid-cols-4">
          <div>
            <dt className="text-slate-600">Input tokens</dt>
            <dd className="text-base font-medium tabular-nums text-slate-900">{formatCount(task.total_input_tokens)}</dd>
          </div>
          <div>
            <dt className="text-slate-600">Output tokens</dt>
            <dd className="text-base font-medium tabular-nums text-slate-900">{formatCount(task.total_output_tokens)}</dd>
          </div>
          <div>
            <dt className="text-slate-600">Cost</dt>
            <dd className="text-base font-medium tabular-nums text-slate-900">{formatCost(task.cost_usd)}</dd>
          </div>
          <div>
            <dt className="text-slate-600">Research revisions</dt>
            <dd className="text-base font-medium tabular-nums text-slate-900">{task.revision_count}</dd>
          </div>
        </dl>
      </Section>

      <Section title="Timeline">
        <TaskTimeline events={events} />
      </Section>
    </div>
  );
}
