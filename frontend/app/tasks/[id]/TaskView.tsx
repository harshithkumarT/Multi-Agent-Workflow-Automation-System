"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import AgentGraph from "@/components/AgentGraph";
import ApprovalPanel from "@/components/ApprovalPanel";
import ClarificationPanel from "@/components/ClarificationPanel";
import Markdown from "@/components/Markdown";
import { Empty, ErrorNotice, Loading } from "@/components/Notice";
import RelativeTime from "@/components/RelativeTime";
import StatusBadge from "@/components/StatusBadge";
import TaskTimeline from "@/components/TaskTimeline";
import { api, ApiError, errorMessage, notifyApprovalsChanged } from "@/lib/api";
import { excerpt, formatCost, formatCount } from "@/lib/format";
import { str, webUrl } from "@/lib/payload";
import type { DecidedInfo } from "@/lib/useDecision";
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
const HEADING_CHARS = 120;
// While events are not arriving live, the task is re-read this often.
const POLL_MS = 10_000;

function decidedText(info?: DecidedInfo): string | null {
  if (info?.alreadyDecided) return "This was already decided. The page shows the current state.";
  if (info?.kind === "clarification") {
    if (info.decision === "rejected") return "Task stopped. No email will be sent.";
    return info.answered
      ? "Answer sent. The agents are planning again with it."
      : "The agents are continuing without an answer.";
  }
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

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section aria-label={title} className="mt-12 border-t border-line pt-6">
      <h2 className="section-label mb-5">{title}</h2>
      {children}
    </section>
  );
}

