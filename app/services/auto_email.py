import logging
from datetime import datetime, timedelta, timezone
from typing import Optional
from app.config import settings
from app.database import SessionLocal
from app.models import (
    AuditLog,
    CandidateEvaluated,
    CandidateStaging,
    Company,
    EmailTemplate,
    JobRole,
)
from app.services.email_service import (
    DEFAULT_TEMPLATES,
    build_interview_url,
    is_smtp_configured,
    normalize_cc_list,
    render_template_text,
    send_email_message,
)

logger = logging.getLogger(__name__)
IST = timezone(timedelta(hours=5, minutes=30))


def _fmt_ist(dt_utc_naive: Optional[datetime]) -> str:
    if not dt_utc_naive:
        return "TBD"
    return dt_utc_naive.replace(tzinfo=timezone.utc).astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")


def _load_template(db, company_id: str, template_type: str) -> tuple[str, str, list[str]]:
    row = (
        db.query(EmailTemplate)
        .filter(EmailTemplate.company_id == company_id, EmailTemplate.template_type == template_type)
        .first()
    )
    if row:
        return row.subject, row.body_html, list(row.cc_emails or [])
    tpl = DEFAULT_TEMPLATES[template_type]
    return tpl["subject"], tpl["body_html"], []


def auto_send_staging_invite(staging_id: str) -> None:
    if not settings.EMAIL_AUTO_SEND or not is_smtp_configured():
        return
    db = SessionLocal()
    try:
        staging = db.query(CandidateStaging).filter(CandidateStaging.id == staging_id).first()
        if not staging:
            return
        role = db.query(JobRole).filter(JobRole.id == staging.role_id).first()
        company = db.query(Company).filter(Company.id == role.company_id).first() if role else None
        if not role or not company:
            return

        raw_subj, raw_body, raw_cc = _load_template(db, company.id, "INVITE")
        ctx = {
            "candidate_name": staging.full_name,
            "role_title": role.title,
            "company_name": company.name,
            "interview_link": build_interview_url(staging.invite_token),
            "expires_at_ist": _fmt_ist(staging.expires_at),
            "scheduled_for_ist": "Not rescheduled",
            "ai_score": "Pending",
        }
        subject = render_template_text(raw_subj, ctx, escape_html=False)
        body_html = render_template_text(raw_body, ctx, escape_html=True)
        cc_list = normalize_cc_list(raw_cc, exclude_email=staging.email)
        result = send_email_message(staging.email, subject, body_html, cc_emails=cc_list)

        db.add(
            AuditLog(
                actor_user_id=None,
                company_id=company.id,
                action="EMAIL_AUTO_SENT" if result["sent"] else "EMAIL_SEND_FAILED",
                details={
                    "staging_id": staging.id,
                    "email": staging.email,
                    "cc": result.get("cc", []),
                    "template_type": "INVITE",
                    "subject": subject,
                    "error": result.get("error"),
                },
            )
        )
        db.commit()
    except Exception as exc:
        logger.warning("Auto-invite email failed for %s: %s", staging_id, exc)
    finally:
        db.close()


def auto_send_candidate_outcome(
    candidate_id: str,
    template_type: str,
    actor_user_id: Optional[str] = None,
) -> None:
    if template_type not in ("SELECTION", "REJECTION"):
        return
    if not settings.EMAIL_AUTO_SEND or not is_smtp_configured():
        return
    db = SessionLocal()
    try:
        cand = db.query(CandidateEvaluated).filter(CandidateEvaluated.id == candidate_id).first()
        if not cand:
            return
        expected_flag = "SELECTION_SENT" if template_type == "SELECTION" else "REJECTION_SENT"
        if cand.mail_sent_status == expected_flag:
            return

        role = db.query(JobRole).filter(JobRole.id == cand.role_id).first()
        company = db.query(Company).filter(Company.id == cand.company_id).first()
        if not role or not company:
            return

        raw_subj, raw_body, raw_cc = _load_template(db, company.id, template_type)
        ctx = {
            "candidate_name": cand.full_name,
            "role_title": role.title,
            "company_name": company.name,
            "interview_link": "",
            "expires_at_ist": "Completed",
            "scheduled_for_ist": "Completed",
            "ai_score": f"{float(cand.ai_score):.1f}/100" if cand.ai_score is not None else "Pending",
        }
        subject = render_template_text(raw_subj, ctx, escape_html=False)
        body_html = render_template_text(raw_body, ctx, escape_html=True)
        cc_list = normalize_cc_list(raw_cc, exclude_email=cand.email)
        result = send_email_message(cand.email, subject, body_html, cc_emails=cc_list)

        if result["sent"]:
            cand.mail_sent_status = expected_flag
        db.add(
            AuditLog(
                actor_user_id=actor_user_id,
                company_id=company.id,
                action="EMAIL_AUTO_SENT" if result["sent"] else "EMAIL_SEND_FAILED",
                details={
                    "candidate_id": cand.id,
                    "email": cand.email,
                    "cc": result.get("cc", []),
                    "template_type": template_type,
                    "subject": subject,
                    "error": result.get("error"),
                },
            )
        )
        db.commit()
    except Exception as exc:
        logger.warning("Auto-outcome email failed for %s: %s", candidate_id, exc)
    finally:
        db.close()