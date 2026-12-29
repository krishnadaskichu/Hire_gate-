import html
import logging
import re
import smtplib
import ssl
import time
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any, Optional, Union
from app.config import settings

logger = logging.getLogger(__name__)

EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PLACEHOLDER_REGEX = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")
VALID_TEMPLATE_TYPES = ("INVITE", "REMINDER", "SELECTION", "REJECTION")

AVAILABLE_PLACEHOLDERS = [
    {"key": "candidate_name", "label": "Candidate Name"},
    {"key": "role_title", "label": "Job Role Title"},
    {"key": "company_name", "label": "Company Name"},
    {"key": "interview_link", "label": "48h Screening Link"},
    {"key": "expires_at_ist", "label": "Expiry Time (IST)"},
    {"key": "scheduled_for_ist", "label": "Rescheduled Slot (IST)"},
    {"key": "ai_score", "label": "AI Score (Recruiter Use)"},
]

DEFAULT_TEMPLATES: dict[str, dict[str, str]] = {
    "INVITE": {
        "subject": "Interview Screening Invitation: {{role_title}} at {{company_name}}",
        "body_html": (
            "<p>Hi {{candidate_name}},</p>"
            "<p>Thank you for applying for the <strong>{{role_title}}</strong> role at "
            "<strong>{{company_name}}</strong>. The next step is a short AI-assisted screening "
            "interview you can complete online.</p>"
            "<p><a href=\"{{interview_link}}\" "
            "style=\"display:inline-block;padding:10px 18px;background:#c84b09;color:#ffffff;"
            "text-decoration:none;border-radius:999px;font-weight:600;\">"
            "Open Screening Gate &rarr;</a></p>"
            "<p>Direct link: {{interview_link}}<br>"
            "Please complete it before <strong>{{expires_at_ist}}</strong>.</p>"
            "<p>Best regards,<br>{{company_name}} Hiring Team</p>"
        ),
    },
    "REMINDER": {
        "subject": "Reminder: Complete Your {{role_title}} Screening at {{company_name}}",
        "body_html": (
            "<p>Hi {{candidate_name}},</p>"
            "<p>This is a quick reminder to complete your screening interview for "
            "<strong>{{role_title}}</strong> at <strong>{{company_name}}</strong> before your "
            "window closes on <strong>{{expires_at_ist}}</strong>.</p>"
            "<p><a href=\"{{interview_link}}\" "
            "style=\"display:inline-block;padding:10px 18px;background:#2f7d8d;color:#ffffff;"
            "text-decoration:none;border-radius:999px;font-weight:600;\">"
            "Resume Screening &rarr;</a></p>"
            "<p>Need a different time? You can also reschedule directly from the same link:<br>"
            "{{interview_link}}</p>"
            "<p>Best regards,<br>{{company_name}} Hiring Team</p>"
        ),
    },
    "SELECTION": {
        "subject": "Update on Your Application: {{role_title}} at {{company_name}}",
        "body_html": (
            "<p>Hi {{candidate_name}},</p>"
            "<p>You have been shortlisted for the next round interview for "
            "<strong>{{role_title}}</strong> at <strong>{{company_name}}</strong>. "
            "Our team will contact you for further details.</p>"
            "<p>Best regards,<br>{{company_name}} Hiring Team</p>"
        ),
    },
    "REJECTION": {
        "subject": "Your Application for {{role_title}} at {{company_name}}",
        "body_html": (
            "<p>Hi {{candidate_name}},</p>"
            "<p>Thank you for taking the time to apply and complete the screening for "
            "<strong>{{role_title}}</strong> at <strong>{{company_name}}</strong>.</p>"
            "<p>After careful review, we will not be moving forward with your application for this "
            "role right now. We appreciate your effort and encourage you to apply for future "
            "openings that match your background.</p>"
            "<p>Wishing you the very best,<br>{{company_name}} Hiring Team</p>"
        ),
    },
}


def _clean_header(value: str) -> str:
    return re.sub(r"[\r\n]+", " ", str(value or "")).strip()


