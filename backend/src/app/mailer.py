"""Outgoing email over SMTP. Only the workflow's sender node calls this."""

import logging
import smtplib
import ssl
from collections.abc import Callable
from email.message import EmailMessage

from app.config import get_settings

SMTP_TIMEOUT_SECONDS = 20

logger = logging.getLogger(__name__)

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
        smtp = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=SMTP_TIMEOUT_SECONDS)
    except (smtplib.SMTPException, OSError) as error:
        raise MailError(f"could not send email: {type(error).__name__}: {error}") from error
    try:
        if settings.smtp_starttls:
            # Verifies the certificate and the host name; never falls back to plain text.
            smtp.starttls(context=ssl.create_default_context())
        if settings.smtp_username:
            smtp.login(settings.smtp_username, settings.smtp_password.get_secret_value())
        smtp.send_message(message)
    except (smtplib.SMTPException, OSError) as error:
        # ssl.SSLError is an OSError. Nothing was accepted, so the send can be retried.
        smtp.close()
        raise MailError(f"could not send email: {type(error).__name__}: {error}") from error
    # The server has accepted the message. A failure from here on must not be
    # reported as a failed send, or a retry would deliver it twice.
    try:
        smtp.quit()
    except (smtplib.SMTPException, OSError):
        logger.warning("SMTP QUIT failed after the message was accepted", exc_info=True)
        smtp.close()


_override: Mailer | None = None


def send_email(*, to: str, subject: str, body: str, message_id: str) -> None:
    send = _override if _override is not None else smtp_send
    send(to=to, subject=subject, body=body, message_id=message_id)


def set_mailer_for_tests(fn: Mailer | None) -> None:
    """Make send_email() call `fn` with the same keyword arguments; None restores SMTP."""
    global _override
    _override = fn
