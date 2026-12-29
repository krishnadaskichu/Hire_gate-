from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Optional, Union
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from app.auth import get_current_user
from app.config import settings
from app.database import get_db
from app.models import (
    AuditLog,
    CandidateEvaluated,
    CandidateStaging,
    Company,
    EmailTemplate,
    JobRole,
    User,
)
from app.routers.recruiter_router import _resolve_company
from app.services.email_service import (
    AVAILABLE_PLACEHOLDERS,
    DEFAULT_TEMPLATES,
    VALID_TEMPLATE_TYPES,
    build_interview_url,
    get_sender_email,
    is_smtp_configured,
    normalize_cc_list,
    render_template_text,
    send_email_batch,
    send_email_message,
)

router = APIRouter(prefix="/api/emails", tags=["Email Templates & Outreach"])

IST = timezone(timedelta(hours=5, minutes=30))
MAX_BULK_RECIPIENTS = 100
EMAIL_AUDIT_ACTIONS = (
    "EMAIL_TEMPLATE_UPDATED",
    "STAGING_EMAIL_SENT",
    "CANDIDATE_EMAIL_SENT",
    "EMAIL_BULK_SENT",
    "EMAIL_AUTO_SENT",
    "EMAIL_SEND_FAILED",
)


class UpsertTemplateRequest(BaseModel):
    subject: str = Field(..., min_length=2, max_length=255)
    body_html: str = Field(..., min_length=5, max_length=50000)
    cc_emails: Optional[Union[list[str], str]] = None


class PreviewTemplateRequest(BaseModel):
    subject: Optional[str] = Field(default=None, max_length=255)
    body_html: Optional[str] = Field(default=None, max_length=50000)
    cc_emails: Optional[Union[list[str], str]] = None
    staging_id: Optional[str] = None
    candidate_id: Optional[str] = None


class SendStagingEmailRequest(BaseModel):
    template_type: Literal["INVITE", "REMINDER"]
    cc_emails: Optional[Union[list[str], str]] = None
    subject_override: Optional[str] = Field(default=None, max_length=255)
    body_html_override: Optional[str] = Field(default=None, max_length=50000)
    dry_run: bool = False


class SendCandidateEmailRequest(BaseModel):
    template_type: Literal["SELECTION", "REJECTION"]
    cc_emails: Optional[Union[list[str], str]] = None
    subject_override: Optional[str] = Field(default=None, max_length=255)
    body_html_override: Optional[str] = Field(default=None, max_length=50000)
    dry_run: bool = False


class BulkSendStagingRequest(BaseModel):
    template_type: Literal["INVITE", "REMINDER"]
    staging_ids: list[str] = Field(default_factory=list)
    role_id: Optional[str] = None
    status_filter: Optional[str] = None
    cc_emails: Optional[Union[list[str], str]] = None
    subject_override: Optional[str] = Field(default=None, max_length=255)
    body_html_override: Optional[str] = Field(default=None, max_length=50000)
    skip_already_sent: bool = True
    dry_run: bool = False


class BulkSendCandidatesRequest(BaseModel):
    template_type: Literal["SELECTION", "REJECTION"]
    candidate_ids: list[str] = Field(default_factory=list)
    role_id: Optional[str] = None
    decision_status: Optional[str] = None
    cc_emails: Optional[Union[list[str], str]] = None
    subject_override: Optional[str] = Field(default=None, max_length=255)
    body_html_override: Optional[str] = Field(default=None, max_length=50000)
    skip_already_sent: bool = True
    dry_run: bool = False


def _format_ist(dt_utc_naive: Optional[datetime]) -> str:
    if not dt_utc_naive:
        return "TBD"
    return dt_utc_naive.replace(tzinfo=timezone.utc).astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")


def _validate_template_type(raw_type: str) -> str:
    clean = raw_type.strip().upper()
    if clean not in VALID_TEMPLATE_TYPES:
        allowed = ", ".join(VALID_TEMPLATE_TYPES)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid template type '{raw_type}'. Allowed: {allowed}",
        )
    return clean


