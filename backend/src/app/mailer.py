"""Outgoing email over SMTP. Only the workflow's sender node calls this."""

import smtplib
from collections.abc import Callable
from email.message import EmailMessage

from app.config import get_settings

SMTP_TIMEOUT_SECONDS = 20

type Mailer = Callable[..., None]


class MailError(Exception):
    """The message could not be handed to the SMTP server."""


def header_value(value: str) -> str:
    # Model-written text must not add header lines; folding to one line keeps it a value.
    return " ".join(value.split())


def smtp_send(*, to: str, subject: str, body: str, message_id: str) -> None:
    settings = get_settings()
    message = EmailMessage()
    message["From"] = settings.smtp_from
    message["To"] = to
    message["Subject"] = header_value(subject)
    # The idempotency key, so a receiver can also discard a duplicate.
    message["Message-ID"] = message_id
    message.set_content(body)
    try:
        with smtplib.SMTP(
            settings.smtp_host, settings.smtp_port, timeout=SMTP_TIMEOUT_SECONDS
        ) as smtp:
            smtp.send_message(message)
    except (smtplib.SMTPException, OSError) as error:
        raise MailError(f"could not send email: {type(error).__name__}: {error}") from error


_override: Mailer | None = None


def send_email(*, to: str, subject: str, body: str, message_id: str) -> None:
    send = _override if _override is not None else smtp_send
    send(to=to, subject=subject, body=body, message_id=message_id)


def set_mailer_for_tests(fn: Mailer | None) -> None:
    """Make send_email() call `fn` with the same keyword arguments; None restores SMTP."""
    global _override
    _override = fn
