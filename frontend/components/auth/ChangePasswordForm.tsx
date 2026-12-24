"use client";

import { useLayoutEffect, useState } from "react";
import { api } from "@/lib/api";
import { newPasswordProblems, useAuthForm } from "@/lib/useAuthForm";
import { FormAlert, NewPasswordFields, PasswordField, SubmitButton } from "./AuthUi";

export default function ChangePasswordForm() {
  const [current, setCurrent] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [changed, setChanged] = useState(false);
  const { formRef, pending, fields, formError, setField, submit } = useAuthForm([
    "current_password",
    "new_password",
    "confirm",
  ]);

  function clear() {
    setCurrent("");
    setPassword("");
    setConfirm("");
  }

  // Next keeps a hidden page's state after a navigation; no password may stay in it.
  useLayoutEffect(
    () => () => {
      clear();
      setChanged(false);
    },
    [],
  );

  return (
    <form
      ref={formRef}
      noValidate
      aria-busy={pending}
      aria-labelledby="change-password"
      className="mt-6 max-w-[23.75rem]"
      onSubmit={(event) => {
        setChanged(false);
        const problems = newPasswordProblems(password, confirm);
        if (!current) problems.current_password = "Enter your current password.";
        return submit(
          event,
          problems,
          async () => {
            await api.changePassword(current, password);
            clear();
            setChanged(true);
          },
          (error) =>
            error.status === 400 ? { current_password: "The current password is incorrect." } : null,
        );
      }}
    >
      <div className="space-y-2">
        <PasswordField
          label="Current password"
          name="current_password"
          autoComplete="current-password"
          value={current}
          onChange={(value) => {
            setCurrent(value);
            setField("current_password", null);
          }}
          error={fields.current_password}
        />
        <NewPasswordFields
          password={password}
          confirm={confirm}
          onPassword={setPassword}
          onConfirm={setConfirm}
          fields={fields}
          setField={setField}
        />
        <SubmitButton pending={pending}>Change password</SubmitButton>
      </div>
      <FormAlert>{formError}</FormAlert>
      <div role="status">
        {changed && <p className="callout event-in -mt-6">Your password has been changed.</p>}
      </div>
    </form>
  );
}