def _get_effective_template(db: Session, company_id: str, template_type: str) -> dict[str, Any]:
    row = (
        db.query(EmailTemplate)
        .filter(
            EmailTemplate.company_id == company_id,
            EmailTemplate.template_type == template_type,
        )
        .first()
    )
    if row:
        return {
            "id": row.id,
            "company_id": row.company_id,
            "template_type": row.template_type,
            "subject": row.subject,
            "body_html": row.body_html,
            "cc_emails": list(row.cc_emails or []),
            "is_default": False,
            "updated_at": row.updated_at,
        }

    default_tpl = DEFAULT_TEMPLATES[template_type]
    return {
        "id": None,
        "company_id": company_id,
        "template_type": template_type,
        "subject": default_tpl["subject"],
        "body_html": default_tpl["body_html"],
        "cc_emails": [],
        "is_default": True,
        "updated_at": None,
    }


def _get_scheduled_slots_map(db: Session, company_id: str) -> dict[str, str]:
    logs = (
        db.query(AuditLog.details)
        .filter(
            AuditLog.company_id == company_id,
            AuditLog.action == "INTERVIEW_AUTO_RESCHEDULED",
        )
        .order_by(AuditLog.created_at.desc())
        .limit(500)
        .all()
    )
    slots: dict[str, str] = {}
    for (details,) in logs:
        if isinstance(details, dict):
            sid = details.get("staging_id")
            val = details.get("scheduled_for_ist")
            if sid and val and sid not in slots:
                slots[str(sid)] = str(val)
    return slots


def _already_emailed_staging_ids(db: Session, company_id: str, template_type: str) -> set[str]:
    logs = (
        db.query(AuditLog.details)
        .filter(
            AuditLog.company_id == company_id,
            AuditLog.action.in_(("STAGING_EMAIL_SENT", "EMAIL_AUTO_SENT")),
        )
        .all()
    )
    sent_ids: set[str] = set()
    for (details,) in logs:
        if (
            isinstance(details, dict)
            and details.get("template_type") == template_type
            and details.get("staging_id")
        ):
            sent_ids.add(str(details["staging_id"]))
    return sent_ids


def _staging_context(
    staging: CandidateStaging,
    role: JobRole,
    company: Company,
    scheduled_slot: str = "Not rescheduled",
) -> dict[str, Any]:
    return {
        "candidate_name": staging.full_name,
        "role_title": role.title,
        "company_name": company.name,
        "interview_link": build_interview_url(staging.invite_token),
        "expires_at_ist": _format_ist(staging.expires_at),
        "scheduled_for_ist": scheduled_slot,
        "ai_score": "Pending",
    }


def _candidate_context(
    candidate: CandidateEvaluated,
    role: JobRole,
    company: Company,
) -> dict[str, Any]:
    score_str = f"{float(candidate.ai_score):.1f}/100" if candidate.ai_score is not None else "Pending"
    return {
        "candidate_name": candidate.full_name,
        "role_title": role.title,
        "company_name": company.name,
        "interview_link": "",
        "expires_at_ist": "Completed",
        "scheduled_for_ist": "Completed",
        "ai_score": score_str,
    }


def _sample_context(company: Company) -> dict[str, Any]:
    sample_expiry = (datetime.now(timezone.utc) + timedelta(hours=48)).replace(tzinfo=None)
    return {
        "candidate_name": "Arjun Menon",
        "role_title": "AI Engineer",
        "company_name": company.name,
        "interview_link": build_interview_url("sample-preview-token"),
        "expires_at_ist": _format_ist(sample_expiry),
        "scheduled_for_ist": "Not rescheduled",
        "ai_score": "84.5/100",
    }


def _safe_parse_cc(raw_cc: Optional[Union[list[str], str]], exclude_email: Optional[str] = None) -> list[str]:
    try:
        return normalize_cc_list(raw_cc, exclude_email=exclude_email)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


