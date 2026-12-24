"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { Empty, ErrorNotice, Loading } from "@/components/Notice";
import RelativeTime from "@/components/RelativeTime";
import { api, errorMessage } from "@/lib/api";
import { excerpt } from "@/lib/format";
import type { ApprovalItem } from "@/lib/types";

// Model-written: shown only if it is really text.
function subjectOf(item: ApprovalItem): string {
  return typeof item.payload.email_subject === "string" ? item.payload.email_subject : "";
}

export default function ApprovalsPage() {
  const [items, setItems] = useState<ApprovalItem[] | null>(null);
  const [cursor, setCursor] = useState<string | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [attempt, setAttempt] = useState(0);
  const [loadingMore, setLoadingMore] = useState(false);
  const [moreError, setMoreError] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    api.listApprovals({ status: "pending" }, { signal: controller.signal }).then(
      (page) => {
        setItems(page.items);
        setCursor(page.next_cursor);
        setError(null);
      },
      (err) => {
        if (!controller.signal.aborted) setError(err);
      },
    );
    return () => controller.abort();
  }, [attempt]);

  async function loadMore() {
    if (!cursor) return;
    setLoadingMore(true);
    setMoreError(null);
    try {
      const page = await api.listApprovals({ status: "pending", cursor });
      setItems((current) => {
        const known = new Set((current ?? []).map((item) => item.id));
        return [...(current ?? []), ...page.items.filter((item) => !known.has(item.id))];
      });
      setCursor(page.next_cursor);
    } catch (err) {
      setMoreError(errorMessage(err));
    } finally {
      setLoadingMore(false);
    }
  }

  return (
    <div className="page">
      <div className="mb-8 flex flex-wrap items-center justify-between gap-3">
        <h1 className="title">Approvals</h1>
        <button type="button" onClick={() => setAttempt((n) => n + 1)} className="btn btn-quiet -mr-3">
          Refresh
        </button>
      </div>

      {items === null && error === null && <Loading>Loading approvals…</Loading>}
      {error !== null && (
        <ErrorNotice error={error} onRetry={() => setAttempt((n) => n + 1)} />
      )}
      {items !== null && items.length === 0 && (
        <Empty title="Nothing to approve">Finished drafts appear here for your review.</Empty>
      )}
      {items !== null && items.length > 0 && (
        <>
          <ul className="border-y border-line [&>li+li]:border-t [&>li+li]:border-line">
            {items.map((item) => (
              <li
                key={item.id}
                className="flex flex-col gap-3 py-5 sm:flex-row sm:items-center sm:gap-6"
              >
                <div className="min-w-0 flex-1">
                  <p className="font-medium break-words">{subjectOf(item) || "(no subject)"}</p>
                  <p className="mt-0.5 truncate text-[0.9375rem] text-muted">
                    <span className="sr-only">Task: </span>
                    {excerpt(item.task_prompt, 160)}
                  </p>
                  <p className="mt-0.5 text-sm break-words text-muted">
                    To {item.recipient_email}, drafted <RelativeTime iso={item.created_at} />
                  </p>
                </div>
                <Link
                  href={`/tasks/${item.task_id}`}
                  className="btn btn-secondary shrink-0 self-start sm:self-center"
                >
                  Review<span className="sr-only"> the draft “{subjectOf(item) || "untitled"}”</span>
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
    </div>
  );
}
