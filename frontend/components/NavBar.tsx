"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { api, APPROVALS_CHANGED, errorMessage, loginUrl, onUnauthorized } from "@/lib/api";
import type { User } from "@/lib/types";
import ThemeToggle from "./ThemeToggle";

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
      className={`relative inline-flex min-h-10 items-center px-2 text-[0.9375rem] transition-colors duration-150 sm:px-3 ${
        active
          ? "font-medium text-ink after:absolute after:inset-x-2 after:bottom-0.5 after:h-px after:bg-ink sm:after:inset-x-3"
          : "text-muted hover:text-ink"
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
    <header className="border-b border-line">
      <nav
        aria-label="Main"
        className="mx-auto flex min-h-14 max-w-[60rem] flex-wrap items-center gap-x-1 px-5 py-1"
      >
        <Link href="/tasks" className="mr-2 inline-flex min-h-10 items-center font-semibold tracking-tight sm:mr-6">
          AgentFlow
        </Link>
        <NavLink href="/tasks" active={pathname.startsWith("/tasks")}>
          Tasks
        </NavLink>
        <NavLink href="/approvals" active={pathname.startsWith("/approvals")}>
          Approvals
          {pending !== null && pending.count > 0 && (
            <span className="ml-1.5 inline-flex min-w-5 justify-center rounded-md bg-accent px-1.5 text-xs font-medium leading-5 text-on-accent">
              {pendingLabel}
              <span className="sr-only"> pending</span>
            </span>
          )}
        </NavLink>
        <div className="ml-auto flex min-w-0 items-center gap-1">
          {user && (
            <span className="truncate text-sm text-muted max-md:sr-only">
              <span className="sr-only">Signed in as </span>
              {user.email}
            </span>
          )}
          <ThemeToggle />
          <button
            type="button"
            onClick={logout}
            disabled={loggingOut}
            className="btn btn-quiet -mr-3"
          >
            {loggingOut ? "Logging out…" : "Log out"}
          </button>
        </div>
        {logoutError && (
          <p role="alert" className="w-full pb-2 text-right text-sm text-bad">
            {logoutError}
          </p>
        )}
      </nav>
    </header>
  );
}
