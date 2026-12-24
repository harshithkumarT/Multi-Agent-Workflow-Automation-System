// The password reset token arrives as /reset-password?token=… and must not stay in the
// address bar, the history or a referrer.

declare global {
  interface Window {
    __resetToken?: string | null;
  }
}

/**
 * Runs in <head>, before Next starts: Next copies the URL it starts with into
 * history.state, so removing the token any later would leave it there.
 */
export const RESET_TOKEN_SCRIPT = `if(location.pathname==="/reset-password"&&location.search){window.__resetToken=new URLSearchParams(location.search).get("token");history.replaceState(null,"",location.pathname)}`;

export function readResetToken(): string | null {
  return window.__resetToken ?? null;
}

/** Once the server has accepted or refused it. */
export function forgetResetToken(): void {
  delete window.__resetToken;
}
