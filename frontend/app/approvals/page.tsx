"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { Empty, ErrorNotice, Loading } from "@/components/Notice";
import { api, errorMessage } from "@/lib/api";
import { excerpt, formatDateTime } from "@/lib/format";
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
    <div className="mx-auto max-w-5xl space-y-6 px-4 py-8">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-semibold text-slate-900">Approvals</h1>
        <button
          type="button"
          onClick={() => setAttempt((n) => n + 1)}
          className="rounded border border-slate-300 bg-white px-3 py-1.5 text-sm font-medium text-slate-800 hover:bg-slate-50"
        >
          Refresh
        </button>
      </div>
      <p className="text-sm text-slate-600">
        Drafts waiting for your decision. Open one to read the email and report, then approve,
        request changes or reject it.
      </p>

      {items === null && error === null && <Loading>Loading approvals…</Loading>}
      {error !== null && (
        <ErrorNotice error={error} onRetry={() => setAttempt((n) => n + 1)} />
      )}
      {items !== null && items.length === 0 && (
        <Empty title="Nothing to approve">
          When agents finish a draft, it will appear here for your review.
        </Empty>
      )}
      {items !== null && items.length > 0 && (
        <>
          <ul className="divide-y divide-slate-200 rounded-lg border border-slate-200 bg-white">
            {items.map((item) => (
              <li key={item.id} className="flex flex-col gap-2 px-4 py-4 sm:flex-row sm:items-start sm:gap-6">
                <div className="min-w-0 flex-1 space-y-1">
                  <p className="font-medium text-slate-900">
                    {subjectOf(item) || "(no subject)"}
                  </p>
                  <p className="text-sm text-slate-700">
                    <span className="text-slate-600">To:</span> {item.recipient_email}
                  </p>
                  <p className="text-sm text-slate-700">
                    <span className="text-slate-600">Task:</span> {excerpt(item.task_prompt, 160)}
                  </p>
                  <p className="text-sm text-slate-600">
                    Drafted <time dateTime={item.created_at}>{formatDateTime(item.created_at)}</time>
                  </p>
                </div>
                <Link
                  href={`/tasks/${item.task_id}`}
                  className="shrink-0 self-start rounded bg-blue-700 px-4 py-2 text-sm font-medium text-white hover:bg-blue-800"
                >
                  Review<span className="sr-only"> the draft “{subjectOf(item) || "untitled"}”</span>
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
    </div>
  );
}