def is_smtp_configured() -> bool:
    return bool(
        (settings.SMTP_HOST or "").strip()
        and (settings.SMTP_USER or "").strip()
        and (settings.SMTP_PASSWORD or "").strip()
    )


def get_sender_email() -> str:
    return _clean_header(settings.SMTP_FROM_EMAIL or settings.SMTP_USER)


def normalize_cc_list(
    raw_cc: Optional[Union[list[str], str]],
    exclude_email: Optional[str] = None,
) -> list[str]:
    if not raw_cc:
        return []
    parts = re.split(r"[,;\n]+", raw_cc) if isinstance(raw_cc, str) else [str(i) for i in raw_cc]
    exclude = (exclude_email or "").strip().lower()
    seen: set[str] = set()
    cleaned: list[str] = []

    for part in parts:
        addr = _clean_header(part).lower()
        if not addr:
            continue
        if not EMAIL_REGEX.match(addr):
            raise ValueError(f"Invalid CC email address: '{addr}'")
        if addr == exclude or addr in seen:
            continue
        seen.add(addr)
        cleaned.append(addr)

    return cleaned


def render_template_text(
    template_str: str,
    context: dict[str, Any],
    escape_html: bool = False,
) -> str:
    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in context or context[key] is None:
            return match.group(0)
        val = str(context[key])
        return html.escape(val, quote=True) if escape_html else _clean_header(val)

    return PLACEHOLDER_REGEX.sub(_replace, template_str or "")


