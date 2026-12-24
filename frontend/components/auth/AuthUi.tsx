"use client";

import Link from "next/link";
import { useEffect, useId, useLayoutEffect, useRef, useState, ViewTransition } from "react";
import { MISMATCH, PASSWORD_RULE, passwordFits } from "@/lib/useAuthForm";

const SWAP = "auth";

/** Wraps a signed-out page, so that following an AuthLink cross-fades to the next one. */
export function AuthSwap({ children }: { children: React.ReactNode }) {
  const animation = { [SWAP]: "auth-swap", default: "none" };
  return (
    <ViewTransition enter={animation} exit={animation} default="none">
      <div>{children}</div>
    </ViewTransition>
  );
}

/** A link from one signed-out page to another. */
export function AuthLink(props: React.ComponentProps<typeof Link>) {
  return <Link {...props} transitionTypes={[SWAP]} />;
}

/** The line under the wordmark. `takeFocus`: it replaced a form the reader just submitted. */
export function AuthHeading({
  children,
  takeFocus = false,
}: {
  children: React.ReactNode;
  takeFocus?: boolean;
}) {
  const ref = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (takeFocus) ref.current?.focus();
  }, [takeFocus]);
  return (
    <h1 ref={ref} tabIndex={takeFocus ? -1 : undefined} className="rise text-center text-xl text-muted outline-none [--i:1]">
      {children}
    </h1>
  );
}

/** Focuses a page's first field, except where that would open an on-screen keyboard. */
function useDesktopFocus(ref: React.RefObject<HTMLInputElement | null>, enabled: boolean) {
  useEffect(() => {
    if (enabled && window.matchMedia("(min-width: 1024px)").matches) {
      ref.current?.focus({ preventScroll: true });
    }
  }, [ref, enabled]);
}

/** Every field in these forms is required; `required` on the input says so to screen readers. */
function FieldLabel({ htmlFor, children }: { htmlFor: string; children: React.ReactNode }) {
  return (
    <label htmlFor={htmlFor} className="field-label">
      {children}
      <span aria-hidden="true" className="text-bad">
        {" "}
        *
      </span>
    </label>
  );
}

interface FieldProps {
  label: string;
  name: string;
  value: string;
  onChange(value: string): void;
  onBlur?(): void;
  autoComplete: string;
  error?: string;
  /** Focus this field when the page opens on a desktop. */
  first?: boolean;
}

export function EmailField({ label, name, value, onChange, autoComplete, error, first = false }: FieldProps) {
  const id = useId();
  const ref = useRef<HTMLInputElement>(null);
  useDesktopFocus(ref, first);
  return (
    <div>
      <FieldLabel htmlFor={id}>{label}</FieldLabel>
      <input
        ref={ref}
        id={id}
        name={name}
        type="email"
        autoComplete={autoComplete}
        required
        value={value}
        onChange={(event) => onChange(event.target.value)}
        aria-invalid={error ? true : undefined}
        aria-describedby={error ? `${id}-note` : undefined}
        className="field"
      />
      <div className="field-note">
        {error && (
          <p id={`${id}-note`} className="event-in text-bad">
            {error}
          </p>
        )}
      </div>
    </div>
  );
}

