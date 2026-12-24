import { useLayoutEffect, useRef, useState } from "react";
import { ApiError, errorMessage, formErrors } from "./api";

// The backend's limits (backend/src/app/schemas.py).
const MIN_PASSWORD = 8;
const MAX_PASSWORD = 128;
export const PASSWORD_RULE = `${MIN_PASSWORD} to ${MAX_PASSWORD} characters`;

/** Counts characters as the backend does, not UTF-16 units. */
export function passwordFits(password: string): boolean {
  const length = [...password].length;
  return length >= MIN_PASSWORD && length <= MAX_PASSWORD;
}

export type FieldErrors = Record<string, string>;

export function emailProblem(email: string): string | null {
  if (!email) return "Enter your email address.";
  return /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email) ? null : FIELD_MESSAGES.email;
}

/** Problems with a new password and its confirmation, keyed by field name. */
export function newPasswordProblems(
  password: string,
  confirm: string,
  name = "new_password",
): FieldErrors {
  const problems: FieldErrors = {};
  if (!passwordFits(password)) problems[name] = FIELD_MESSAGES.new_password;
  if (!confirm) problems.confirm = "Enter the password again.";
  else if (confirm !== password) problems.confirm = MISMATCH;
  return problems;
}

export const MISMATCH = "The passwords don’t match.";

// What a validation error on each field means, in place of the validator's own wording.
const FIELD_MESSAGES: FieldErrors = {
  email: "Enter a valid email address.",
  password: `Use ${PASSWORD_RULE}.`,
  current_password: "The current password is incorrect.",
  new_password: `Use ${PASSWORD_RULE}.`,
};

function formMessage(error: unknown): string {
  if (!(error instanceof ApiError)) return errorMessage(error);
  if (error.status === 0) return "Could not reach the server. Try again.";
  if (error.status === 429) return "Too many attempts. Try again in a few minutes.";
  if (error.status >= 500) return "Something went wrong on our side. Try again.";
  return /[.!?]$/.test(error.message) ? error.message : `${error.message}.`;
}

/**
 * The submit cycle the password and login forms share. `names` are the form's inputs, in
 * order: the first one with an error takes the focus.
 */
export function useAuthForm(names: readonly string[]) {
  const formRef = useRef<HTMLFormElement>(null);
  const busy = useRef(false);
  const [pending, setPending] = useState(false);
  const [fields, setFields] = useState<FieldErrors>({});
  const [formError, setFormError] = useState<string | null>(null);

  function release() {
    busy.current = false;
    setPending(false);
  }

  // Next keeps a page's state while it is hidden after a navigation; start clean on return.
  useLayoutEffect(
    () => () => {
      release();
      setFields({});
      setFormError(null);
    },
    [],
  );

  function setField(name: string, message: string | null) {
    setFields((current) => {
      if ((current[name] ?? null) === message) return current;
      const next = { ...current };
      if (message) next[name] = message;
      else delete next[name];
      return next;
    });
  }

  function fail(errors: FieldErrors, message: string | null) {
    setFields(errors);
    setFormError(message);
    const first = names.find((name) => errors[name]);
    const input = first && formRef.current?.elements.namedItem(first);
    if (input instanceof HTMLInputElement) input.focus();
  }

  /**
   * `problems` are found before sending. `action` may return "leaving" to stay pending
   * while the next page loads. `explain` turns an error it knows into field errors.
   */
  async function submit(
    event: React.FormEvent<HTMLFormElement>,
    problems: FieldErrors,
    action: () => Promise<"leaving" | void>,
    explain?: (error: ApiError) => FieldErrors | null,
  ) {
    event.preventDefault();
    if (busy.current) return;
    if (Object.keys(problems).length > 0) return fail(problems, null);
    busy.current = true;
    setPending(true);
    setFields({});
    setFormError(null);
    try {
      if ((await action()) !== "leaving") release();
    } catch (error) {
      release();
      const known = error instanceof ApiError ? explain?.(error) : null;
      if (known) return fail(known, null);
      const { fields: raw, formError: message } = formErrors(error, names);
      fail(
        Object.fromEntries(Object.keys(raw).map((name) => [name, FIELD_MESSAGES[name] ?? raw[name]])),
        message && formMessage(error),
      );
    }
  }

  return { formRef, pending, fields, formError, setField, submit };
}