# ---------- Status & Templates CRUD ----------
@router.get("/status")
def get_email_system_status(current_user: User = Depends(get_current_user)):
    return {
        "smtp_configured": is_smtp_configured(),
        "smtp_host": settings.SMTP_HOST,
        "smtp_port": settings.SMTP_PORT,
        "smtp_use_ssl": settings.SMTP_USE_SSL,
        "from_email": get_sender_email() if is_smtp_configured() else "",
        "from_name": settings.SMTP_FROM_NAME,
        "app_base_url": settings.APP_BASE_URL,
        "auto_send_enabled": settings.EMAIL_AUTO_SEND,
        "max_bulk_recipients": MAX_BULK_RECIPIENTS,
        "placeholders": AVAILABLE_PLACEHOLDERS,
    }


@router.get("/templates")
def list_email_templates(
    company_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    company = _resolve_company(db, current_user, company_id)
    return {
        "company_id": company.id,
        "company_name": company.name,
        "placeholders": AVAILABLE_PLACEHOLDERS,
        "templates": [_get_effective_template(db, company.id, t) for t in VALID_TEMPLATE_TYPES],
    }


@router.put("/templates/{template_type}")
def upsert_email_template(
    template_type: str,
    payload: UpsertTemplateRequest,
    company_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    tpl_type = _validate_template_type(template_type)
    company = _resolve_company(db, current_user, company_id)
    cc_list = _safe_parse_cc(payload.cc_emails)

    row = (
        db.query(EmailTemplate)
        .filter(
            EmailTemplate.company_id == company.id,
            EmailTemplate.template_type == tpl_type,
        )
        .first()
    )
    if row:
        row.subject = payload.subject.strip()
        row.body_html = payload.body_html.strip()
        row.cc_emails = cc_list
    else:
        row = EmailTemplate(
            company_id=company.id,
            template_type=tpl_type,
            subject=payload.subject.strip(),
            body_html=payload.body_html.strip(),
            cc_emails=cc_list,
        )
        db.add(row)

    db.add(
        AuditLog(
            actor_user_id=current_user.id,
            company_id=company.id,
            action="EMAIL_TEMPLATE_UPDATED",
            details={
                "template_type": tpl_type,
                "subject": payload.subject.strip(),
                "cc_count": len(cc_list),
            },
        )
    )
    db.commit()
    db.refresh(row)

    return {
        "id": row.id,
        "company_id": row.company_id,
        "template_type": row.template_type,
        "subject": row.subject,
        "body_html": row.body_html,
        "cc_emails": list(row.cc_emails or []),
        "is_default": False,
        "updated_at": row.updated_at,
    }


@router.post("/templates/{template_type}/preview")
def preview_email_template(
    template_type: str,
    payload: PreviewTemplateRequest,
    company_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    tpl_type = _validate_template_type(template_type)
    company = _resolve_company(db, current_user, company_id)
    tpl = _get_effective_template(db, company.id, tpl_type)

    raw_subject = payload.subject if payload.subject is not None else tpl["subject"]
    raw_body = payload.body_html if payload.body_html is not None else tpl["body_html"]
    raw_cc = payload.cc_emails if payload.cc_emails is not None else tpl["cc_emails"]

    context = _sample_context(company)
    to_email = "arjun.menon@example.com"

    if payload.staging_id:
        staging = db.query(CandidateStaging).filter(CandidateStaging.id == payload.staging_id).first()
        if not staging:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Staged applicant not found")
        role = db.query(JobRole).filter(JobRole.id == staging.role_id).first()
        if not role or role.company_id != company.id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Applicant not in this company")
        slot = _get_scheduled_slots_map(db, company.id).get(staging.id, "Not rescheduled")
        context = _staging_context(staging, role, company, slot)
        to_email = staging.email
    elif payload.candidate_id:
        cand = db.query(CandidateEvaluated).filter(CandidateEvaluated.id == payload.candidate_id).first()
        if not cand or cand.company_id != company.id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Evaluated candidate not found")
        role = db.query(JobRole).filter(JobRole.id == cand.role_id).first()
        if not role:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job role not found")
        context = _candidate_context(cand, role, company)
        to_email = cand.email

    cc_list = _safe_parse_cc(raw_cc, exclude_email=to_email)

    return {
        "template_type": tpl_type,
        "to_email": to_email,
        "cc_emails": cc_list,
        "subject": render_template_text(raw_subject, context, escape_html=False),
        "body_html": render_template_text(raw_body, context, escape_html=True),
        "placeholders": AVAILABLE_PLACEHOLDERS,
    }


# ---------- Bulk Send Endpoints ----------
@router.post("/staging/bulk-send")
def bulk_send_staging_emails(
    payload: BulkSendStagingRequest,
    company_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    company = _resolve_company(db, current_user, company_id)
    tpl = _get_effective_template(db, company.id, payload.template_type)
    raw_subject = payload.subject_override if payload.subject_override is not None else tpl["subject"]
    raw_body = payload.body_html_override if payload.body_html_override is not None else tpl["body_html"]
    raw_cc = payload.cc_emails if payload.cc_emails is not None else tpl["cc_emails"]
    base_cc = _safe_parse_cc(raw_cc)

    raw_ids = list(dict.fromkeys([s.strip() for s in payload.staging_ids if s and s.strip()]))
    if len(raw_ids) > MAX_BULK_RECIPIENTS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Bulk send is capped at {MAX_BULK_RECIPIENTS} recipients per batch.",
        )

    query = (
        db.query(CandidateStaging, JobRole)
        .join(JobRole, CandidateStaging.role_id == JobRole.id)
        .filter(JobRole.company_id == company.id)
    )
    if raw_ids:
        query = query.filter(CandidateStaging.id.in_(raw_ids))
    else:
        if payload.role_id:
            query = query.filter(CandidateStaging.role_id == payload.role_id)
        if payload.status_filter:
            query = query.filter(CandidateStaging.status == payload.status_filter.strip().upper())
        else:
            query = query.filter(CandidateStaging.status != "COMPLETED")

    rows = query.order_by(CandidateStaging.applied_at.desc()).all()
    if not raw_ids and len(rows) > MAX_BULK_RECIPIENTS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Filter matched {len(rows)} applicants (max {MAX_BULK_RECIPIENTS} per batch). Filter by role or status first.",
        )

    found_ids = {s.id for s, _ in rows}
    skipped: list[dict[str, str]] = [
        {"id": sid, "email": "", "reason": "Not found in this company"}
        for sid in raw_ids
        if sid not in found_ids
    ]

    slots_map = _get_scheduled_slots_map(db, company.id)
    emailed_invite_ids = (
        _already_emailed_staging_ids(db, company.id, "INVITE")
        if payload.skip_already_sent and payload.template_type == "INVITE"
        else set()
    )

    messages_to_send: list[dict[str, Any]] = []
    meta_records: list[tuple[CandidateStaging, JobRole, str]] = []

    for staging, role in rows:
        if staging.status == "COMPLETED":
            skipped.append({"id": staging.id, "email": staging.email, "reason": "Already completed screening"})
            continue
        if payload.skip_already_sent and payload.template_type == "REMINDER" and staging.status == "REMINDED":
            skipped.append({"id": staging.id, "email": staging.email, "reason": "Already reminded"})
            continue
        if payload.skip_already_sent and payload.template_type == "INVITE" and staging.id in emailed_invite_ids:
            skipped.append({"id": staging.id, "email": staging.email, "reason": "Invite email already sent"})
            continue

        ctx = _staging_context(staging, role, company, slots_map.get(staging.id, "Not rescheduled"))
        subject = render_template_text(raw_subject, ctx, escape_html=False)
        body_html = render_template_text(raw_body, ctx, escape_html=True)
        recipient_cc = _safe_parse_cc(base_cc, exclude_email=staging.email)

        messages_to_send.append(
            {
                "id": staging.id,
                "to_email": staging.email,
                "cc_emails": recipient_cc,
                "subject": subject,
                "body_html": body_html,
            }
        )
        meta_records.append((staging, role, subject))

    sample_preview = None
    if messages_to_send:
        first = messages_to_send[0]
        sample_preview = {
            "to": first["to_email"],
            "cc": first["cc_emails"],
            "subject": first["subject"],
            "body_html": first["body_html"],
        }

    recipients_preview = [
        {"id": s.id, "name": s.full_name, "email": s.email, "role_title": r.title, "status": s.status}
        for s, r, _ in meta_records[:20]
    ]

    if payload.dry_run:
        return {
            "mode": "dry_run",
            "smtp_configured": is_smtp_configured(),
            "would_send_count": len(messages_to_send),
            "sent_count": 0,
            "failed_count": 0,
            "skipped_count": len(skipped),
            "skipped": skipped[:30],
            "failed": [],
            "recipients_preview": recipients_preview,
            "sample_preview": sample_preview,
            "message": f"Dry run ready: {len(messages_to_send)} recipient(s) queued, {len(skipped)} skipped.",
        }

    if not messages_to_send:
        return {
            "mode": "noop",
            "smtp_configured": is_smtp_configured(),
            "would_send_count": 0,
            "sent_count": 0,
            "failed_count": 0,
            "skipped_count": len(skipped),
            "skipped": skipped[:30],
            "failed": [],
            "recipients_preview": [],
            "sample_preview": None,
            "message": "No eligible applicants to email (all selected were skipped).",
        }

    results = send_email_batch(messages_to_send, delay_seconds=0.25)
    sent_count = 0
    failed: list[dict[str, Any]] = []
    not_configured = False

    for (staging, role, subject), res in zip(meta_records, results):
        if res["sent"]:
            sent_count += 1
            if payload.template_type == "REMINDER" and staging.status == "INVITED":
                staging.status = "REMINDED"
            db.add(
                AuditLog(
                    actor_user_id=current_user.id,
                    company_id=company.id,
                    action="STAGING_EMAIL_SENT",
                    details={
                        "staging_id": staging.id,
                        "email": staging.email,
                        "cc": res["cc"],
                        "template_type": payload.template_type,
                        "role_title": role.title,
                        "subject": subject,
                        "bulk": True,
                    },
                )
            )
        else:
            if res["mode"] == "not_configured":
                not_configured = True
            failed.append({"id": staging.id, "email": staging.email, "error": res["error"]})

    if sent_count > 0 or (failed and not not_configured):
        db.add(
            AuditLog(
                actor_user_id=current_user.id,
                company_id=company.id,
                action="EMAIL_BULK_SENT" if sent_count > 0 else "EMAIL_SEND_FAILED",
                details={
                    "target": "staging",
                    "template_type": payload.template_type,
                    "sent_count": sent_count,
                    "failed_count": len(failed),
                    "skipped_count": len(skipped),
                    "cc": base_cc,
                },
            )
        )
        db.commit()

    msg = (
        "SMTP credentials are not configured in .env yet (SMTP_USER / SMTP_PASSWORD)."
        if not_configured and sent_count == 0
        else f"Sent {sent_count} {payload.template_type.lower()} email(s). Failed: {len(failed)}. Skipped: {len(skipped)}."
    )
    return {
        "mode": "not_configured" if not_configured and sent_count == 0 else "smtp",
        "smtp_configured": is_smtp_configured(),
        "would_send_count": len(messages_to_send),
        "sent_count": sent_count,
        "failed_count": len(failed),
        "skipped_count": len(skipped),
        "skipped": skipped[:30],
        "failed": failed[:30],
        "recipients_preview": recipients_preview,
        "sample_preview": sample_preview,
        "message": msg,
    }


@router.post("/candidates/bulk-send")
def bulk_send_candidate_emails(
    payload: BulkSendCandidatesRequest,
    company_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    company = _resolve_company(db, current_user, company_id)
    tpl = _get_effective_template(db, company.id, payload.template_type)
    raw_subject = payload.subject_override if payload.subject_override is not None else tpl["subject"]
    raw_body = payload.body_html_override if payload.body_html_override is not None else tpl["body_html"]
    raw_cc = payload.cc_emails if payload.cc_emails is not None else tpl["cc_emails"]
    base_cc = _safe_parse_cc(raw_cc)

    raw_ids = list(dict.fromkeys([s.strip() for s in payload.candidate_ids if s and s.strip()]))
    if len(raw_ids) > MAX_BULK_RECIPIENTS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Bulk send is capped at {MAX_BULK_RECIPIENTS} recipients per batch.",
        )

    query = (
        db.query(CandidateEvaluated, JobRole)
        .join(JobRole, CandidateEvaluated.role_id == JobRole.id)
        .filter(CandidateEvaluated.company_id == company.id)
    )
    if raw_ids:
        query = query.filter(CandidateEvaluated.id.in_(raw_ids))
    else:
        if payload.role_id:
            query = query.filter(CandidateEvaluated.role_id == payload.role_id)
        if payload.decision_status:
            query = query.filter(CandidateEvaluated.decision_status == payload.decision_status.strip().upper())

    rows = query.order_by(CandidateEvaluated.completed_at.desc()).all()
    if not raw_ids and len(rows) > MAX_BULK_RECIPIENTS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Filter matched {len(rows)} candidates (max {MAX_BULK_RECIPIENTS} per batch). Narrow the filter first.",
        )

    found_ids = {c.id for c, _ in rows}
    skipped: list[dict[str, str]] = [
        {"id": cid, "email": "", "reason": "Not found in this company"}
        for cid in raw_ids
        if cid not in found_ids
    ]

    expected_flag = "SELECTION_SENT" if payload.template_type == "SELECTION" else "REJECTION_SENT"
    messages_to_send: list[dict[str, Any]] = []
    meta_records: list[tuple[CandidateEvaluated, JobRole, str]] = []

    for cand, role in rows:
        if payload.skip_already_sent and cand.mail_sent_status == expected_flag:
            skipped.append({"id": cand.id, "email": cand.email, "reason": f"Already marked {expected_flag}"})
            continue

        ctx = _candidate_context(cand, role, company)
        subject = render_template_text(raw_subject, ctx, escape_html=False)
        body_html = render_template_text(raw_body, ctx, escape_html=True)
        recipient_cc = _safe_parse_cc(base_cc, exclude_email=cand.email)

        messages_to_send.append(
            {
                "id": cand.id,
                "to_email": cand.email,
                "cc_emails": recipient_cc,
                "subject": subject,
                "body_html": body_html,
            }
        )
        meta_records.append((cand, role, subject))

    sample_preview = None
    if messages_to_send:
        first = messages_to_send[0]
        sample_preview = {
            "to": first["to_email"],
            "cc": first["cc_emails"],
            "subject": first["subject"],
            "body_html": first["body_html"],
        }

    recipients_preview = [
        {"id": c.id, "name": c.full_name, "email": c.email, "role_title": r.title, "status": c.decision_status}
        for c, r, _ in meta_records[:20]
    ]

    if payload.dry_run:
        return {
            "mode": "dry_run",
            "smtp_configured": is_smtp_configured(),
            "would_send_count": len(messages_to_send),
            "sent_count": 0,
            "failed_count": 0,
            "skipped_count": len(skipped),
            "skipped": skipped[:30],
            "failed": [],
            "recipients_preview": recipients_preview,
            "sample_preview": sample_preview,
            "message": f"Dry run ready: {len(messages_to_send)} recipient(s) queued, {len(skipped)} skipped.",
        }

    if not messages_to_send:
        return {
            "mode": "noop",
            "smtp_configured": is_smtp_configured(),
            "would_send_count": 0,
            "sent_count": 0,
            "failed_count": 0,
            "skipped_count": len(skipped),
            "skipped": skipped[:30],
            "failed": [],
            "recipients_preview": [],
            "sample_preview": None,
            "message": "No eligible candidates to email (all selected were skipped).",
        }

    results = send_email_batch(messages_to_send, delay_seconds=0.25)
    sent_count = 0
    failed: list[dict[str, Any]] = []
    not_configured = False

    for (cand, role, subject), res in zip(meta_records, results):
        if res["sent"]:
            sent_count += 1
            cand.mail_sent_status = expected_flag
            db.add(
                AuditLog(
                    actor_user_id=current_user.id,
                    company_id=company.id,
                    action="CANDIDATE_EMAIL_SENT",
                    details={
                        "candidate_id": cand.id,
                        "email": cand.email,
                        "cc": res["cc"],
                        "template_type": payload.template_type,
                        "role_title": role.title,
                        "mail_sent_status": expected_flag,
                        "subject": subject,
                        "bulk": True,
                    },
                )
            )
        else:
            if res["mode"] == "not_configured":
                not_configured = True
            failed.append({"id": cand.id, "email": cand.email, "error": res["error"]})

    if sent_count > 0 or (failed and not not_configured):
        db.add(
            AuditLog(
                actor_user_id=current_user.id,
                company_id=company.id,
                action="EMAIL_BULK_SENT" if sent_count > 0 else "EMAIL_SEND_FAILED",
                details={
                    "target": "candidates",
                    "template_type": payload.template_type,
                    "sent_count": sent_count,
                    "failed_count": len(failed),
                    "skipped_count": len(skipped),
                    "cc": base_cc,
                },
            )
        )
        db.commit()

    msg = (
        "SMTP credentials are not configured in .env yet (SMTP_USER / SMTP_PASSWORD)."
        if not_configured and sent_count == 0
        else f"Sent {sent_count} {payload.template_type.lower()} email(s). Failed: {len(failed)}. Skipped: {len(skipped)}."
    )
    return {
        "mode": "not_configured" if not_configured and sent_count == 0 else "smtp",
        "smtp_configured": is_smtp_configured(),
        "would_send_count": len(messages_to_send),
        "sent_count": sent_count,
        "failed_count": len(failed),
        "skipped_count": len(skipped),
        "skipped": skipped[:30],
        "failed": failed[:30],
        "recipients_preview": recipients_preview,
        "sample_preview": sample_preview,
        "message": msg,
    }


# ---------- Single Send Endpoints ----------
@router.post("/staging/{staging_id}/send")
def send_staging_email(
    staging_id: str,
    payload: SendStagingEmailRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    staging = db.query(CandidateStaging).filter(CandidateStaging.id == staging_id).first()
    if not staging:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Staged applicant not found")

    role = db.query(JobRole).filter(JobRole.id == staging.role_id).first()
    if not role:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job role not found")
    company = _resolve_company(db, current_user, role.company_id)

    if staging.status == "COMPLETED":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Candidate has already completed screening. Use the Candidates tab for outcome emails.",
        )

    tpl = _get_effective_template(db, company.id, payload.template_type)
    slot = _get_scheduled_slots_map(db, company.id).get(staging.id, "Not rescheduled")
    context = _staging_context(staging, role, company, slot)

    raw_subject = payload.subject_override if payload.subject_override is not None else tpl["subject"]
    raw_body = payload.body_html_override if payload.body_html_override is not None else tpl["body_html"]
    raw_cc = payload.cc_emails if payload.cc_emails is not None else tpl["cc_emails"]

    subject = render_template_text(raw_subject, context, escape_html=False)
    body_html = render_template_text(raw_body, context, escape_html=True)
    cc_list = _safe_parse_cc(raw_cc, exclude_email=staging.email)

    if payload.dry_run:
        return {
            "sent": False,
            "mode": "dry_run",
            "to": staging.email,
            "cc": cc_list,
            "subject": subject,
            "body_html": body_html,
            "staging_status": staging.status,
            "message": "Preview generated (dry run — no email sent).",
        }

    result = send_email_message(
        to_email=staging.email,
        subject=subject,
        body_html=body_html,
        cc_emails=cc_list,
    )

    if result["sent"]:
        if payload.template_type == "REMINDER" and staging.status == "INVITED":
            staging.status = "REMINDED"
        db.add(
            AuditLog(
                actor_user_id=current_user.id,
                company_id=company.id,
                action="STAGING_EMAIL_SENT",
                details={
                    "staging_id": staging.id,
                    "email": staging.email,
                    "cc": result["cc"],
                    "template_type": payload.template_type,
                    "role_title": role.title,
                    "subject": subject,
                },
            )
        )
        db.commit()
        db.refresh(staging)
    elif result["mode"] == "smtp_error":
        db.add(
            AuditLog(
                actor_user_id=current_user.id,
                company_id=company.id,
                action="EMAIL_SEND_FAILED",
                details={
                    "staging_id": staging.id,
                    "email": staging.email,
                    "template_type": payload.template_type,
                    "error": result["error"],
                },
            )
        )
        db.commit()

    return {
        **result,
        "subject": subject,
        "body_html": body_html,
        "staging_status": staging.status,
        "message": (
            f"{payload.template_type.title()} email sent to {staging.email}."
            if result["sent"]
            else (result["error"] or "Email could not be sent.")
        ),
    }


@router.post("/candidates/{candidate_id}/send")
def send_candidate_email(
    candidate_id: str,
    payload: SendCandidateEmailRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    candidate = db.query(CandidateEvaluated).filter(CandidateEvaluated.id == candidate_id).first()
    if not candidate:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Evaluated candidate not found")

    company = _resolve_company(db, current_user, candidate.company_id)
    role = db.query(JobRole).filter(JobRole.id == candidate.role_id).first()
    if not role:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job role not found")

    tpl = _get_effective_template(db, company.id, payload.template_type)
    context = _candidate_context(candidate, role, company)

    raw_subject = payload.subject_override if payload.subject_override is not None else tpl["subject"]
    raw_body = payload.body_html_override if payload.body_html_override is not None else tpl["body_html"]
    raw_cc = payload.cc_emails if payload.cc_emails is not None else tpl["cc_emails"]

    subject = render_template_text(raw_subject, context, escape_html=False)
    body_html = render_template_text(raw_body, context, escape_html=True)
    cc_list = _safe_parse_cc(raw_cc, exclude_email=candidate.email)

    if payload.dry_run:
        return {
            "sent": False,
            "mode": "dry_run",
            "to": candidate.email,
            "cc": cc_list,
            "subject": subject,
            "body_html": body_html,
            "mail_sent_status": candidate.mail_sent_status,
            "message": "Preview generated (dry run — no email sent).",
        }

    result = send_email_message(
        to_email=candidate.email,
        subject=subject,
        body_html=body_html,
        cc_emails=cc_list,
    )

    if result["sent"]:
        candidate.mail_sent_status = (
            "SELECTION_SENT" if payload.template_type == "SELECTION" else "REJECTION_SENT"
        )
        db.add(
            AuditLog(
                actor_user_id=current_user.id,
                company_id=company.id,
                action="CANDIDATE_EMAIL_SENT",
                details={
                    "candidate_id": candidate.id,
                    "email": candidate.email,
                    "cc": result["cc"],
                    "template_type": payload.template_type,
                    "role_title": role.title,
                    "mail_sent_status": candidate.mail_sent_status,
                    "subject": subject,
                },
            )
        )
        db.commit()
        db.refresh(candidate)
    elif result["mode"] == "smtp_error":
        db.add(
            AuditLog(
                actor_user_id=current_user.id,
                company_id=company.id,
                action="EMAIL_SEND_FAILED",
                details={
                    "candidate_id": candidate.id,
                    "email": candidate.email,
                    "template_type": payload.template_type,
                    "error": result["error"],
                },
            )
        )
        db.commit()

    return {
        **result,
        "subject": subject,
        "body_html": body_html,
        "mail_sent_status": candidate.mail_sent_status,
        "message": (
            f"{payload.template_type.title()} email sent to {candidate.email}."
            if result["sent"]
            else (result["error"] or "Email could not be sent.")
        ),
    }


# ---------- Email Outreach Activity Log ----------
@router.get("/history")
def list_email_history(
    company_id: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    company = _resolve_company(db, current_user, company_id)
    logs = (
        db.query(AuditLog)
        .filter(
            AuditLog.company_id == company.id,
            AuditLog.action.in_(EMAIL_AUDIT_ACTIONS),
        )
        .order_by(AuditLog.created_at.desc())
        .limit(limit)
        .all()
    )

    actor_ids = {l.actor_user_id for l in logs if l.actor_user_id}
    actor_map = (
        {u.id: u.user_id for u in db.query(User).filter(User.id.in_(actor_ids)).all()}
        if actor_ids
        else {}
    )

    return [
        {
            "id": l.id,
            "action": l.action,
            "actor_user_id": actor_map.get(l.actor_user_id, "system"),
            "details": l.details or {},
            "created_at": l.created_at,
            "created_at_ist": _format_ist(l.created_at),
        }
        for l in logs
    ]