export function PasswordField({
  label,
  name,
  value,
  onChange,
  onBlur,
  autoComplete,
  error,
  first = false,
  showRule = false,
  aside,
}: FieldProps & {
  /** Show the length rule, checked off once the value meets it. */
  showRule?: boolean;
  /** Sits across from the label, but follows the input in the tab order. */
  aside?: React.ReactNode;
}) {
  const id = useId();
  const ref = useRef<HTMLInputElement>(null);
  const [shown, setShown] = useState(false);
  const [capsLock, setCapsLock] = useState(false);
  useDesktopFocus(ref, first);
  useLayoutEffect(() => () => setShown(false), []);

  const met = showRule && passwordFits(value);
  const readCapsLock = (event: React.KeyboardEvent) =>
    setCapsLock(event.getModifierState("CapsLock"));

  return (
    <div className="relative">
      <FieldLabel htmlFor={id}>{label}</FieldLabel>
      <div className="relative">
        <input
          ref={ref}
          id={id}
          name={name}
          type={shown ? "text" : "password"}
          autoComplete={autoComplete}
          autoCapitalize="none"
          spellCheck={false}
          required
          value={value}
          onChange={(event) => onChange(event.target.value)}
          onKeyDown={readCapsLock}
          onKeyUp={readCapsLock}
          onBlur={() => {
            setCapsLock(false);
            onBlur?.();
          }}
          aria-invalid={error ? true : undefined}
          aria-describedby={error || showRule ? `${id}-note` : undefined}
          className="field pr-12"
        />
        <button
          type="button"
          aria-label={`Show ${label.toLowerCase()}`}
          aria-pressed={shown}
          onClick={() => setShown(!shown)}
          className="absolute inset-y-0 right-1.5 my-auto inline-flex size-10 cursor-pointer items-center justify-center rounded-md text-muted transition-colors duration-150 hover:text-ink"
        >
          <svg aria-hidden="true" viewBox="0 0 20 20" className="size-5 fill-none stroke-current" strokeWidth="1.25">
            <path d="M2 10s3-5.25 8-5.25S18 10 18 10s-3 5.25-8 5.25S2 10 2 10Z" />
            <circle cx="10" cy="10" r="2.25" />
            {shown && <path d="m3.5 16.5 13-13" />}
          </svg>
        </button>
      </div>
      {aside && <div className="absolute right-0 top-0 text-sm leading-6">{aside}</div>}
      <div className="field-note">
        <p id={`${id}-note`} className={error ? "text-bad" : met ? "text-ink" : undefined}>
          {error ? (
            <span className="event-in">{error}</span>
          ) : (
            showRule && (
              <>
                {met && (
                  <svg
                    aria-hidden="true"
                    viewBox="0 0 12 12"
                    className="event-in mr-1.5 inline size-3 fill-none stroke-current"
                    strokeWidth="1.5"
                  >
                    <path d="m1.5 6.5 3 3 6-7" />
                  </svg>
                )}
                {PASSWORD_RULE}
                {met && <span className="sr-only"> (met)</span>}
              </>
            )
          )}
        </p>
        <p role="status" className="shrink-0">
          {capsLock && "Caps Lock is on"}
        </p>
      </div>
    </div>
  );
}

/** A new password and its confirmation, which are compared on leaving a field, not while typing. */
export function NewPasswordFields({
  password,
  confirm,
  onPassword,
  onConfirm,
  fields,
  setField,
  first = false,
  name = "new_password",
  label = "New password",
  confirmLabel = "Confirm new password",
}: {
  password: string;
  confirm: string;
  onPassword(value: string): void;
  onConfirm(value: string): void;
  fields: Record<string, string>;
  setField(name: string, message: string | null): void;
  first?: boolean;
  name?: string;
  label?: string;
  confirmLabel?: string;
}) {
  function compare() {
    if (confirm) setField("confirm", confirm === password ? null : MISMATCH);
  }
  return (
    <>
      <PasswordField
        label={label}
        name={name}
        autoComplete="new-password"
        showRule
        first={first}
        value={password}
        onChange={(value) => {
          onPassword(value);
          setField(name, null);
          setField("confirm", null);
        }}
        onBlur={compare}
        error={fields[name]}
      />
      <PasswordField
        label={confirmLabel}
        name="confirm"
        autoComplete="new-password"
        value={confirm}
        onChange={(value) => {
          onConfirm(value);
          setField("confirm", null);
        }}
        onBlur={compare}
        error={fields.confirm}
      />
    </>
  );
}

/** Stays focusable while pending, so a failed submit does not drop the keyboard focus. */
export function SubmitButton({ pending, children }: { pending: boolean; children: React.ReactNode }) {
  return (
    <button
      type="submit"
      aria-disabled={pending || undefined}
      className="btn btn-primary"
    >
      <span className="relative">
        {pending && (
          <svg
            aria-hidden="true"
            viewBox="0 0 16 16"
            className="absolute right-full top-1/2 mr-2.5 -mt-2 size-4 animate-spin fill-none stroke-current"
            strokeWidth="1.5"
          >
            <circle cx="8" cy="8" r="6.5" opacity="0.3" />
            <path d="M8 1.5A6.5 6.5 0 0 1 14.5 8" />
          </svg>
        )}
        {children}
        {pending && <span className="sr-only">, in progress</span>}
      </span>
    </button>
  );
}

/** Below the button, in a line that is always there, so neither moves. */
export function FormAlert({ children }: { children: string | null }) {
  return (
    <p role="alert" className="mt-3 min-h-6 text-center text-[0.9375rem] leading-6 text-bad">
      {children && <span className="event-in">{children}</span>}
    </p>
  );
}
