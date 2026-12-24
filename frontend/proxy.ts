import { NextResponse, type NextRequest } from "next/server";

// A UX gate only: without the session cookie, send the visitor to sign in before the
// page loads. The API stays the authority; a present but expired cookie is caught by
// its 401, which the client turns into the same redirect.
const SESSION_COOKIE = "access_token";

/** Pages that a signed-in visitor has no use for. */
const SIGNED_OUT_ONLY = ["/", "/login", "/register"];

const SESSION_CHECK_MS = 2000;

export async function proxy(request: NextRequest) {
  const { pathname, search } = request.nextUrl;
  const cookie = request.cookies.get(SESSION_COOKIE);

  if (SIGNED_OUT_ONLY.includes(pathname)) {
    if (!cookie) return NextResponse.next();
    // Ask the API rather than trust the cookie: a revoked session still has one, and
    // sending it to /tasks, whose 401 leads back here, would go round for ever.
    const status = await sessionStatus(cookie.value);
    if (status === 200) return NextResponse.redirect(new URL("/tasks", request.url));
    const response = NextResponse.next();
    if (status === 401) response.cookies.delete(SESSION_COOKIE);
    return response;
  }

  if (cookie) return NextResponse.next();
  const login = new URL("/login", request.url);
  login.searchParams.set("next", `${pathname}${search}`);
  return NextResponse.redirect(login);
}

/** The status of GET /auth/me for this session, or null if the API does not answer. */
async function sessionStatus(token: string): Promise<number | null> {
  try {
    const response = await fetch(`${process.env.API_URL}/auth/me`, {
      headers: { cookie: `${SESSION_COOKIE}=${token}` },
      cache: "no-store",
      signal: AbortSignal.timeout(SESSION_CHECK_MS),
    });
    return response.status;
  } catch {
    return null;
  }
}

export const config = {
  matcher: ["/", "/login", "/register", "/tasks/:path*", "/approvals/:path*", "/account/:path*"],
};
