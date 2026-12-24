"use client";

import { useId, useRef, useState } from "react";
import { api, formErrors } from "@/lib/api";
import type { TaskOut } from "@/lib/types";

const MAX_PROMPT = 4000;
// The counter is shown once the limit is in sight; screen readers always have it.
const SHOW_COUNT_FROM = 3200;

/** The prompt field, for controls elsewhere on the page that move focus to it. */
export const PROMPT_FIELD_ID = "new-task-prompt";

export default function TaskForm({ onCreated }: { onCreated(task: TaskOut): void }) {
  const id = useId();
  const [prompt, setPrompt] = useState("");
  const [recipient, setRecipient] = useState("");
  const [pending, setPending] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [fields, setFields] = useState<Record<string, string>>({});
  // One key per distinct request: a retry after a lost response returns the task the
  // first attempt created instead of starting a second one.
  const idempotencyKey = useRef<string | null>(null);

  function edited() {
    idempotencyKey.current = null;
  }

  async function onSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmed = prompt.trim();
    const localFields: Record<string, string> = {};
    if (!trimmed) localFields.prompt = "Describe what you want done.";
    if (!recipient.trim()) localFields.recipient_email = "Enter the address the email goes to.";
    setFields(localFields);
    setFormError(null);
    if (Object.keys(localFields).length > 0) return;

    idempotencyKey.current ??= crypto.randomUUID();
    setPending(true);
    try {
      const task = await api.createTask(
        { prompt: trimmed, recipient_email: recipient.trim() },
        idempotencyKey.current,
      );
      idempotencyKey.current = null;
      setPrompt("");
      setRecipient("");
      onCreated(task);
    } catch (error) {
      const split = formErrors(error, ["prompt", "recipient_email"]);
      setFields(split.fields);
      setFormError(split.formError);
    } finally {
      setPending(false);
    }
  }

  const promptError = fields.prompt;
  const recipientError = fields.recipient_email;

  return (
    <form
      onSubmit={onSubmit}
      noValidate
      aria-busy={pending}
      aria-label="New task"
      className="space-y-6"
    >
      <div>
        <label htmlFor={PROMPT_FIELD_ID} className="field-label">
          What should the agents do?
        </label>
        <textarea
          id={PROMPT_FIELD_ID}
          name="prompt"
          rows={5}
          maxLength={MAX_PROMPT}
          value={prompt}
          onChange={(event) => {
            setPrompt(event.target.value);
            edited();
          }}
          placeholder="Compare the three most popular open-source vector databases and email me a summary."
          aria-invalid={promptError ? true : undefined}
          aria-describedby={`${id}-prompt-count${promptError ? ` ${id}-prompt-error` : ""}`}
          className="field resize-y px-4 py-3 text-lg leading-relaxed"
        />
        <div className="flex justify-between gap-4 text-sm">
          <span id={`${id}-prompt-error`} className={promptError ? "field-error" : undefined}>
            {promptError}
          </span>
          <span
            id={`${id}-prompt-count`}
            className={prompt.length >= SHOW_COUNT_FROM ? "field-hint shrink-0 tabular-nums" : "sr-only"}
          >
            {prompt.length} / {MAX_PROMPT} characters
          </span>
        </div>
      </div>
      <div>
        <label htmlFor={`${id}-recipient`} className="field-label">
          Send the email to
        </label>
        <input
          id={`${id}-recipient`}
          name="recipient_email"
          type="email"
          autoComplete="email"
          value={recipient}
          onChange={(event) => {
            setRecipient(event.target.value);
            edited();
          }}
          aria-invalid={recipientError ? true : undefined}
          aria-describedby={`${id}-recipient-hint${recipientError ? ` ${id}-recipient-error` : ""}`}
          className="field max-w-md"
        />
        <p id={`${id}-recipient-hint`} className="field-hint">
          Nothing is sent until you approve it. The address can’t be changed later.
        </p>
        {recipientError && (
          <p id={`${id}-recipient-error`} className="field-error">
            {recipientError}
          </p>
        )}
      </div>
      {formError && (
        <p role="alert" className="callout text-bad">
          {formError}
        </p>
      )}
      <button
        type="submit"
        disabled={pending}
        className="btn btn-primary"
      >
        {pending ? "Submitting…" : "Submit task"}
      </button>
    </form>
  );
}
