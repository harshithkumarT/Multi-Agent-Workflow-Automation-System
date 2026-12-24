"use client";

import { useId, useRef, useState } from "react";
import { api, ApiError, errorMessage } from "@/lib/api";
import type { TaskOut } from "@/lib/types";

const MAX_PROMPT = 4000;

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
      if (error instanceof ApiError && error.fields && Object.keys(error.fields).length > 0) {
        setFields(error.fields);
      } else {
        setFormError(errorMessage(error));
      }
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
      aria-labelledby={`${id}-title`}
      className="space-y-4 rounded-lg border border-slate-200 bg-white p-5"
    >
      <h2 id={`${id}-title`} className="text-lg font-semibold text-slate-900">
        New task
      </h2>
      <div>
        <label htmlFor={`${id}-prompt`} className="block text-sm font-medium text-slate-800">
          What should the agents do?
        </label>
        <textarea
          id={`${id}-prompt`}
          name="prompt"
          rows={4}
          maxLength={MAX_PROMPT}
          value={prompt}
          onChange={(event) => {
            setPrompt(event.target.value);
            edited();
          }}
          placeholder="For example: Research the three most popular open-source vector databases and email me a comparison."
          aria-invalid={promptError ? true : undefined}
          aria-describedby={`${id}-prompt-count${promptError ? ` ${id}-prompt-error` : ""}`}
          className="mt-1 block w-full rounded border border-slate-300 px-3 py-2 text-slate-900 aria-invalid:border-red-600"
        />
        <div className="mt-1 flex justify-between gap-4 text-sm">
          <span id={`${id}-prompt-error`} className="text-red-700">
            {promptError}
          </span>
          <span id={`${id}-prompt-count`} className="shrink-0 text-slate-600">
            {prompt.length} / {MAX_PROMPT} characters
          </span>
        </div>
      </div>
      <div>
        <label htmlFor={`${id}-recipient`} className="block text-sm font-medium text-slate-800">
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
          className="mt-1 block w-full rounded border border-slate-300 px-3 py-2 text-slate-900 aria-invalid:border-red-600"
        />
        <p id={`${id}-recipient-hint`} className="mt-1 text-sm text-slate-600">
          Nothing is sent until you approve the draft. The address cannot be changed after you
          submit.
        </p>
        {recipientError && (
          <p id={`${id}-recipient-error`} className="mt-1 text-sm text-red-700">
            {recipientError}
          </p>
        )}
      </div>
      {formError && (
        <p role="alert" className="rounded border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-800">
          {formError}
        </p>
      )}
      <button
        type="submit"
        disabled={pending}
        className="rounded bg-blue-700 px-4 py-2 font-medium text-white hover:bg-blue-800 disabled:cursor-not-allowed disabled:opacity-60"
      >
        {pending ? "Submitting…" : "Submit task"}
      </button>
    </form>
  );
}
