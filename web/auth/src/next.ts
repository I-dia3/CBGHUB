// Where to go after sign-in / sign-up.
//
// `?next=` is passed to the API as `return_to`; the API answers with the
// destination it allows (an in-app path, or an allow-listed app origin such as
// Branch) or null. The gateway follows only that answer, never the raw query
// value, so an unlisted origin can't be used for an open redirect.

/** The raw ?next= value to forward to the API (it is validated there). */
export function nextParam(raw: string | null): string | null {
  if (!raw || raw.length > 2048) return null;
  return raw;
}

/** Only allow in-app relative return paths (no open redirects via ?next=). */
export function safeNext(next: string | null): string | null {
  if (!next || !next.startsWith("/") || next.startsWith("//") || next.includes("\\")) return null;
  return next;
}

/**
 * Follow the API's validated `return_to`: an in-app path through the router,
 * an absolute app URL with a full navigation, otherwise the fallback.
 */
export function goToReturn(returnTo: string | null | undefined, fallback: string, navigate: (to: string) => void): void {
  const inApp = safeNext(returnTo ?? null);
  if (inApp) return navigate(inApp);
  if (returnTo && /^https?:\/\/[^/\\@]+(\/|$)/i.test(returnTo)) {
    window.location.assign(returnTo);
    return;
  }
  navigate(fallback);
}
