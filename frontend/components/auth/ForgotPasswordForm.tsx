"use client";

import { useLayoutEffect, useState } from "react";
import { api } from "@/lib/api";
import { emailProblem, useAuthForm } from "@/lib/useAuthForm";
import { AuthHeading, AuthLink, EmailField, FormAlert, SubmitButton } from "./AuthUi";

export default function ForgotPasswordForm() {
  const [email, setEmail] = useState("");
  const [sent, setSent] = useState(false);
  const { formRef, pending, fields, formError, setField, submit } = useAuthForm(["email"]);

  // Coming back to this page offers the form again.
  useLayoutEffect(() => () => setSent(false), []);

  const back = (
    <AuthLink href="/login" className="link text-link">
      Back to sign in
    </AuthLink>
  );

  if (sent) {
    return (
      <>
        <AuthHeading takeFocus>Check your email.</AuthHeading>
        <p className="rise mt-14 text-center text-balance [--i:2]">
          If that address has an account, a reset link is on its way. It expires in 30 minutes.
        </p>
        <p className="rise mt-8 text-center [--i:3]">{back}</p>
      </>
    );
  }

  return (
    <>
      <AuthHeading>Reset your password.</AuthHeading>
      <p className="rise mt-14 text-center text-muted [--i:2]">Enter your email and we’ll send you a link.</p>
      <form
        ref={formRef}
        noValidate
        aria-busy={pending}
        className="auth-form mt-8"
        onSubmit={(event) => {
          const problem = emailProblem(email);
          return submit(event, problem ? { email: problem } : {}, async () => {
            await api.forgotPassword(email);
            setSent(true);
          });
        }}
      >
        <div className="rise [--i:3]">
          <EmailField
            label="Email"
            name="email"
            autoComplete="email"
            first
            value={email}
            onChange={(value) => {
              setEmail(value);
              setField("email", null);
            }}
            error={fields.email}
          />
        </div>
        <div className="rise mt-1 [--i:4]">
          <SubmitButton pending={pending}>Send Reset Link</SubmitButton>
        </div>
        <FormAlert>{formError}</FormAlert>
      </form>
      <p className="rise mt-3 text-center [--i:5]">{back}</p>
    </>
  );
}
