import Link from "next/link";
import { ApiError, errorMessage } from "@/lib/api";

/** Loading, empty and error states, worded and styled the same on every screen. */

export function Loading({ children }: { children: React.ReactNode }) {
  return (
    <p role="status" className="py-8 text-center text-sm text-slate-600">
      {children}
    </p>
  );
}

export function Empty({ title, children }: { title: string; children?: React.ReactNode }) {
  return (
    <div className="rounded-lg border border-dashed border-slate-300 bg-white px-6 py-10 text-center">
      <p className="font-medium text-slate-900">{title}</p>
      {children && <div className="mt-1 text-sm text-slate-600">{children}</div>}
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
    <div role="alert" className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-900">
      <p>{errorMessage(error)}</p>
      <div className="mt-2 flex gap-4">
        {unauthenticated ? (
          <Link href="/login" className="font-medium underline">
            Log in
          </Link>
        ) : (
          onRetry && (
            <button type="button" onClick={onRetry} className="font-medium underline">
              Try again
            </button>
          )
        )}
      </div>
    </div>
  );
}
