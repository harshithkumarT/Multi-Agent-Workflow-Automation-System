"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { Empty, ErrorNotice, Loading } from "@/components/Notice";
import StatusBadge from "@/components/StatusBadge";
import TaskForm from "@/components/TaskForm";
import { api, errorMessage } from "@/lib/api";
import { excerpt, formatDateTime } from "@/lib/format";
import { ACTIVE_TASK_STATUSES, type TaskOut } from "@/lib/types";

// While any listed task is unfinished, statuses are refreshed this often.
const REFRESH_MS = 10_000;
const PAGE_SIZE = 20;
const MAX_PAGE_SIZE = 100;

/** Fresh first-page rows replace their old copies; older pages keep their place. */
function merge(fresh: TaskOut[], current: TaskOut[]): TaskOut[] {
  const ids = new Set(fresh.map((task) => task.id));
  return [...fresh, ...current.filter((task) => !ids.has(task.id))];
}

export default function TasksPage() {
  const router = useRouter();
  const [tasks, setTasks] = useState<TaskOut[] | null>(null);
  // undefined until the first page arrives; null once there is nothing more to load.
  const [cursor, setCursor] = useState<string | null | undefined>(undefined);
  const [error, setError] = useState<unknown>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const [moreError, setMoreError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  // How many rows are loaded, so a refresh re-reads all of them, not just page one.
  const loaded = useRef(0);
  useEffect(() => {
    loaded.current = tasks?.length ?? 0;
  }, [tasks]);

  useEffect(() => {
    const controller = new AbortController();
    const wanted = loaded.current;
    const limit = Math.min(MAX_PAGE_SIZE, Math.max(PAGE_SIZE, wanted));
    api.listTasks({ limit }, { signal: controller.signal }).then(
      (page) => {
        setTasks((current) => (current ? merge(page.items, current) : page.items));
        // This page covers every loaded row, so its cursor continues after them all.
        // Beyond MAX_PAGE_SIZE rows the older rows keep their last state and cursor.
        setCursor((current) =>
          current === undefined || wanted <= MAX_PAGE_SIZE ? page.next_cursor : current,
        );
        setError(null);
      },
      (err) => {
        if (!controller.signal.aborted) setError(err);
      },
    );
    return () => controller.abort();
  }, [attempt]);

  const hasActive = tasks?.some((task) => ACTIVE_TASK_STATUSES.includes(task.status)) ?? false;
  useEffect(() => {
    if (!hasActive) return;
    const timer = setInterval(() => {
      if (document.visibilityState === "visible") setAttempt((n) => n + 1);
    }, REFRESH_MS);
    return () => clearInterval(timer);
  }, [hasActive]);

  const loadMore = useCallback(async () => {
    if (!cursor) return;
    setLoadingMore(true);
    setMoreError(null);
    try {
      const page = await api.listTasks({ cursor });
      setTasks((current) => {
        const known = new Set((current ?? []).map((task) => task.id));
        return [...(current ?? []), ...page.items.filter((task) => !known.has(task.id))];
      });
      setCursor(page.next_cursor);
    } catch (err) {
      setMoreError(errorMessage(err));
    } finally {
      setLoadingMore(false);
    }
  }, [cursor]);

  return (
    <div className="mx-auto max-w-5xl space-y-8 px-4 py-8">
      <h1 className="text-2xl font-semibold text-slate-900">Tasks</h1>
      <TaskForm onCreated={(task) => router.push(`/tasks/${task.id}`)} />

      <section aria-labelledby="task-list-title" className="space-y-3">
        <h2 id="task-list-title" className="text-lg font-semibold text-slate-900">
          Your tasks
        </h2>
        {tasks === null && !error && <Loading>Loading your tasks…</Loading>}
        {error !== null && (
          <ErrorNotice error={error} onRetry={() => setAttempt((n) => n + 1)} />
        )}
        {tasks !== null && tasks.length === 0 && (
          <Empty title="No tasks yet">Submit your first task with the form above.</Empty>
        )}
        {tasks !== null && tasks.length > 0 && (
          <>
            <ul className="divide-y divide-slate-200 rounded-lg border border-slate-200 bg-white">
              {tasks.map((task) => (
                <li key={task.id}>
                  <Link
                    href={`/tasks/${task.id}`}
                    className="flex flex-col gap-1 px-4 py-3 hover:bg-slate-50 sm:flex-row sm:items-center sm:gap-4"
                  >
                    <StatusBadge status={task.status} />
                    <span className="min-w-0 flex-1 text-slate-900">{excerpt(task.prompt)}</span>
                    <time dateTime={task.created_at} className="shrink-0 text-sm text-slate-600">
                      {formatDateTime(task.created_at)}
                    </time>
                  </Link>
                </li>
              ))}
            </ul>
            {cursor && (
              <div className="flex items-center gap-4">
                <button
                  type="button"
                  onClick={loadMore}
                  disabled={loadingMore}
                  className="rounded border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-800 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-60"
                >
                  {loadingMore ? "Loading…" : "Load more"}
                </button>
                {moreError && (
                  <p role="alert" className="text-sm text-red-700">
                    {moreError}
                  </p>
                )}
              </div>
            )}
          </>
        )}
      </section>
    </div>
  );
}