function Meta({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex min-w-0 gap-1.5">
      <dt>{label}</dt>
      <dd className="min-w-0 break-words text-ink tabular-nums">{children}</dd>
    </div>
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
      <div className="page">
        {notFound ? (
          <Empty title="Task not found">
            It may have been removed, or the link is wrong.{" "}
            <Link href="/tasks" className="link text-ink">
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
  const report = str(task.result?.report);
  const emailSubject = str(task.result?.email_subject);
  const sources = Array.isArray(task.result?.sources)
    ? task.result.sources.filter((source): source is string => typeof source === "string")
    : [];

  // The heading is the request itself, cut to a line or two when it is long.
  const heading = excerpt(task.prompt, HEADING_CHARS);
  const headingIsWhole = heading === task.prompt.trim();

  return (
    <div className="page">
      <p className="mb-6">
        <Link
          href="/tasks"
          className="-ml-1 inline-flex min-h-10 items-center px-1 text-[0.9375rem] text-muted transition-colors duration-150 hover:text-ink"
        >
          <span aria-hidden="true" className="mr-1.5">
            ←
          </span>
          Tasks
        </Link>
      </p>

      <header>
        <h1 ref={headingRef} tabIndex={-1} className="title max-w-[40ch]">
          {heading}
        </h1>
        {!headingIsWhole && (
          <details className="mt-3">
            <summary className="w-fit py-1 text-[0.9375rem] text-muted">Full request</summary>
            <p className="mt-2 max-w-[68ch] break-words whitespace-pre-wrap">{task.prompt}</p>
          </details>
        )}

        <div className="mt-5 flex min-h-10 flex-wrap items-center gap-x-4 gap-y-2">
          <div role="status" aria-live="polite">
            <StatusBadge
              status={task.status}
              needsAnswer={task.pending_approval?.kind === "clarification"}
            />
          </div>
          {active && (
            <span className="flex flex-wrap items-center gap-x-2 text-sm text-muted">
              {connection === "live"
                ? "Live"
                : connection === "connecting"
                  ? "Connecting to live updates…"
                  : connection === "reconnecting"
                    ? "Reconnecting. Status refreshes every 10 seconds."
                    : "Live updates stopped. Status refreshes every 10 seconds."}
              {(connection === "reconnecting" || connection === "stopped") && (
                <button type="button" onClick={retry} className="btn btn-quiet text-ink">
                  Retry now
                </button>
              )}
            </span>
          )}
          {active && (
            <div className="flex flex-wrap items-center gap-1 sm:ml-auto">
              {confirmCancel ? (
                <>
                  <span className="mr-2 text-[0.9375rem]">Cancel this task?</span>
                  <button
                    type="button"
                    onClick={cancel}
                    disabled={cancelling}
                    className="btn btn-danger btn-danger-confirm"
                  >
                    {cancelling ? "Cancelling…" : "Yes, cancel"}
                  </button>
                  <button
                    type="button"
                    onClick={() => setConfirmCancel(false)}
                    disabled={cancelling}
                    className="btn btn-quiet"
                  >
                    Keep running
                  </button>
                </>
              ) : (
                <button
                  type="button"
                  onClick={() => setConfirmCancel(true)}
                  className="btn btn-danger max-sm:-ml-3 sm:-mr-3"
                >
                  Cancel task
                </button>
              )}
            </div>
          )}
        </div>

        <dl className="mt-3 flex flex-wrap gap-x-6 gap-y-1 text-sm text-muted">
          <Meta label="To">{task.recipient_email}</Meta>
          <Meta label="Submitted">
            <RelativeTime iso={task.created_at} />
          </Meta>
          <Meta label="Cost">{formatCost(task.cost_usd)}</Meta>
          <Meta label="Tokens">
            {formatCount(task.total_input_tokens)} in, {formatCount(task.total_output_tokens)} out
          </Meta>
          <Meta label="Research revisions">{task.revision_count}</Meta>
        </dl>

        {cancelError && (
          <p role="alert" className="callout mt-5 text-bad">
            {cancelError}
          </p>
        )}
        {notice && (
          <p ref={noticeRef} tabIndex={-1} role="status" className="callout mt-5">
            {notice.text}
          </p>
        )}
        {loadError !== null && (
          <p role="alert" className="callout mt-5 text-bad">
            Could not refresh the task: {errorMessage(loadError)}
          </p>
        )}
      </header>

      {task.status === "failed" && (
        <div role="alert" className="callout mt-6">
          <p className="font-medium text-bad">The task failed.</p>
          <p className="mt-0.5 whitespace-pre-wrap">
            {task.error ?? "No error message was recorded."}
          </p>
        </div>
      )}

      {task.pending_approval?.kind === "clarification" && (
        <ClarificationPanel
          key={task.pending_approval.id}
          approval={task.pending_approval}
          onDecided={onDecided}
        />
      )}
      {task.pending_approval && task.pending_approval.kind !== "clarification" && (
        <ApprovalPanel
          key={task.pending_approval.id}
          approval={task.pending_approval}
          recipientEmail={task.recipient_email}
          changeRequestCount={task.change_request_count}
          maxChangeRequests={task.max_change_requests}
          onDecided={onDecided}
        />
      )}

      <Section title="Progress">
        <AgentGraph events={events} />
      </Section>

      {report && (
        <Section title="Report">
          {emailSubject && (
            <p className="mb-6 text-[0.9375rem] break-words">
              <span className="text-muted">Email subject:</span> {emailSubject}
            </p>
          )}
          <Markdown>{report}</Markdown>
          {sources.length > 0 && (
            <div className="mt-8 max-w-[68ch] text-[0.9375rem]">
              <h3 className="section-label">Sources</h3>
              <ul className="mt-2 space-y-1.5">
                {sources.map((source) => (
                  <li key={source} className="break-all">
                    {webUrl(source) ? (
                      <a
                        href={source}
                        target="_blank"
                        rel="noopener noreferrer nofollow"
                        className="link"
                      >
                        {source}
                      </a>
                    ) : (
                      source
                    )}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </Section>
      )}

      <Section title="Trace">
        <TaskTimeline events={events} />
      </Section>
    </div>
  );
}
