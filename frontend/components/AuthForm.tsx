"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useId, useState } from "react";
import { api, ApiError, formErrors, safeNextPath } from "@/lib/api";

type Mode = "login" | "register";

const COPY = {
  login: {
    title: "Log in to AgentFlow",
    submit: "Log in",
    pending: "Logging in…",
    switchText: "No account yet?",
    switchLink: "Create one",
    switchHref: "/register",
  },
  register: {
    title: "Create your AgentFlow account",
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
    <div className="mx-auto w-full max-w-sm px-4 py-16">
      <h1 className="text-2xl font-semibold text-slate-900">{copy.title}</h1>
      <form onSubmit={onSubmit} className="mt-8 space-y-5" aria-busy={pending}>
        <div>
          <label htmlFor={`${id}-email`} className="block text-sm font-medium text-slate-800">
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
            className="mt-1 block w-full rounded border border-slate-300 bg-white px-3 py-2 text-slate-900 aria-invalid:border-red-600"
          />
          {emailError && (
            <p id={`${id}-email-error`} className="mt-1 text-sm text-red-700">
              {emailError}
            </p>
          )}
        </div>
        <div>
          <label htmlFor={`${id}-password`} className="block text-sm font-medium text-slate-800">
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
            className="mt-1 block w-full rounded border border-slate-300 bg-white px-3 py-2 text-slate-900 aria-invalid:border-red-600"
          />
          {mode === "register" && (
            <p id={`${id}-password-hint`} className="mt-1 text-sm text-slate-600">
              At least {MIN_PASSWORD} characters.
            </p>
          )}
          {passwordError && (
            <p id={`${id}-password-error`} className="mt-1 text-sm text-red-700">
              {passwordError}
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
          className="w-full rounded bg-blue-700 px-4 py-2 font-medium text-white hover:bg-blue-800 disabled:cursor-not-allowed disabled:opacity-60"
        >
          {pending ? copy.pending : copy.submit}
        </button>
      </form>
      <p className="mt-6 text-sm text-slate-700">
        {copy.switchText}{" "}
        <Link href={copy.switchHref} className="font-medium text-blue-700 underline">
          {copy.switchLink}
        </Link>
      </p>
    </div>
  );
}
