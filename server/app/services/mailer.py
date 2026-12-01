"""Pluggable mailer (D3): ``outbox`` (tests), ``console`` (dev), ``smtp`` (prod)."""

from __future__ import annotations

import asyncio
import logging
import smtplib
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Protocol

from app.config import Settings

log = logging.getLogger("cbg.mail")


@dataclass(frozen=True, slots=True)
class Mail:
    to: str
    subject: str
    body: str
    kind: str  # verify_email | reset_password
    # The raw token, kept only so the in-memory test outbox can hand it to
    # E2E tests. It is never logged.
    token: str = field(repr=False, default="")


class Mailer(Protocol):
    async def send(self, mail: Mail) -> None: ...


class OutboxMailer:
    def __init__(self) -> None:
        self.outbox: list[Mail] = []

    async def send(self, mail: Mail) -> None:
        self.outbox.append(mail)


class ConsoleMailer:
    """Dev only: prints the message (including its link) to the server log."""

    async def send(self, mail: Mail) -> None:
        log.warning("DEV MAIL to=%s subject=%s\n%s", mail.to, mail.subject, mail.body)


class SmtpMailer:
    def __init__(self, s: Settings) -> None:
        self._s = s

    def _send_sync(self, mail: Mail) -> None:
        msg = EmailMessage()
        msg["From"] = self._s.cbg_mail_from
        msg["To"] = mail.to
        msg["Subject"] = mail.subject
        msg.set_content(mail.body)
        with smtplib.SMTP(self._s.cbg_smtp_host, self._s.cbg_smtp_port, timeout=15) as smtp:
            if self._s.cbg_smtp_starttls:
                smtp.starttls()
            if self._s.cbg_smtp_username:
                smtp.login(self._s.cbg_smtp_username, self._s.cbg_smtp_password)
            smtp.send_message(msg)

    async def send(self, mail: Mail) -> None:
        await asyncio.to_thread(self._send_sync, mail)


def make_mailer(s: Settings) -> Mailer:
    if s.cbg_mailer == "smtp":
        return SmtpMailer(s)
    if s.cbg_mailer == "outbox" or s.cbg_env == "test":
        return OutboxMailer()
    return ConsoleMailer()


async def send_safely(mailer: Mailer, mail: Mail) -> None:
    """Mail is sent after the DB commit; a delivery failure must not undo the
    business transaction (the user can request a resend)."""
    try:
        await mailer.send(mail)
    except Exception:  # noqa: BLE001
        log.exception("mail delivery failed kind=%s", mail.kind)
