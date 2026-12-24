"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { api, APPROVALS_CHANGED, errorMessage, loginUrl, onUnauthorized } from "@/lib/api";
import type { User } from "@/lib/types";

const AUTH_PAGES = ["/login", "/register"];
// One page of pending approvals; more than this shows as "100+".
const PENDING_LIMIT = 100;

interface Pending {
  count: number;
  more: boolean;
}

function NavLink({
  href,
  active,
  children,
}: {
  href: string;
  active: boolean;
  children: React.ReactNode;
}) {
  return (
    <Link
      href={href}
      aria-current={active ? "page" : undefined}
      className={`rounded px-3 py-2 text-sm font-medium ${
        active ? "bg-slate-100 text-slate-900 underline underline-offset-4" : "text-slate-700 hover:bg-slate-50"
      }`}
    >
      {children}
    </Link>
  );
}

export default function NavBar() {
  const pathname = usePathname();
  const router = useRouter();
  const onAuthPage = AUTH_PAGES.includes(pathname);
  const [user, setUser] = useState<User | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);
  const [loggingOut, setLoggingOut] = useState(false);
  const [logoutError, setLogoutError] = useState<string | null>(null);

  // Any 401 outside the auth pages (an expired or revoked session) goes to the login page.
  // The login page returns here afterwards.
  useEffect(
    () =>
      onUnauthorized(() =>
        router.replace(loginUrl(window.location.pathname + window.location.search)),
      ),
    [router],
  );

  // Re-read on every navigation, so the count and the user follow a login or a decision.
  useEffect(() => {
    if (onAuthPage) return;
    const controller = new AbortController();
    const { signal } = controller;

    api.me({ signal }).then(setUser, () => {
      // A 401 redirects to /login inside api.request; other errors leave the bar as it was.
    });

    const loadPending = () => {
      api.listApprovals({ status: "pending", limit: PENDING_LIMIT }, { signal }).then(
        (page) => setPending({ count: page.items.length, more: page.next_cursor !== null }),
        () => {},
      );
    };
    loadPending();
    window.addEventListener(APPROVALS_CHANGED, loadPending);
    return () => {
      controller.abort();
      window.removeEventListener(APPROVALS_CHANGED, loadPending);
    };
  }, [pathname, onAuthPage]);

  if (onAuthPage) return null;

  async function logout() {
    setLoggingOut(true);
    setLogoutError(null);
    try {
      await api.logout();
      // A full page load, not a client-side navigation: it drops every page the router
      // keeps in memory, so nothing of this session's data survives the logout.
      window.location.replace(new URL("/login", window.location.origin));
    } catch (error) {
      setLogoutError(errorMessage(error));
      setLoggingOut(false);
    }
  }

  const pendingLabel = pending
    ? `${pending.count}${pending.more ? "+" : ""}`
    : null;

  return (
    <header className="border-b border-slate-200 bg-white">
      <nav
        aria-label="Main"
        className="mx-auto flex max-w-5xl flex-wrap items-center gap-2 px-4 py-2"
      >
        <Link href="/tasks" className="mr-4 text-base font-semibold text-slate-900">
          AgentFlow
        </Link>
        <NavLink href="/tasks" active={pathname.startsWith("/tasks")}>
          Tasks
        </NavLink>
        <NavLink href="/approvals" active={pathname.startsWith("/approvals")}>
          Approvals
          {pendingLabel !== null && (
            <span className="ml-2 inline-flex min-w-6 justify-center rounded-full bg-amber-100 px-2 text-xs font-semibold text-amber-900">
              {pendingLabel}
              <span className="sr-only"> pending</span>
            </span>
          )}
        </NavLink>
        <div className="ml-auto flex items-center gap-3">
          {user && (
            <span className="text-sm text-slate-600">
              <span className="sr-only">Signed in as </span>
              {user.email}
            </span>
          )}
          <button
            type="button"
            onClick={logout}
            disabled={loggingOut}
            className="rounded border border-slate-300 px-3 py-1.5 text-sm font-medium text-slate-800 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-60"
          >
            {loggingOut ? "Logging out…" : "Log out"}
          </button>
        </div>
        {logoutError && (
          <p role="alert" className="w-full text-right text-sm text-red-700">
            {logoutError}
          </p>
        )}
      </nav>
    </header>
  );
}
