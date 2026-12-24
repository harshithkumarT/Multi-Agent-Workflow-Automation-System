"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { Empty, ErrorNotice, Loading } from "@/components/Notice";
import RelativeTime from "@/components/RelativeTime";
import StatusBadge from "@/components/StatusBadge";
import TaskForm, { PROMPT_FIELD_ID } from "@/components/TaskForm";
import { api, errorMessage } from "@/lib/api";
import { excerpt } from "@/lib/format";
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
    <div className="page">
      <h1 className="title mb-8">New task</h1>
      <TaskForm onCreated={(task) => router.push(`/tasks/${task.id}`)} />

      <section aria-labelledby="task-list-title" className="mt-20">
        <h2 id="task-list-title" className="section-label mb-3">
          Your tasks
        </h2>
        {tasks === null && !error && <Loading>Loading your tasks…</Loading>}
        {error !== null && (
          <ErrorNotice error={error} onRetry={() => setAttempt((n) => n + 1)} />
        )}
        {tasks !== null && tasks.length === 0 && (
          <Empty title="No tasks yet">
            <p>Describe one above and the agents will draft it for your approval.</p>
            <button
              type="button"
              onClick={() => document.getElementById(PROMPT_FIELD_ID)?.focus()}
              className="btn btn-secondary mt-6 text-ink"
            >
              Write your first task
            </button>
          </Empty>
        )}
        {tasks !== null && tasks.length > 0 && (
          <>
            <ul className="border-y border-line [&>li+li]:border-t [&>li+li]:border-line">
              {tasks.map((task) => (
                <li key={task.id}>
                  <Link
                    href={`/tasks/${task.id}`}
                    className="group flex flex-col gap-1.5 py-3.5 sm:flex-row sm:items-center sm:gap-6"
                  >
                    <span className="min-w-0 truncate underline-offset-4 group-hover:underline sm:flex-1">
                      {excerpt(task.prompt, 200)}
                    </span>
                    <span className="flex shrink-0 items-center gap-4">
                      <StatusBadge status={task.status} />
                      <RelativeTime
                        iso={task.created_at}
                        className="text-sm text-muted sm:w-24 sm:text-right"
                      />
                    </span>
                  </Link>
                </li>
              ))}
            </ul>
            {cursor && (
              <div className="mt-4 flex items-center gap-4">
                <button
                  type="button"
                  onClick={loadMore}
                  disabled={loadingMore}
                  className="btn btn-secondary"
                >
                  {loadingMore ? "Loading…" : "Load more"}
                </button>
                {moreError && (
                  <p role="alert" className="text-sm text-bad">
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
