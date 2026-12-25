"use client";

import { useState } from "react";
import { api, ApiError, formErrors, notifyApprovalsChanged } from "./api";
import type { ApprovalKind, ApprovalOut, Decision } from "./types";

export const MAX_FEEDBACK = 2000;

export interface DecidedInfo {
  /** The approval that was decided (or found already decided), and what it asked for. */
  approvalId?: string;
  kind?: ApprovalKind;
  decision?: Decision;
  /** For an approved clarification: whether an answer was sent with it. */
  answered?: boolean;
  /** For changes_requested: false if the request was past the limit and ends the task. */
  withinLimit?: boolean;
  /** Someone (or something) decided first: the approval is no longer pending. */
  alreadyDecided?: boolean;
}

/** Sends the human's decision on an approval, and keeps its progress and errors. */
export function useDecision(approval: ApprovalOut, onDecided: (info?: DecidedInfo) => void) {
  const [inFlight, setInFlight] = useState<Decision | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [feedbackError, setFeedbackError] = useState<string | null>(null);
  const [closed, setClosed] = useState(false);

  /** `feedbackShown`: a feedback field is on screen, so its errors go next to it. */
  async function decide(
    decision: Decision,
    feedback: string | null,
    { feedbackShown = false, ...info }: { feedbackShown?: boolean } & DecidedInfo = {},
  ) {
    setError(null);
    setFeedbackError(null);
    setInFlight(decision);
    const about = { approvalId: approval.id, kind: approval.kind };
    try {
      await api.decideApproval(approval.id, { decision, feedback });
      setClosed(true);
      notifyApprovalsChanged();
      onDecided({ ...info, ...about, decision });
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setError("This was already decided");
        setClosed(true);
        notifyApprovalsChanged();
        onDecided({ ...about, alreadyDecided: true });
      } else {
        const split = formErrors(err, feedbackShown ? ["feedback"] : []);
        setFeedbackError(split.fields.feedback ?? null);
        setError(split.formError);
      }
    } finally {
      setInFlight(null);
    }
  }

  return { decide, inFlight, busy: inFlight !== null || closed, error, feedbackError, setFeedbackError };
}
