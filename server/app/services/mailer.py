"""Pluggable mailer (D3): ``outbox`` (tests), ``console`` (dev), ``smtp`` (prod)."""

from __future__ import annotations

import asyncio
import html
import logging
import re
import smtplib
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path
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


_HEADER = Path(__file__).resolve().parent.parent / "assets" / "email-header.png"


def html_body(body: str) -> str:
    """The plain-text message under the CreateBeGreat header: same words, links clickable."""
    text = html.escape(body)
    text = re.sub(r"https?://[^\s<]+", r'<a href="\g<0>" style="color:#2a5c8a;word-break:break-all">\g<0></a>', text)
    paras = "".join(f'<p style="margin:0 0 16px">{p.replace(chr(10), "<br>")}</p>' for p in text.split("\n\n"))
    return (
        '<!doctype html><html lang="en"><body style="margin:0;background:#faf4e6">'
        '<div style="max-width:600px;margin:0 auto;padding:24px 12px">'
        '<img src="cid:cbg-header" alt="CreateBeGreat" width="600" style="display:block;width:100%;height:auto;background:#111a2e">'
        '<div style="background:#ffffff;border:1px solid #e0d3b4;border-top:0;padding:28px 24px 12px;color:#111a2e;'
        "font:16px/1.6 Inter,-apple-system,'Segoe UI',Roboto,Arial,sans-serif\">"
        f"{paras}</div></div></body></html>"
    )


def build_message(sender: str, mail: Mail) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = mail.to
    msg["Subject"] = mail.subject
    msg.set_content(mail.body)
    msg.add_alternative(html_body(mail.body), subtype="html")
    # The picture travels with the message, so no remote image is fetched when it is opened
    msg.get_payload()[1].add_related(
        _HEADER.read_bytes(), "image", "png", cid="<cbg-header>", filename="createbegreat.png", disposition="inline"
    )
    return msg


class SmtpMailer:
    def __init__(self, s: Settings) -> None:
        self._s = s

    def _send_sync(self, mail: Mail) -> None:
        msg = build_message(self._s.cbg_mail_from, mail)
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
