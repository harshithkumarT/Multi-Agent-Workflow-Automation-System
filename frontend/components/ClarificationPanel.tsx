"use client";

import { useId, useState } from "react";
import { str, strings } from "@/lib/payload";
import type { ApprovalOut } from "@/lib/types";
import { type DecidedInfo, useDecision } from "@/lib/useDecision";
import FeedbackField from "./FeedbackField";
import PlanList from "./PlanList";

/** The planner's question: answer it, let the agents go on without an answer, or stop. */
export default function ClarificationPanel({
  approval,
  onDecided,
}: {
  approval: ApprovalOut;
  onDecided(info?: DecidedInfo): void;
}) {
  const id = useId();
  const [answer, setAnswer] = useState("");
  const [confirmStop, setConfirmStop] = useState(false);
  // Which approval is being sent: both the answer and "continue" are `approved`.
  const [sendingAnswer, setSendingAnswer] = useState(false);
  const { decide, inFlight, busy, error, feedbackError, setFeedbackError } = useDecision(
    approval,
    onDecided,
  );

  // Model-written: render only what is really text.
  const question = str(approval.payload.question);
  const plan = strings(approval.payload.plan);
  const assumptions = strings(approval.payload.assumptions);

  function sendAnswer() {
    const text = answer.trim();
    if (!text) {
      setFeedbackError("Write your answer, or let the agents continue without one.");
      return;
    }
    setSendingAnswer(true);
    decide("approved", text, { feedbackShown: true, answered: true });
  }

  function carryOn() {
    // The agents ask once, so a typed answer must not be dropped by the other button.
    if (answer.trim()) {
      setFeedbackError("You have typed an answer. Send it, or clear the box to continue without one.");
      return;
    }
    setSendingAnswer(false);
    decide("approved", null, { feedbackShown: true, answered: false });
  }

  return (
    <section
      aria-labelledby={`${id}-title`}
      className="mt-10 rounded-[0.625rem] border border-accent p-5 sm:p-8"
    >
      <h2 id={`${id}-title`} className="text-[0.9375rem] font-medium text-accent">
        The agents have a question before they start
      </h2>
      <p className="mt-2 max-w-[60ch] text-xl leading-snug font-semibold tracking-tight break-words whitespace-pre-wrap">
        {question ?? "The question was not recorded."}
      </p>

      {(plan.length > 0 || assumptions.length > 0) && (
        <div className="mt-6 space-y-5 border-t border-line pt-5 text-[0.9375rem]">
          <PlanList plan={plan} assumptions={assumptions} />
        </div>
      )}

      <div className="mt-6 border-t border-line pt-6">
        {confirmStop ? (
          <p className="mb-5">Stop this task? No research is done and no email is sent.</p>
        ) : (
          <FeedbackField
            id={`${id}-answer`}
            label="Your answer"
            value={answer}
            onChange={setAnswer}
            disabled={busy}
            error={feedbackError}
          />
        )}

        {error && (
          <p role="alert" className="callout mb-5 text-bad">
            {error}
          </p>
        )}

        <div className="flex flex-wrap items-center gap-3">
          {confirmStop ? (
            <>
              <button
                type="button"
                onClick={() => decide("rejected", null)}
                disabled={busy}
                className="btn btn-danger btn-danger-confirm"
              >
                {inFlight === "rejected" ? "Stopping…" : "Yes, stop the task"}
              </button>
              <button
                type="button"
                onClick={() => setConfirmStop(false)}
                disabled={busy}
                className="btn btn-quiet"
              >
                Back to the question
              </button>
            </>
          ) : (
            <>
              <button type="button" onClick={sendAnswer} disabled={busy} className="btn btn-primary">
                {inFlight === "approved" && sendingAnswer ? "Sending…" : "Send answer"}
              </button>
              <button type="button" onClick={carryOn} disabled={busy} className="btn btn-secondary">
                {inFlight === "approved" && !sendingAnswer
                  ? "Continuing…"
                  : assumptions.length > 0
                    ? "Continue with these assumptions"
                    : "Continue without an answer"}
              </button>
              <button
                type="button"
                onClick={() => setConfirmStop(true)}
                disabled={busy}
                className="btn btn-danger"
              >
                Stop the task
              </button>
            </>
          )}
        </div>
      </div>
    </section>
  );
}
