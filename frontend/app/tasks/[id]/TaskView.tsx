"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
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

const DECIDED_TEXT: Record<string, string> = {
  approved: "Approved. The email is being sent.",
  changes_requested: "Change request sent. The agents are revising the draft.",
  rejected: "Rejected. The email will not be sent.",
};

function lastRefreshId(events: TaskEvent[]): number {
  for (let i = events.length - 1; i >= 0; i -= 1) {
    if (REFRESH_ON.has(events[i].type)) return events[i].id;
  }
  return 0;
}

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
  const { events, connected } = useTaskEvents(id);
  const [task, setTask] = useState<TaskDetail | null>(null);
  const [loadError, setLoadError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  const [notice, setNotice] = useState<string | null>(null);
  const [confirmCancel, setConfirmCancel] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [cancelError, setCancelError] = useState<string | null>(null);

  // Re-read the task whenever an event says it changed, or after an action here.
  const refreshKey = lastRefreshId(events);
  useEffect(() => {
    const controller = new AbortController();
    api.getTask(id, { signal: controller.signal }).then(
      (detail) => {
        setTask(detail);
        setLoadError(null);
      },
      (err) => {
        if (!controller.signal.aborted) setLoadError(err);
      },
    );
    return () => controller.abort();
  }, [id, refreshKey, reload]);

  function onDecided(info?: DecidedInfo) {
    setNotice(
      info?.alreadyDecided
        ? "This was already decided. The page shows the current state."
        : (DECIDED_TEXT[info?.decision ?? ""] ?? null),
    );
    setReload((n) => n + 1);
  }

  async function cancel() {
    setCancelling(true);
    setCancelError(null);
    try {
      await api.cancelTask(id);
      setNotice("Task cancelled.");
      notifyApprovalsChanged();
    } catch (err) {
      setCancelError(
        err instanceof ApiError && err.status === 409
          ? "The task has already finished, so it cannot be cancelled."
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
    const notFound = loadError instanceof ApiError && loadError.status === 404;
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
  const report = task.result?.report;
  const sources = task.result?.sources ?? [];

  return (
    <div className="mx-auto max-w-5xl space-y-6 px-4 py-8">
      <p>
        <Link href="/tasks" className="text-sm font-medium text-blue-700 underline">
          Back to your tasks
        </Link>
      </p>

      <header className="space-y-3">
        <div className="flex flex-wrap items-center gap-3">
          <h1 className="text-2xl font-semibold text-slate-900">Task</h1>
          <div role="status" aria-live="polite" className="flex items-center gap-3">
            <StatusBadge status={task.status} />
            {active && (
              <span className="text-sm text-slate-600">
                {connected ? "Live updates on" : "Reconnecting to live updates…"}
              </span>
            )}
          </div>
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
          <p role="status" className="rounded border border-blue-200 bg-blue-50 px-3 py-2 text-sm text-blue-900">
            {notice}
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
          onDecided={onDecided}
        />
      )}

      <Section title="Agents">
        <AgentGraph events={events} />
      </Section>

      {report && (
        <Section title="Report">
          {task.result?.email_subject && (
            <p className="mb-3 text-sm text-slate-700">
              <span className="font-medium">Email subject:</span> {task.result.email_subject}
            </p>
          )}
          <Markdown>{report}</Markdown>
          {sources.length > 0 && (
            <>
              <h3 className="mt-4 text-sm font-semibold text-slate-900">Sources</h3>
              <ul className="mt-1 list-disc space-y-1 pl-5 text-sm">
                {sources.map((source) => (
                  <li key={source} className="break-all">
                    <a href={source} target="_blank" rel="noopener noreferrer nofollow" className="text-blue-700 underline">
                      {source}
                    </a>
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
