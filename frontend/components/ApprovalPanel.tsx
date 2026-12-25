"use client";

import { useId, useState } from "react";
import { agentLabel, formatDateTime } from "@/lib/format";
import { concernsOf } from "@/lib/payload";
import type { ApprovalOut, Decision } from "@/lib/types";
import { type DecidedInfo, useDecision } from "@/lib/useDecision";
import FeedbackField from "./FeedbackField";
import Markdown from "./Markdown";

type Step = "choose" | "changes" | "confirm-reject";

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
  const { decide: send, inFlight, busy, error, feedbackError, setFeedbackError } = useDecision(
    approval,
    onDecided,
  );

  // Model-written: render only what is really text.
  const text = (value: unknown) => (typeof value === "string" ? value : "");
  const subject = text(approval.payload.email_subject);
  const body = text(approval.payload.email_body);
  const report = text(approval.payload.report);
  const concerns = concernsOf(approval.payload);
  const remaining = maxChangeRequests - changeRequestCount;
  const canRequestChanges = remaining > 0;

  function decide(decision: Decision) {
    const feedbackText = feedback.trim();
    if (decision === "changes_requested" && !feedbackText) {
      setFeedbackError("Describe the changes you want.");
      return;
    }
    send(decision, decision === "changes_requested" ? feedbackText : null, {
      feedbackShown: step === "changes",
      withinLimit: canRequestChanges,
    });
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

      {concerns.length > 0 && (
        <section aria-labelledby={`${id}-concerns`} className="mt-6 border-t border-line pt-5">
          <h3 id={`${id}-concerns`} className="font-medium">
            What the agents were unsure about
          </h3>
          <ul className="mt-3 max-w-[68ch] space-y-3 text-[0.9375rem]">
            {concerns.map((concern, index) => (
              <li key={index} className="border-l border-control pl-4">
                <p className="break-words whitespace-pre-wrap">{concern.text}</p>
                {concern.source && (
                  <p className="text-sm text-muted">
                    Raised by the {agentLabel(concern.source).toLowerCase()}
                  </p>
                )}
              </li>
            ))}
          </ul>
        </section>
      )}

      <div className="mt-6 border-t border-line pt-6">
        {step === "changes" && (
          <FeedbackField
            id={`${id}-feedback`}
            label="What should change? (required)"
            value={feedback}
            onChange={setFeedback}
            required
            disabled={busy}
            error={feedbackError}
          />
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
