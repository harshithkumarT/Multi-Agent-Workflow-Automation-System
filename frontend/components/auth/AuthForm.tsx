"use client";

import { useRouter } from "next/navigation";
import { useLayoutEffect, useState } from "react";
import { api, safeNextPath } from "@/lib/api";
import { emailProblem, newPasswordProblems, useAuthForm, type FieldErrors } from "@/lib/useAuthForm";
import {
  AuthHeading,
  AuthLink,
  EmailField,
  FormAlert,
  NewPasswordFields,
  PasswordField,
  SubmitButton,
} from "./AuthUi";

type Mode = "login" | "register";

const COPY = {
  login: {
    title: "Sign in to your account.",
    submit: "Sign In",
    switchText: "No account yet?",
    switchLink: "Create one",
    switchHref: "/register",
  },
  register: {
    title: "Create your account.",
    submit: "Create Account",
    switchText: "Already have an account?",
    switchLink: "Sign in",
    switchHref: "/login",
  },
} as const;

export default function AuthForm({ mode }: { mode: Mode }) {
  const copy = COPY[mode];
  const router = useRouter();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [registeredAs, setRegisteredAs] = useState<string | null>(null);
  const { formRef, pending, fields, formError, setField, submit } = useAuthForm([
    "email",
    "password",
    "confirm",
  ]);

  // Next keeps a hidden page's state after a navigation; no password may stay in it.
  useLayoutEffect(
    () => () => {
      setPassword("");
      setConfirm("");
    },
    [],
  );

  function problems(): FieldErrors {
    const found = mode === "register" ? newPasswordProblems(password, confirm, "password") : {};
    if (!password) found.password = "Enter your password.";
    const badEmail = emailProblem(email);
    if (badEmail) found.email = badEmail;
    return found;
  }

  async function send() {
    // After a registration whose login then failed, a retry only signs in.
    if (mode === "register" && registeredAs !== email) {
      await api.register(email, password);
      setRegisteredAs(email);
    }
    await api.login(email, password);
    // Read at submit time rather than with useSearchParams, which would need a Suspense
    // boundary; the value is validated as a same-origin path.
    router.replace(safeNextPath(new URLSearchParams(window.location.search).get("next")));
    return "leaving" as const;
  }

  return (
    <>
      <AuthHeading>{copy.title}</AuthHeading>
      <form
        ref={formRef}
        noValidate
        aria-busy={pending}
        className="auth-form mt-20"
        onSubmit={(event) =>
          submit(event, problems(), send, (error) =>
            mode === "register" && error.status === 409
              ? { email: "That email has an account. Sign in instead." }
              : null,
          )
        }
      >
        <div className="rise [--i:2]">
          <EmailField
            label="Email"
            name="email"
            autoComplete={mode === "login" ? "username" : "email"}
            first
            value={email}
            onChange={(value) => {
              setEmail(value);
              setField("email", null);
            }}
            error={fields.email}
          />
        </div>
        <div className="rise [--i:3]">
          {mode === "register" ? (
            <NewPasswordFields
              name="password"
              label="Password"
              confirmLabel="Confirm Password"
              password={password}
              confirm={confirm}
              onPassword={setPassword}
              onConfirm={setConfirm}
              fields={fields}
              setField={setField}
            />
          ) : (
            <PasswordField
              label="Password"
              name="password"
              autoComplete="current-password"
              value={password}
              onChange={(value) => {
                setPassword(value);
                setField("password", null);
              }}
              error={fields.password}
              aside={
                <AuthLink href="/forgot-password" className="link text-link">
                  Forgot password?
                </AuthLink>
              }
            />
          )}
        </div>
        <div className="rise mt-1 [--i:4]">
          <SubmitButton pending={pending}>{copy.submit}</SubmitButton>
        </div>
        <FormAlert>{formError}</FormAlert>
      </form>
      <p className="rise mt-1 text-center text-lg text-muted [--i:5]">
        {copy.switchText}{" "}
        <AuthLink href={copy.switchHref} className="link text-link">
          {copy.switchLink} <span aria-hidden="true">→</span>
        </AuthLink>
      </p>
    </>
  );
}
