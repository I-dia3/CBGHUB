"""Where the gateway may send a writer after sign-in or sign-up (Branch Phase 12, D2).

The gateway's ``?next=`` used to accept only in-app relative paths. Apps on
their own origin (Branch at ``branch.createbegreat.com``) need the writer back
on that origin, so the API now decides, and the gateway follows only what the
API returns:

* a relative in-app path (``/hub``): starts with one ``/``; never ``//``;
* an absolute ``http(s)`` URL whose origin is **exactly** one of the configured
  allowed origins (``CBG_ALLOWED_ORIGINS``, the same list that CORS and the
  Origin check trust with the session).

Anything else (other hosts, look-alike hosts, user-info tricks, other schemes,
backslashes, control characters or whitespace) yields ``None``, and the
gateway falls back to the Hub. An unusable value is never an error: signing in
must still work from a stale or tampered link.

The returned URL is rebuilt from the allow-listed origin string and the parsed
path, query and fragment, so what the browser navigates to is exactly what was
checked.
"""

from __future__ import annotations

from urllib.parse import urlsplit

MAX_RETURN_TO = 2048


def _clean(value: str) -> bool:
    # Browsers strip tabs and newlines from URLs and treat "\" as "/" — both
    # are classic open-redirect bypasses — so refuse them outright.
    return not any(ord(c) <= 0x20 or ord(c) == 0x7F or c == "\\" for c in value)


def _origin_of(url: str) -> str | None:
    try:
        parts = urlsplit(url)
        port = parts.port  # raises on a malformed port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return None
    host = parts.hostname.lower()
    default = 443 if parts.scheme == "https" else 80
    return f"{parts.scheme}://{host}" + (f":{port}" if port is not None and port != default else "")


def safe_return_to(value: str | None, allowed_origins: list[str]) -> str | None:
    """The validated return destination, or ``None`` if it isn't allowed."""
    if not value or len(value) > MAX_RETURN_TO or not _clean(value):
        return None
    if value.startswith("/"):
        return None if value.startswith("//") else value
    origin = _origin_of(value)
    if origin is None:
        return None
    for allowed in allowed_origins:
        if _origin_of(allowed) == origin:
            parts = urlsplit(value)
            path = parts.path or "/"
            if not path.startswith("/"):
                return None
            query = f"?{parts.query}" if parts.query else ""
            fragment = f"#{parts.fragment}" if parts.fragment else ""
            return allowed.rstrip("/") + path + query + fragment
    return None
