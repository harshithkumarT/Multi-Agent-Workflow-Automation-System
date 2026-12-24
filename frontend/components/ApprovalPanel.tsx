"use client";

import { useId, useState } from "react";
import { api, ApiError, formErrors, notifyApprovalsChanged } from "@/lib/api";
import { formatDateTime } from "@/lib/format";
import type { ApprovalOut, Decision } from "@/lib/types";
import Markdown from "./Markdown";

const MAX_FEEDBACK = 2000;
// The counter is shown once the limit is in sight; screen readers always have it.
const SHOW_COUNT_FROM = 1600;

type Step = "choose" | "changes" | "confirm-reject";

export interface DecidedInfo {
  /** The approval this panel decided (or found already decided). */
  approvalId?: string;
  decision?: Decision;
  /** For changes_requested: false if the request was past the limit and ends the task. */
  withinLimit?: boolean;
  /** Someone (or something) decided first: the panel's approval is no longer pending. */
  alreadyDecided?: boolean;
}

export default function ApprovalPanel({
  approval,
  recipientEmail,
  changeRequestCount,
  maxChangeRequests,
  onDecided,
}: {
  approval: ApprovalOut;
  /** From the task: the only address the email can go to. */
  recipientEmail: string;
  /** Change requests already made on this task, and how many the workflow accepts. */
  changeRequestCount: number;
  maxChangeRequests: number;
  onDecided(info?: DecidedInfo): void;
}) {
  const id = useId();
  const [step, setStep] = useState<Step>("choose");
  const [feedback, setFeedback] = useState("");
  const [inFlight, setInFlight] = useState<Decision | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [feedbackError, setFeedbackError] = useState<string | null>(null);
  const [closed, setClosed] = useState(false);

  // Model-written: render only what is really text.
  const text = (value: unknown) => (typeof value === "string" ? value : "");
  const subject = text(approval.payload.email_subject);
  const body = text(approval.payload.email_body);
  const report = text(approval.payload.report);
  const busy = inFlight !== null || closed;
  const remaining = maxChangeRequests - changeRequestCount;
  const canRequestChanges = remaining > 0;

  async function decide(decision: Decision) {
    setError(null);
    setFeedbackError(null);
    const feedbackText = feedback.trim();
    if (decision === "changes_requested" && !feedbackText) {
      setFeedbackError("Describe the changes you want.");
      return;
    }
    setInFlight(decision);
    try {
      await api.decideApproval(approval.id, {
        decision,
        feedback: decision === "changes_requested" ? feedbackText : null,
      });
      setClosed(true);
      notifyApprovalsChanged();
      onDecided({ approvalId: approval.id, decision, withinLimit: canRequestChanges });
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setError("This was already decided");
        setClosed(true);
        notifyApprovalsChanged();
        onDecided({ approvalId: approval.id, alreadyDecided: true });
      } else {
        const split = formErrors(err, step === "changes" ? ["feedback"] : []);
        setFeedbackError(split.fields.feedback ?? null);
        setError(split.formError);
      }
    } finally {
      setInFlight(null);
    }
  }

  return (
    <section
      aria-labelledby={`${id}-title`}
      className="mt-10 rounded-[0.625rem] border border-accent p-5 sm:p-8"
    >
      <h2 id={`${id}-title`} className="text-xl font-semibold tracking-tight">
        Review this email before it is sent
      </h2>

      <dl className="mt-6 max-w-[68ch] space-y-1 text-[0.9375rem]">
        <div className="flex gap-3">
          <dt className="w-16 shrink-0 text-muted">To</dt>
          <dd className="min-w-0 break-words">{recipientEmail}</dd>
        </div>
        <div className="flex gap-3">
          <dt className="w-16 shrink-0 text-muted">Subject</dt>
          <dd className="min-w-0 font-medium break-words">{subject || "(no subject)"}</dd>
        </div>
        <div className="flex gap-3">
          <dt className="w-16 shrink-0 text-muted">Drafted</dt>
          <dd>{formatDateTime(approval.created_at)}</dd>
        </div>
        <div className="mt-5 border-t border-line pt-5">
          <dt className="sr-only">Body</dt>
          <dd className="text-base leading-relaxed break-words whitespace-pre-wrap">
            {body || "(empty)"}
          </dd>
        </div>
      </dl>

      {report && (
        <details className="mt-6 border-t border-line pt-3">
          <summary className="w-fit py-2 text-[0.9375rem] font-medium">Full report</summary>
          <div className="mt-3">
            <Markdown>{report}</Markdown>
          </div>
        </details>
      )}

      <div className="mt-6 border-t border-line pt-6">
        {step === "changes" && (
          <div className="mb-5 max-w-[68ch]">
            <label htmlFor={`${id}-feedback`} className="field-label">
              What should change? (required)
            </label>
            <textarea
              id={`${id}-feedback`}
              rows={4}
              required
              maxLength={MAX_FEEDBACK}
              value={feedback}
              onChange={(event) => setFeedback(event.target.value)}
              disabled={busy}
              aria-invalid={feedbackError ? true : undefined}
              aria-describedby={`${id}-feedback-count${feedbackError ? ` ${id}-feedback-error` : ""}`}
              className="field resize-y"
            />
            <div className="flex justify-between gap-4 text-sm">
              <span
                id={`${id}-feedback-error`}
                className={feedbackError ? "field-error" : undefined}
              >
                {feedbackError}
              </span>
              <span
                id={`${id}-feedback-count`}
                className={
                  feedback.length >= SHOW_COUNT_FROM ? "field-hint shrink-0 tabular-nums" : "sr-only"
                }
              >
                {feedback.length} / {MAX_FEEDBACK} characters
              </span>
            </div>
          </div>
        )}

        {step === "confirm-reject" && (
          <p className="mb-5">
            Reject this draft? The email will not be sent and the task will end.
          </p>
        )}

        {error && (
          <p role="alert" className="callout mb-5 text-bad">
            {error}
          </p>
        )}

        <div className="flex flex-wrap items-center gap-3">
          {step === "choose" && (
            <>
              <button
                type="button"
                onClick={() => decide("approved")}
                disabled={busy}
                className="btn btn-primary"
              >
                {inFlight === "approved" ? "Approving…" : "Approve and send"}
              </button>
              <button
                type="button"
                onClick={() => setStep("changes")}
                disabled={busy || !canRequestChanges}
                aria-describedby={`${id}-changes-limit`}
                className="btn btn-secondary"
              >
                Request changes
              </button>
              <button
                type="button"
                onClick={() => setStep("confirm-reject")}
                disabled={busy}
                className="btn btn-danger"
              >
                Reject
              </button>
            </>
          )}
          {step === "changes" && (
            <>
              <button
                type="button"
                onClick={() => decide("changes_requested")}
                disabled={busy}
                className="btn btn-primary"
              >
                {inFlight === "changes_requested" ? "Sending…" : "Send change request"}
              </button>
              <button
                type="button"
                onClick={() => {
                  setStep("choose");
                  setFeedbackError(null);
                }}
                disabled={busy}
                className="btn btn-quiet"
              >
                Back
              </button>
            </>
          )}
          {step === "confirm-reject" && (
            <>
              <button
                type="button"
                onClick={() => decide("rejected")}
                disabled={busy}
                className="btn btn-danger btn-danger-confirm"
              >
                {inFlight === "rejected" ? "Rejecting…" : "Yes, reject"}
              </button>
              <button
                type="button"
                onClick={() => setStep("choose")}
                disabled={busy}
                className="btn btn-quiet"
              >
                Keep reviewing
              </button>
            </>
          )}
        </div>

        {step !== "confirm-reject" && (
          <p
            id={`${id}-changes-limit`}
            className={remaining <= 1 ? "callout mt-5 font-medium" : "mt-4 text-sm text-muted"}
          >
            {!canRequestChanges
              ? `You have used all ${maxChangeRequests} change requests. Another request would end the task without sending, so this draft can only be approved or rejected.`
              : remaining === 1
                ? `This is your last change request (${maxChangeRequests} of ${maxChangeRequests}). After it, a revised draft can only be approved or rejected.`
                : `Change requests used: ${changeRequestCount} of ${maxChangeRequests}.`}
          </p>
        )}
      </div>
    </section>
  );
}
