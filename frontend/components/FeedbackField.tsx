import { MAX_FEEDBACK } from "@/lib/useDecision";

// The counter is shown once the limit is in sight; screen readers always have it.
const SHOW_COUNT_FROM = 1600;

/** The text box of a decision: requested changes, or the answer to a question. */
export default function FeedbackField({
  id,
  label,
  value,
  onChange,
  required = false,
  disabled,
  error,
}: {
  id: string;
  label: string;
  value: string;
  onChange(value: string): void;
  required?: boolean;
  disabled: boolean;
  error: string | null;
}) {
  return (
    <div className="mb-5 max-w-[68ch]">
      <label htmlFor={id} className="field-label">
        {label}
      </label>
      <textarea
        id={id}
        rows={4}
        required={required}
        maxLength={MAX_FEEDBACK}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        disabled={disabled}
        aria-invalid={error ? true : undefined}
        aria-describedby={`${id}-count${error ? ` ${id}-error` : ""}`}
        className="field resize-y"
      />
      <div className="flex justify-between gap-4 text-sm">
        <span id={`${id}-error`} role="alert" className={error ? "field-error" : undefined}>
          {error}
        </span>
        <span
          id={`${id}-count`}
          className={value.length >= SHOW_COUNT_FROM ? "field-hint shrink-0 tabular-nums" : "sr-only"}
        >
          {value.length} / {MAX_FEEDBACK} characters
        </span>
      </div>
    </div>
  );
}
