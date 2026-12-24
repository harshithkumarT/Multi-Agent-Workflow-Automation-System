"use client";

import { useLayoutEffect, useState, useSyncExternalStore } from "react";
import { api } from "@/lib/api";
import { forgetResetToken, readResetToken } from "@/lib/resetToken";
import { newPasswordProblems, useAuthForm } from "@/lib/useAuthForm";
import { AuthHeading, AuthLink, FormAlert, NewPasswordFields, SubmitButton } from "./AuthUi";

// The token never changes while the page is open.
const subscribe = () => () => {};

export default function ResetPasswordForm() {
  // Undefined in the prerendered page, which cannot know it.
  const token = useSyncExternalStore(subscribe, readResetToken, () => undefined);
  const [result, setResult] = useState<"changed" | "expired" | null>(null);
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const { formRef, pending, fields, formError, setField, submit } = useAuthForm(["new_password", "confirm"]);

  useLayoutEffect(
    () => () => {
      setPassword("");
      setConfirm("");
    },
    [],
  );

  if (result === "changed") {
    return (
      <>
        <AuthHeading takeFocus>Password changed.</AuthHeading>
        <p className="rise mt-14 text-center [--i:2]">Sign in with your new password.</p>
        <div className="auth-form rise mt-8 [--i:3]">
          <AuthLink href="/login" className="btn btn-primary">
            Sign In
          </AuthLink>
        </div>
      </>
    );
  }

  if (token === undefined) return null;

  if (!token || result === "expired") {
    return (
      <>
        <AuthHeading takeFocus={result === "expired"}>This link has expired.</AuthHeading>
        <p className="rise mt-14 text-center text-balance [--i:2]">
          Reset links last 30 minutes and work once. Ask for a new one to continue.
        </p>
        <div className="auth-form rise mt-8 [--i:3]">
          <AuthLink href="/forgot-password" className="btn btn-primary">
            Send a New Link
          </AuthLink>
        </div>
      </>
    );
  }

  return (
    <>
      <AuthHeading>Choose a new password.</AuthHeading>
      <form
        ref={formRef}
        noValidate
        aria-busy={pending}
        className="auth-form mt-20"
        onSubmit={(event) =>
          submit(
            event,
            newPasswordProblems(password, confirm),
            async () => {
              await api.resetPassword(token, password);
              setResult("changed");
              forgetResetToken();
            },
            (error) => {
              if (error.status !== 400) return null;
              setResult("expired");
              forgetResetToken();
              return {};
            },
          )
        }
      >
        <div className="rise [--i:2]">
          <NewPasswordFields
            password={password}
            confirm={confirm}
            onPassword={setPassword}
            onConfirm={setConfirm}
            fields={fields}
            setField={setField}
            first
          />
        </div>
        <div className="rise mt-1 [--i:3]">
          <SubmitButton pending={pending}>Change Password</SubmitButton>
        </div>
        <FormAlert>{formError}</FormAlert>
      </form>
    </>
  );
}
