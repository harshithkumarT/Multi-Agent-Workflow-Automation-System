import Link from "next/link";
import { ApiError, errorMessage } from "@/lib/api";

/** Loading, empty and error states, worded and styled the same on every screen. */

export function Loading({ children }: { children: React.ReactNode }) {
  return (
    <p role="status" className="py-16 text-center text-muted">
      {children}
    </p>
  );
}

export function Empty({ title, children }: { title: string; children?: React.ReactNode }) {
  return (
    <div className="border-t border-line py-16 text-center">
      <p className="font-medium">{title}</p>
      {children && <div className="mt-1 text-muted">{children}</div>}
    </div>
  );
}

export function ErrorNotice({
  error,
  onRetry,
}: {
  error: unknown;
  onRetry?: () => void;
}) {
  const unauthenticated = error instanceof ApiError && error.status === 401;
  return (
    <div
      role="alert"
      className="callout flex flex-wrap items-center justify-between gap-x-4 text-bad"
    >
      <p>{errorMessage(error)}</p>
      {unauthenticated ? (
        <Link href="/login" className="btn underline">
          Sign in
        </Link>
      ) : (
        onRetry && (
          <button type="button" onClick={onRetry} className="btn underline">
            Try again
          </button>
        )
      )}
    </div>
  );
}
