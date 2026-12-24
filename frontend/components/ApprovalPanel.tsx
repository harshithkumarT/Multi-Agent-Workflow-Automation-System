"use client";

import { useId, useState } from "react";
import { api, ApiError, errorMessage, notifyApprovalsChanged } from "@/lib/api";
import { formatDateTime } from "@/lib/format";
import type { ApprovalOut, Decision } from "@/lib/types";
import Markdown from "./Markdown";

const MAX_FEEDBACK = 2000;

type Step = "choose" | "changes" | "confirm-reject";

export interface DecidedInfo {
  decision?: Decision;
  /** Someone (or something) decided first: the panel's approval is no longer pending. */
  alreadyDecided?: boolean;
}

export default function ApprovalPanel({
  approval,
  recipientEmail,
  onDecided,
}: {
  approval: ApprovalOut;
  /** From the task: the only address the email can go to. */
  recipientEmail: string;
  onDecided(info?: DecidedInfo): void;
}) {
  const id = useId();
  const [step, setStep] = useState<Step>("choose");
  const [feedback, setFeedback] = useState("");
  const [inFlight, setInFlight] = useState<Decision | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [feedbackError, setFeedbackError] = useState<string | null>(null);
  const [closed, setClosed] = useState(false);

  const { email_subject: subject, email_body: body, report } = approval.payload;
  const busy = inFlight !== null || closed;

  async function decide(decision: Decision) {
    setError(null);
    setFeedbackError(null);
    const text = feedback.trim();
    if (decision === "changes_requested" && !text) {
      setFeedbackError("Describe the changes you want.");
      return;
    }
    setInFlight(decision);
    try {
      await api.decideApproval(approval.id, {
        decision,
        feedback: decision === "changes_requested" ? text : null,
      });
      setClosed(true);
      notifyApprovalsChanged();
      onDecided({ decision });
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setError("This was already decided");
        setClosed(true);
        notifyApprovalsChanged();
        onDecided({ alreadyDecided: true });
      } else if (err instanceof ApiError && err.fields?.feedback) {
        setFeedbackError(err.fields.feedback);
      } else {
        setError(errorMessage(err));
      }
    } finally {
      setInFlight(null);
    }
  }

  return (
    <section
      aria-labelledby={`${id}-title`}
      className="rounded-lg border-2 border-amber-400 bg-white p-5"
    >
      <h2 id={`${id}-title`} className="text-lg font-semibold text-slate-900">
        Approval needed: review the email before it is sent
      </h2>
      <p className="mt-1 text-sm text-slate-600">
        Drafted {formatDateTime(approval.created_at)}. Nothing is sent until you approve.
      </p>

      <dl className="mt-4 space-y-3 text-sm">
        <div>
          <dt className="font-medium text-slate-700">To</dt>
          <dd className="text-slate-900">{recipientEmail}</dd>
        </div>
        <div>
          <dt className="font-medium text-slate-700">Subject</dt>
          <dd className="text-slate-900">{subject || "(no subject)"}</dd>
        </div>
        <div>
          <dt className="font-medium text-slate-700">Body</dt>
          <dd className="mt-1 whitespace-pre-wrap break-words rounded border border-slate-200 bg-slate-50 p-3 text-slate-900">
            {body || "(empty)"}
          </dd>
        </div>
      </dl>

      {report && (
        <details className="mt-4">
          <summary className="cursor-pointer text-sm font-medium text-slate-800">Report</summary>
          <div className="mt-2 rounded border border-slate-200 p-3">
            <Markdown>{report}</Markdown>
          </div>
        </details>
      )}

      {step === "changes" && (
        <div className="mt-4">
          <label htmlFor={`${id}-feedback`} className="block text-sm font-medium text-slate-800">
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
            className="mt-1 block w-full rounded border border-slate-300 px-3 py-2 text-slate-900 aria-invalid:border-red-600"
          />
          <div className="mt-1 flex justify-between gap-4 text-sm">
            <span id={`${id}-feedback-error`} className="text-red-700">
              {feedbackError}
            </span>
            <span id={`${id}-feedback-count`} className="shrink-0 text-slate-600">
              {feedback.length} / {MAX_FEEDBACK} characters
            </span>
          </div>
        </div>
      )}

      {step === "confirm-reject" && (
        <p className="mt-4 rounded border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-900">
          Reject this draft? The email will not be sent and the task will end.
        </p>
      )}

      {error && (
        <p role="alert" className="mt-4 rounded border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-900">
          {error}
        </p>
      )}

      <div className="mt-4 flex flex-wrap gap-3">
        {step === "choose" && (
          <>
            <button
              type="button"
              onClick={() => decide("approved")}
              disabled={busy}
              className="rounded bg-green-700 px-4 py-2 text-sm font-medium text-white hover:bg-green-800 disabled:cursor-not-allowed disabled:opacity-60"
            >
              {inFlight === "approved" ? "Approving…" : "Approve and send"}
            </button>
            <button
              type="button"
              onClick={() => setStep("changes")}
              disabled={busy}
              className="rounded border border-slate-400 px-4 py-2 text-sm font-medium text-slate-900 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-60"
            >
              Request changes
            </button>
            <button
              type="button"
              onClick={() => setStep("confirm-reject")}
              disabled={busy}
              className="rounded border border-red-600 px-4 py-2 text-sm font-medium text-red-800 hover:bg-red-50 disabled:cursor-not-allowed disabled:opacity-60"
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
              className="rounded bg-blue-700 px-4 py-2 text-sm font-medium text-white hover:bg-blue-800 disabled:cursor-not-allowed disabled:opacity-60"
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
              className="rounded border border-slate-400 px-4 py-2 text-sm font-medium text-slate-900 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-60"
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
              className="rounded bg-red-700 px-4 py-2 text-sm font-medium text-white hover:bg-red-800 disabled:cursor-not-allowed disabled:opacity-60"
            >
              {inFlight === "rejected" ? "Rejecting…" : "Yes, reject"}
            </button>
            <button
              type="button"
              onClick={() => setStep("choose")}
              disabled={busy}
              className="rounded border border-slate-400 px-4 py-2 text-sm font-medium text-slate-900 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-60"
            >
              Keep reviewing
            </button>
          </>
        )}
      </div>
    </section>
  );
}
