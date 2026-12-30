"""The branded email: plain text stays first-class, the header picture travels with the message."""

from email import message_from_bytes, policy

from app.services.mailer import Mail, build_message, html_body

LINK = "https://createbegreat.com/auth/verify?token=a_b-c&x=1"
MAIL = Mail("w@example.com", "Confirm your CreateBeGreat email", f"Hi <b>Ada</b>,\n\nConfirm:\n{LINK}\n\nBye.", "verify_email", "t")


def test_text_html_and_inline_header() -> None:
    msg = message_from_bytes(build_message("no-reply@createbegreat.com", MAIL).as_bytes(), policy=policy.default)
    assert msg.get_body(("plain",)).get_content().strip() == MAIL.body
    page = msg.get_body(("html",)).get_content()
    assert "cid:cbg-header" in page
    pictures = [p for p in msg.walk() if p.get_content_type() == "image/png"]
    assert [p["Content-ID"] for p in pictures] == ["<cbg-header>"]
    assert pictures[0].get_content().startswith(b"\x89PNG")


def test_names_are_escaped_and_the_link_is_whole() -> None:
    page = html_body(MAIL.body)
    assert "<b>Ada</b>" not in page and "&lt;b&gt;Ada" in page
    assert 'href="https://createbegreat.com/auth/verify?token=a_b-c&amp;x=1"' in page
