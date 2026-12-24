import { NextResponse, type NextRequest } from "next/server";

// A UX gate only: without the session cookie, send the visitor to log in before the
// page loads. The API stays the authority; a present but expired cookie is caught by
// its 401, which the client turns into the same redirect.
const SESSION_COOKIE = "access_token";

export function proxy(request: NextRequest) {
  if (request.cookies.has(SESSION_COOKIE)) return NextResponse.next();
  const { pathname, search } = request.nextUrl;
  const login = new URL("/login", request.url);
  login.searchParams.set("next", `${pathname}${search}`);
  return NextResponse.redirect(login);
}

export const config = {
  matcher: ["/tasks/:path*", "/approvals/:path*"],
};