def html_to_plain_text(body_html: str) -> str:
    text = re.sub(r"(?i)<br\s*/?>", "\n", body_html or "")
    text = re.sub(r"(?i)</(p|div|li|tr|h[1-6])>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def build_interview_url(invite_token: str) -> str:
    base = (settings.APP_BASE_URL or "http://127.0.0.1:8000").rstrip("/")
    return f"{base}/interview/{invite_token}"


def _build_mime_message(
    from_name: str,
    from_email: str,
    to_email: str,
    subject: str,
    body_html: str,
    cc_emails: list[str],
    reply_to: Optional[str] = None,
) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((from_name, from_email))
    msg["To"] = to_email
    if cc_emails:
        msg["Cc"] = ", ".join(cc_emails)
    if reply_to and EMAIL_REGEX.match(reply_to.strip()):
        msg["Reply-To"] = _clean_header(reply_to)
    msg["Subject"] = subject

    msg.set_content(html_to_plain_text(body_html) or subject)
    msg.add_alternative(body_html, subtype="html")
    return msg


def _open_smtp_session():
    host = settings.SMTP_HOST.strip()
    port = int(settings.SMTP_PORT)
    ssl_ctx = ssl.create_default_context()
    if settings.SMTP_USE_SSL or port == 465:
        server = smtplib.SMTP_SSL(host, port, timeout=30, context=ssl_ctx)
        server.login(settings.SMTP_USER.strip(), settings.SMTP_PASSWORD.strip())
        return server
    server = smtplib.SMTP(host, port, timeout=30)
    server.ehlo()
    server.starttls(context=ssl_ctx)
    server.ehlo()
    server.login(settings.SMTP_USER.strip(), settings.SMTP_PASSWORD.strip())
    return server


def send_email_message(
    to_email: str,
    subject: str,
    body_html: str,
    cc_emails: Optional[list[str]] = None,
    reply_to: Optional[str] = None,
) -> dict[str, Any]:
    clean_to = _clean_header(to_email).lower()
    if not EMAIL_REGEX.match(clean_to):
        return {
            "sent": False,
            "mode": "invalid_recipient",
            "to": clean_to,
            "cc": [],
            "error": f"Invalid recipient email: '{clean_to}'",
        }

    clean_subject = _clean_header(subject)
    clean_cc = normalize_cc_list(cc_emails, exclude_email=clean_to)

    if not is_smtp_configured():
        return {
            "sent": False,
            "mode": "not_configured",
            "to": clean_to,
            "cc": clean_cc,
            "error": "SMTP credentials are not configured in .env yet (SMTP_USER / SMTP_PASSWORD).",
        }

    from_email = get_sender_email()
    from_name = _clean_header(settings.SMTP_FROM_NAME or "Acquarius Hire Gate")
    msg = _build_mime_message(from_name, from_email, clean_to, clean_subject, body_html, clean_cc, reply_to)

    try:
        with _open_smtp_session() as server:
            server.send_message(msg, from_addr=from_email, to_addrs=[clean_to, *clean_cc])
        logger.info("Email sent via SMTP to %s (cc=%d)", clean_to, len(clean_cc))
        return {"sent": True, "mode": "smtp", "to": clean_to, "cc": clean_cc, "error": None}
    except Exception as exc:
        logger.warning("SMTP send failed for %s: %s", clean_to, exc)
        return {"sent": False, "mode": "smtp_error", "to": clean_to, "cc": clean_cc, "error": str(exc)}


def send_email_batch(
    messages: list[dict[str, Any]],
    delay_seconds: float = 0.25,
) -> list[dict[str, Any]]:
    """Sends personalized messages sequentially over one shared SMTP session."""
    results: list[dict[str, Any]] = []
    if not messages:
        return results

    if not is_smtp_configured():
        for m in messages:
            clean_to = _clean_header(m.get("to_email", "")).lower()
            try:
                clean_cc = normalize_cc_list(m.get("cc_emails"), exclude_email=clean_to)
            except ValueError:
                clean_cc = []
            results.append(
                {
                    "id": m.get("id"),
                    "sent": False,
                    "mode": "not_configured",
                    "to": clean_to,
                    "cc": clean_cc,
                    "error": "SMTP credentials are not configured in .env yet (SMTP_USER / SMTP_PASSWORD).",
                }
            )
        return results

    from_email = get_sender_email()
    from_name = _clean_header(settings.SMTP_FROM_NAME or "Acquarius Hire Gate")

    try:
        with _open_smtp_session() as server:
            for idx, m in enumerate(messages):
                clean_to = _clean_header(m.get("to_email", "")).lower()
                if not EMAIL_REGEX.match(clean_to):
                    results.append(
                        {
                            "id": m.get("id"),
                            "sent": False,
                            "mode": "invalid_recipient",
                            "to": clean_to,
                            "cc": [],
                            "error": f"Invalid recipient email: '{clean_to}'",
                        }
                    )
                    continue

                try:
                    clean_cc = normalize_cc_list(m.get("cc_emails"), exclude_email=clean_to)
                except ValueError as exc:
                    results.append(
                        {
                            "id": m.get("id"),
                            "sent": False,
                            "mode": "invalid_cc",
                            "to": clean_to,
                            "cc": [],
                            "error": str(exc),
                        }
                    )
                    continue

                msg = _build_mime_message(
                    from_name,
                    from_email,
                    clean_to,
                    _clean_header(m.get("subject", "")),
                    str(m.get("body_html", "")),
                    clean_cc,
                    m.get("reply_to"),
                )
                try:
                    server.send_message(msg, from_addr=from_email, to_addrs=[clean_to, *clean_cc])
                    results.append(
                        {"id": m.get("id"), "sent": True, "mode": "smtp", "to": clean_to, "cc": clean_cc, "error": None}
                    )
                except Exception as exc:
                    logger.warning("Bulk SMTP send failed for %s: %s", clean_to, exc)
                    results.append(
                        {
                            "id": m.get("id"),
                            "sent": False,
                            "mode": "smtp_error",
                            "to": clean_to,
                            "cc": clean_cc,
                            "error": str(exc),
                        }
                    )

                if delay_seconds > 0 and idx < len(messages) - 1:
                    time.sleep(delay_seconds)
    except Exception as exc:
        logger.warning("Bulk SMTP session failed: %s", exc)
        for m in messages[len(results):]:
            results.append(
                {
                    "id": m.get("id"),
                    "sent": False,
                    "mode": "smtp_error",
                    "to": _clean_header(m.get("to_email", "")).lower(),
                    "cc": [],
                    "error": f"SMTP connection failed: {exc}",
                }
            )

    return results