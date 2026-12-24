"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { Empty, ErrorNotice, Loading } from "@/components/Notice";
import RelativeTime from "@/components/RelativeTime";
import { api, errorMessage } from "@/lib/api";
import { excerpt } from "@/lib/format";
import { str } from "@/lib/payload";
import type { ApprovalItem } from "@/lib/types";

// The headline is model-written: shown only if it is really text.
function describe(item: ApprovalItem) {
  if (item.kind === "clarification") {
    const question = str(item.payload.question);
    return {
      label: "Question from the agents",
      headline: question ?? "(question not recorded)",
      verb: "asked",
      action: "Answer",
      actionFor: ` the question “${excerpt(question ?? "untitled")}”`,
    };
  }
  const subject = str(item.payload.email_subject);
  return {
    label: "Email to approve",
    headline: subject ?? "(no subject)",
    verb: "drafted",
    action: "Review",
    actionFor: ` the draft “${subject ?? "untitled"}”`,
  };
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
        <Empty title="Nothing needs you">
          Finished drafts and questions from the agents appear here.
        </Empty>
      )}
      {items !== null && items.length > 0 && (
        <>
          <ul className="border-y border-line [&>li+li]:border-t [&>li+li]:border-line">
            {items.map((item) => {
              const { label, headline, verb, action, actionFor } = describe(item);
              return (
                <li
                  key={item.id}
                  className="flex flex-col gap-3 py-5 sm:flex-row sm:items-center sm:gap-6"
                >
                  <div className="min-w-0 flex-1">
                    <p
                      className={`text-sm ${item.kind === "clarification" ? "text-accent" : "text-muted"}`}
                    >
                      {label}
                    </p>
                    <p className="font-medium break-words">{headline}</p>
                    <p className="mt-0.5 truncate text-[0.9375rem] text-muted">
                      <span className="sr-only">Task: </span>
                      {excerpt(item.task_prompt, 160)}
                    </p>
                    <p className="mt-0.5 text-sm break-words text-muted">
                      To {item.recipient_email}, {verb} <RelativeTime iso={item.created_at} />
                    </p>
                  </div>
                  <Link
                    href={`/tasks/${item.task_id}`}
                    className="btn btn-secondary shrink-0 self-start sm:self-center"
                  >
                    {action}
                    <span className="sr-only">{actionFor}</span>
                  </Link>
                </li>
              );
            })}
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
