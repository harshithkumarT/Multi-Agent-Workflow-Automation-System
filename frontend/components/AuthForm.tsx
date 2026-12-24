"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useId, useState } from "react";
import { api, ApiError, formErrors, safeNextPath } from "@/lib/api";

type Mode = "login" | "register";

const COPY = {
  login: {
    title: "Log in",
    submit: "Log in",
    pending: "Logging in…",
    switchText: "No account yet?",
    switchLink: "Create one",
    switchHref: "/register",
  },
  register: {
    title: "Create an account",
    submit: "Create account",
    pending: "Creating account…",
    switchText: "Already have an account?",
    switchLink: "Log in",
    switchHref: "/login",
  },
} as const;

const MIN_PASSWORD = 8;
const MAX_PASSWORD = 128;

export default function AuthForm({ mode }: { mode: Mode }) {
  const copy = COPY[mode];
  const router = useRouter();
  const id = useId();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [pending, setPending] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [fields, setFields] = useState<Record<string, string>>({});
  const [registeredAs, setRegisteredAs] = useState<string | null>(null);

  async function onSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setPending(true);
    setFormError(null);
    setFields({});
    try {
      // After a registration whose login then failed, a retry only logs in.
      if (mode === "register" && registeredAs !== email) {
        await api.register(email, password);
        setRegisteredAs(email);
      }
      await api.login(email, password);
      // Read at submit time rather than with useSearchParams, which would need a
      // Suspense boundary; the value is validated as a same-origin path.
      router.replace(safeNextPath(new URLSearchParams(window.location.search).get("next")));
      // Leave the button disabled while the next page loads.
    } catch (error) {
      if (mode === "register" && error instanceof ApiError && error.status === 409) {
        setFields({ email: "An account with this email already exists. Log in instead." });
      } else {
        const split = formErrors(error, ["email", "password"]);
        setFields(split.fields);
        setFormError(split.formError);
      }
      setPending(false);
    }
  }

  const emailError = fields.email;
  const passwordError = fields.password;

  return (
    <div className="m-auto w-full max-w-[26.25rem] px-5 py-16">
      <p className="text-muted">AgentFlow</p>
      <h1 className="title mt-1">{copy.title}</h1>
      <form onSubmit={onSubmit} className="mt-8 space-y-6" aria-busy={pending}>
        <div>
          <label htmlFor={`${id}-email`} className="field-label">
            Email
          </label>
          <input
            id={`${id}-email`}
            name="email"
            type="email"
            autoComplete="email"
            required
            value={email}
            onChange={(event) => setEmail(event.target.value)}
            aria-invalid={emailError ? true : undefined}
            aria-describedby={emailError ? `${id}-email-error` : undefined}
            className="field"
          />
          {emailError && (
            <p id={`${id}-email-error`} className="field-error">
              {emailError}
            </p>
          )}
        </div>
        <div>
          <label htmlFor={`${id}-password`} className="field-label">
            Password
          </label>
          <input
            id={`${id}-password`}
            name="password"
            type="password"
            autoComplete={mode === "login" ? "current-password" : "new-password"}
            required
            minLength={mode === "register" ? MIN_PASSWORD : undefined}
            maxLength={MAX_PASSWORD}
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            aria-invalid={passwordError ? true : undefined}
            aria-describedby={
              [mode === "register" ? `${id}-password-hint` : null, passwordError ? `${id}-password-error` : null]
                .filter(Boolean)
                .join(" ") || undefined
            }
            className="field"
          />
          {mode === "register" && (
            <p id={`${id}-password-hint`} className="field-hint">
              At least {MIN_PASSWORD} characters.
            </p>
          )}
          {passwordError && (
            <p id={`${id}-password-error`} className="field-error">
              {passwordError}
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
          className="btn btn-primary w-full"
        >
          {pending ? copy.pending : copy.submit}
        </button>
      </form>
      <p className="mt-6 text-[0.9375rem] text-muted">
        {copy.switchText}{" "}
        <Link href={copy.switchHref} className="link text-ink">
          {copy.switchLink}
        </Link>
      </p>
    </div>
  );
}
