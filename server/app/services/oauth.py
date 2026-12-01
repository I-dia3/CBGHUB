"""OAuth2 sign-in seam (D4). Phase 01 ships the table, this provider
interface and the account-linking rules; routes are flag-disabled.

Linking rules (enforced when a provider is enabled):
1. ``(provider, provider_subject)`` already linked -> sign in as that user.
2. Otherwise, if the provider asserts a VERIFIED email equal to an existing
   account's email AND that account's email is verified -> link and sign in.
3. Otherwise, if no account has that email -> create an account (trial,
   Creator Stamp) with ``email_verified_at`` set from the provider.
4. Never link to a ``locked_out`` account; never link on an unverified email.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from app.errors import ApiError


@dataclass(frozen=True, slots=True)
class ProviderIdentity:
    subject: str
    email: str | None
    email_verified: bool


class OAuthProvider(Protocol):
    name: str

    def authorize_url(self, *, state: str, code_challenge: str, redirect_uri: str) -> str: ...

    async def exchange(self, *, code: str, code_verifier: str, redirect_uri: str) -> ProviderIdentity: ...


PROVIDERS: dict[str, OAuthProvider] = {}
KNOWN = ("google", "github")


def get_provider(name: str) -> OAuthProvider:
    if name not in KNOWN:
        raise ApiError(404, "not_found", "Not found.")
    provider = PROVIDERS.get(name)
    if provider is None:
        raise ApiError(501, "not_configured", "This sign-in provider is not configured.")
    return provider


def may_link(*, provider_email_verified: bool, account_email_verified: bool, account_status: str) -> bool:
    return provider_email_verified and account_email_verified and account_status != "locked_out"
