import html
import logging
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.auth import get_current_user
from app.config import settings
from app.database import SessionLocal, get_db
from app.models import AuditLog, CandidateStaging, Company, EmailTemplate, JobRole, User
from app.routers.recruiter_router import JD_UPLOAD_DIR, _resolve_company
from app.services.email_service import (
    build_interview_url,
    is_smtp_configured,
    normalize_cc_list,
    send_email_message,
)

logger = logging.getLogger(__name__)

public_router = APIRouter(prefix="/api/apply", tags=["Public Apply & 48h Gate"])
staging_router = APIRouter(prefix="/api/staging", tags=["Staging Gate Management"])

BASE_DIR = Path(__file__).resolve().parent.parent.parent
RESUME_UPLOAD_DIR = BASE_DIR / "uploads" / "resumes"
RESUME_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_RESUME_EXTENSIONS = {".pdf", ".doc", ".docx"}
MAX_RESUME_BYTES = 10 * 1024 * 1024  # 10 MB
INVITE_WINDOW_HOURS = 48
MAX_RESCHEDULE_DAYS = 14
RESCHEDULE_GRACE_HOURS = 24
MAX_AUTO_RESCHEDULES = 2

IST = timezone(timedelta(hours=5, minutes=30))
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class RescheduleRequest(BaseModel):
    scheduled_date: str = Field(..., description="Target date in YYYY-MM-DD (IST)")
    scheduled_time: str = Field(default="10:00", description="Target time in HH:MM 24-hour format (IST)")
    reason: Optional[str] = Field(default=None, max_length=500)


class ExtendWindowRequest(BaseModel):
    hours: int = Field(default=48, ge=1, le=168)


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _format_ist(dt_utc_naive: Optional[datetime]) -> Optional[str]:
    if not dt_utc_naive:
        return None
    aware_ist = dt_utc_naive.replace(tzinfo=timezone.utc).astimezone(IST)
    return aware_ist.strftime("%d %b %Y, %I:%M %p IST")


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def _save_resume_file(file: UploadFile) -> str:
    original_name = Path(file.filename or "").name
    ext = Path(original_name).suffix.lower()
    if ext not in ALLOWED_RESUME_EXTENSIONS:
        allowed = ", ".join(sorted(ALLOWED_RESUME_EXTENSIONS))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported resume file type '{ext}'. Allowed: {allowed}",
        )

    content = file.file.read(MAX_RESUME_BYTES + 1)
    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded resume file is empty",
        )
    if len(content) > MAX_RESUME_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Resume file exceeds the 10 MB limit",
        )

    RESUME_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    stored_name = f"{uuid.uuid4().hex}{ext}"
    (RESUME_UPLOAD_DIR / stored_name).write_bytes(content)
    return f"uploads/resumes/{stored_name}"


def _delete_file_safely(relative_path: Optional[str], allowed_root: Path) -> None:
    if not relative_path:
        return
    try:
        target = (BASE_DIR / relative_path).resolve()
        if target.is_relative_to(allowed_root.resolve()) and target.is_file():
            target.unlink()
    except OSError:
        pass


def _remaining_seconds(expires_at: datetime, now_utc: datetime) -> int:
    return max(0, int((expires_at - now_utc).total_seconds()))


def _build_short_invite_html(
    candidate_name: str,
    role_title: str,
    company_name: str,
    interview_url: str,
    expires_label: str,
) -> str:
    safe_name = html.escape(candidate_name, quote=True)
    safe_role = html.escape(role_title, quote=True)
    safe_company = html.escape(company_name, quote=True)
    safe_url = html.escape(interview_url, quote=True)
    safe_expiry = html.escape(expires_label, quote=True)
    safe_from = html.escape(settings.SMTP_FROM_NAME or "Acquarius Hire Gate", quote=True)
    return (
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;'
        'line-height:1.55;color:#222;max-width:520px;">'
        f"<p>Hi <strong>{safe_name}</strong>,</p>"
        f"<p>Thanks for applying for <strong>{safe_role}</strong> at "
        f"<strong>{safe_company}</strong>. Here is your AI screening link "
        f"(valid until <strong>{safe_expiry}</strong>):</p>"
        '<p style="margin:18px 0;">'
        f'<a href="{safe_url}" style="display:inline-block;padding:10px 18px;'
        "background:#c84b09;color:#ffffff;text-decoration:none;"
        'border-radius:8px;font-weight:700;">Start AI Screening</a></p>'
        '<p style="font-size:12px;color:#555;word-break:break-all;">'
        f'Direct link: <a href="{safe_url}" style="color:#2d7c8b;">{safe_url}</a></p>'
        f'<p style="margin-top:16px;">Best regards,<br />{safe_from}</p>'
        "</div>"
    )


def _build_short_reschedule_html(
    candidate_name: str,
    role_title: str,
    company_name: str,
    interview_url: str,
    scheduled_label: str,
    expires_label: str,
) -> str:
    safe_name = html.escape(candidate_name, quote=True)
    safe_role = html.escape(role_title, quote=True)
    safe_company = html.escape(company_name, quote=True)
    safe_url = html.escape(interview_url, quote=True)
    safe_slot = html.escape(scheduled_label, quote=True)
    safe_expiry = html.escape(expires_label, quote=True)
    safe_from = html.escape(settings.SMTP_FROM_NAME or "Acquarius Hire Gate", quote=True)
    return (
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;'
        'line-height:1.55;color:#222;max-width:520px;">'
        f"<p>Hi <strong>{safe_name}</strong>,</p>"
        f"<p>Your AI screening for <strong>{safe_role}</strong> at "
        f"<strong>{safe_company}</strong> is rescheduled to "
        f"<strong>{safe_slot}</strong>.</p>"
        f"<p>Use your new link below (valid until <strong>{safe_expiry}</strong>). "
        "Your previous link is no longer active.</p>"
        '<p style="margin:18px 0;">'
        f'<a href="{safe_url}" style="display:inline-block;padding:10px 18px;'
        "background:#c84b09;color:#ffffff;text-decoration:none;"
        'border-radius:8px;font-weight:700;">Open New Screening Link</a></p>'
        '<p style="font-size:12px;color:#555;word-break:break-all;">'
        f'Direct link: <a href="{safe_url}" style="color:#2d7c8b;">{safe_url}</a></p>'
        f'<p style="margin-top:16px;">Best regards,<br />{safe_from}</p>'
        "</div>"
    )


def _dispatch_gate_email(
    staging_id: str,
    company_id: str,
    role_id: str,
    email_kind: str = "INVITE",
    scheduled_label: Optional[str] = None,
    expires_label: Optional[str] = None,
) -> None:
    """Sends a concise invite or reschedule email using a fresh DB session."""
    db = SessionLocal()
    try:
        staging = db.query(CandidateStaging).filter(CandidateStaging.id == staging_id).first()
        role = db.query(JobRole).filter(JobRole.id == role_id).first()
        company = db.query(Company).filter(Company.id == company_id).first()
        if not staging or not role or not company or staging.status == "COMPLETED":
            return

        interview_url = build_interview_url(staging.invite_token)
        expiry_text = expires_label or _format_ist(staging.expires_at) or "TBD"

        if email_kind == "RESCHEDULE":
            tpl_type = "RESCHEDULE"
            subject = f"New AI Screening Link (Rescheduled) — {role.title} | {company.name}"
            body_html = _build_short_reschedule_html(
                candidate_name=staging.full_name,
                role_title=role.title,
                company_name=company.name,
                interview_url=interview_url,
                scheduled_label=scheduled_label or "your selected time",
                expires_label=expiry_text,
            )
        else:
            tpl_type = "INVITE"
            subject = f"Your AI Screening Link — {role.title} | {company.name}"
            body_html = _build_short_invite_html(
                candidate_name=staging.full_name,
                role_title=role.title,
                company_name=company.name,
                interview_url=interview_url,
                expires_label=expiry_text,
            )

        invite_tpl = (
            db.query(EmailTemplate)
            .filter(
                EmailTemplate.company_id == company.id,
                EmailTemplate.template_type == "INVITE",
            )
            .first()
        )
        raw_cc = list(invite_tpl.cc_emails or []) if invite_tpl else []

        try:
            cc_list = normalize_cc_list(raw_cc, exclude_email=staging.email)
        except ValueError as exc:
            logger.warning("Skipping invalid CC list for %s (%s): %s", company.id, tpl_type, exc)
            cc_list = []

        result = send_email_message(
            to_email=staging.email,
            subject=subject,
            body_html=body_html,
            cc_emails=cc_list,
        )
        if result.get("sent"):
            logger.info("Auto %s email sent to %s", tpl_type, staging.email)
            db.add(
                AuditLog(
                    actor_user_id=None,
                    company_id=company.id,
                    action="EMAIL_AUTO_SENT",
                    details={
                        "staging_id": staging.id,
                        "email": staging.email,
                        "cc": result.get("cc", []),
                        "template_type": tpl_type,
                        "role_title": role.title,
                        "subject": subject,
                        "auto": True,
                    },
                )
            )
            db.commit()
        else:
            logger.warning(
                "Auto %s email failed for %s (mode=%s): %s",
                tpl_type,
                staging.email,
                result.get("mode"),
                result.get("error"),
            )
            db.add(
                AuditLog(
                    actor_user_id=None,
                    company_id=company.id,
                    action="EMAIL_SEND_FAILED",
                    details={
                        "staging_id": staging.id,
                        "email": staging.email,
                        "template_type": tpl_type,
                        "mode": result.get("mode"),
                        "error": result.get("error") or "Unknown SMTP failure",
                        "auto": True,
                    },
                )
            )
            db.commit()
    except Exception as exc:
        db.rollback()
        logger.exception("Auto %s email failed for staging_id=%s: %s", email_kind, staging_id, exc)
    finally:
        db.close()


def _get_reschedule_meta(
    db: Session,
    company_id: str,
    staging_id: Optional[str] = None,
) -> dict[str, dict[str, Any]]:
    """Reads latest scheduled slot & reschedule count from audit_logs (no schema change)."""
    logs = (
        db.query(AuditLog)
        .filter(
            AuditLog.company_id == company_id,
            AuditLog.action == "INTERVIEW_AUTO_RESCHEDULED",
        )
        .order_by(AuditLog.created_at.desc())
        .all()
    )
    meta: dict[str, dict[str, Any]] = {}
    for log in logs:
        details = log.details or {}
        sid = details.get("staging_id")
        if not sid or (staging_id and sid != staging_id):
            continue
        entry = meta.setdefault(
            sid,
            {
                "scheduled_for_ist": details.get("scheduled_for_ist"),
                "reason": details.get("reason"),
                "count": 0,
            },
        )
        entry["count"] += 1
    return meta


def _expire_overdue_records(
    db: Session,
    company_id: Optional[str] = None,
) -> int:
    now_utc = _utc_now_naive()
    query = db.query(CandidateStaging).filter(
        CandidateStaging.status.in_(["INVITED", "REMINDED"]),
        CandidateStaging.expires_at < now_utc,
    )
    if company_id:
        query = query.join(JobRole, CandidateStaging.role_id == JobRole.id).filter(
            JobRole.company_id == company_id
        )

    overdue = query.all()
    if not overdue:
        return 0

    role_company_map = {
        r.id: r.company_id
        for r in db.query(JobRole)
        .filter(JobRole.id.in_({item.role_id for item in overdue}))
        .all()
    }
    for item in overdue:
        item.status = "EXPIRED"
        db.add(
            AuditLog(
                actor_user_id=None,
                company_id=role_company_map.get(item.role_id),
                action="INVITE_EXPIRED",
                details={"staging_id": item.id, "email": item.email},
            )
        )
    db.commit()
    return len(overdue)


def _get_public_role_and_company(db: Session, slug: str) -> tuple[JobRole, Company]:
    role = db.query(JobRole).filter(JobRole.slug == slug.strip()).first()
    if not role:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job role not found")

    company = db.query(Company).filter(Company.id == role.company_id).first()
    if not company or not company.is_active:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This job role is no longer available",
        )
    return role, company


def _serialize_staging_row(
    item: CandidateStaging,
    role_title: str,
    now_utc: datetime,
    reschedule_info: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    info = reschedule_info or {}
    return {
        "id": item.id,
        "role_id": item.role_id,
        "role_title": role_title,
        "full_name": item.full_name,
        "email": item.email,
        "phone": item.phone,
        "current_job_role": item.current_job_role,
        "current_company": item.current_company,
        "has_resume": bool(item.resume_url),
        "resume_download_url": f"/api/staging/{item.id}/resume" if item.resume_url else None,
        "status": item.status,
        "applied_at": item.applied_at,
        "applied_at_ist": _format_ist(item.applied_at),
        "scheduled_for_ist": info.get("scheduled_for_ist"),
        "reschedule_reason": info.get("reason"),
        "reschedule_count": int(info.get("count", 0)),
        "expires_at_utc": item.expires_at,
        "expires_at_ist": _format_ist(item.expires_at),
        "remaining_seconds": _remaining_seconds(item.expires_at, now_utc),
        "interview_path": f"/interview/{item.invite_token}",
    }


# ---------- Public 48-Hour Gate Endpoints ----------
@public_router.get("/gate/{token}")
def check_interview_gate(token: str, db: Session = Depends(get_db)):
    item = (
        db.query(CandidateStaging)
        .filter(CandidateStaging.invite_token == token.strip())
        .first()
    )
    if not item:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invalid interview link")

    role = db.query(JobRole).filter(JobRole.id == item.role_id).first()
    company = db.query(Company).filter(Company.id == role.company_id).first() if role else None
    if not role or not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Associated role not found")

    now_utc = _utc_now_naive()
    if item.status in ("INVITED", "REMINDED") and now_utc > item.expires_at:
        item.status = "EXPIRED"
        db.add(
            AuditLog(
                actor_user_id=None,
                company_id=company.id,
                action="INVITE_EXPIRED",
                details={"staging_id": item.id, "email": item.email},
            )
        )
        db.commit()
        db.refresh(item)

    reschedule_info = _get_reschedule_meta(db, company.id, staging_id=item.id).get(item.id, {})
    reschedule_count = int(reschedule_info.get("count", 0))
    rem = _remaining_seconds(item.expires_at, now_utc)
    can_start = item.status in ("INVITED", "REMINDED") and rem > 0 and company.is_active
    can_reschedule = (
        item.status in ("INVITED", "REMINDED", "EXPIRED", "RESCHEDULE_REQUESTED")
        and company.is_active
        and reschedule_count < MAX_AUTO_RESCHEDULES
    )

    return {
        "staging_id": item.id,
        "full_name": item.full_name,
        "email": item.email,
        "role_title": role.title,
        "role_slug": role.slug,
        "company_name": company.name,
        "company_logo_url": company.logo_url,
        "company_active": company.is_active,
        "status": item.status,
        "applied_at_ist": _format_ist(item.applied_at),
        "scheduled_for_ist": reschedule_info.get("scheduled_for_ist"),
        "reschedule_count": reschedule_count,
        "max_reschedules": MAX_AUTO_RESCHEDULES,
        "max_reschedule_days": MAX_RESCHEDULE_DAYS,
        "expires_at_utc": item.expires_at,
        "expires_at_ist": _format_ist(item.expires_at),
        "remaining_seconds": rem,
        "question_count": 5 + len(role.custom_questions or []),
        "can_start_interview": can_start,
        "can_request_reschedule": can_reschedule,
    }


@public_router.post("/gate/{token}/reschedule")
def auto_reschedule_interview(
    token: str,
    payload: RescheduleRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    item = (
        db.query(CandidateStaging)
        .filter(CandidateStaging.invite_token == token.strip())
        .first()
    )
    if not item:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invalid interview link")

    if item.status == "COMPLETED":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Interview is already completed",
        )

    role = db.query(JobRole).filter(JobRole.id == item.role_id).first()
    company = db.query(Company).filter(Company.id == role.company_id).first() if role else None
    if not role or not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Associated role not found")
    if not company.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This company workspace is currently paused",
        )

    current_count = int(
        _get_reschedule_meta(db, company.id, staging_id=item.id).get(item.id, {}).get("count", 0)
    )
    if current_count >= MAX_AUTO_RESCHEDULES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Auto-reschedule limit reached ({MAX_AUTO_RESCHEDULES} max). Please contact the recruiter.",
        )

    try:
        scheduled_ist = datetime.strptime(
            f"{payload.scheduled_date.strip()} {payload.scheduled_time.strip()}",
            "%Y-%m-%d %H:%M",
        ).replace(tzinfo=IST)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid date or time. Use YYYY-MM-DD and HH:MM (24-hour IST).",
        ) from exc

    now_ist = datetime.now(IST)
    if scheduled_ist < now_ist + timedelta(minutes=15):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please choose a date and time at least 15 minutes from now (IST).",
        )
    if scheduled_ist > now_ist + timedelta(days=MAX_RESCHEDULE_DAYS):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"You can only reschedule up to {MAX_RESCHEDULE_DAYS} days from today.",
        )

    scheduled_utc = scheduled_ist.astimezone(timezone.utc).replace(tzinfo=None)
    new_expires_at = scheduled_utc + timedelta(hours=RESCHEDULE_GRACE_HOURS)
    new_invite_token = secrets.token_urlsafe(32)

    item.status = "INVITED"
    item.expires_at = new_expires_at
    item.invite_token = new_invite_token

    scheduled_label = _format_ist(scheduled_utc)
    expires_label = _format_ist(new_expires_at)

    db.add(
        AuditLog(
            actor_user_id=None,
            company_id=company.id,
            action="INTERVIEW_AUTO_RESCHEDULED",
            details={
                "staging_id": item.id,
                "email": item.email,
                "role_title": role.title,
                "scheduled_for_ist": scheduled_label,
                "scheduled_for_utc": scheduled_utc.isoformat(),
                "expires_at_ist": expires_label,
                "token_rotated": True,
                "reason": (payload.reason or "").strip() or None,
            },
        )
    )
    db.commit()
    db.refresh(item)

    reschedule_email_queued = bool(settings.EMAIL_AUTO_SEND and is_smtp_configured())
    if reschedule_email_queued:
        background_tasks.add_task(
            _dispatch_gate_email,
            item.id,
            company.id,
            role.id,
            "RESCHEDULE",
            scheduled_label,
            expires_label,
        )

    message = (
        f"Scheduled for {scheduled_label}. A new screening link has been emailed and stays open until {expires_label}."
        if reschedule_email_queued
        else f"Scheduled for {scheduled_label}. Your new screening link stays open until {expires_label}."
    )

    return {
        "message": message,
        "status": item.status,
        "email": item.email,
        "scheduled_for_ist": scheduled_label,
        "expires_at_utc": item.expires_at,
        "expires_at_ist": expires_label,
        "remaining_seconds": _remaining_seconds(item.expires_at, _utc_now_naive()),
        "reschedule_count": current_count + 1,
        "max_reschedules": MAX_AUTO_RESCHEDULES,
        "invite_token": item.invite_token,
        "interview_path": f"/interview/{item.invite_token}",
        "reschedule_email_queued": reschedule_email_queued,
    }


# ---------- Public Job Role & Apply Form Endpoints ----------
@public_router.get("/{slug}")
def get_public_job_role(slug: str, db: Session = Depends(get_db)):
    role, company = _get_public_role_and_company(db, slug)
    return {
        "id": role.id,
        "title": role.title,
        "slug": role.slug,
        "company_name": company.name,
        "company_slug": company.slug,
        "company_logo_url": company.logo_url,
        "jd_text": role.jd_text,
        "has_jd_file": bool(role.jd_file_url),
        "jd_download_url": f"/api/apply/{role.slug}/jd-file" if role.jd_file_url else None,
        "is_open": role.is_open,
        "custom_question_count": len(role.custom_questions or []),
        "invite_window_hours": INVITE_WINDOW_HOURS,
    }


@public_router.get("/{slug}/jd-file")
def download_public_jd(slug: str, db: Session = Depends(get_db)):
    role, _ = _get_public_role_and_company(db, slug)
    if not role.jd_file_url:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No JD file attached to this role")

    file_path = (BASE_DIR / role.jd_file_url).resolve()
    if not file_path.is_relative_to(JD_UPLOAD_DIR.resolve()) or not file_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="JD file not found on server")

    safe_name = f"{_slugify(role.title) or 'jd'}{file_path.suffix}"
    return FileResponse(path=str(file_path), filename=safe_name, content_disposition_type="attachment")


@public_router.post("/{slug}", status_code=status.HTTP_201_CREATED)
def submit_application(
    slug: str,
    background_tasks: BackgroundTasks,
    full_name: str = Form(..., min_length=2, max_length=255),
    email: str = Form(..., max_length=255),
    phone: str = Form(..., min_length=7, max_length=50),
    current_job_role: str = Form(default="", max_length=255),
    current_company: str = Form(default="", max_length=255),
    resume: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    role, company = _get_public_role_and_company(db, slug)
    if not role.is_open:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Applications are currently closed for this job role",
        )

    clean_name = full_name.strip()
    clean_email = email.strip().lower()
    clean_phone = phone.strip()

    if len(clean_name) < 2:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Please enter your full name")
    if not EMAIL_PATTERN.match(clean_email):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Please enter a valid email address")
    if len(re.sub(r"\D", "", clean_phone)) < 7:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Please enter a valid phone number")

    existing = (
        db.query(CandidateStaging)
        .filter(
            CandidateStaging.role_id == role.id,
            CandidateStaging.email == clean_email,
        )
        .first()
    )
    if existing:
        now_utc = _utc_now_naive()
        if existing.status in ("INVITED", "REMINDED") and now_utc > existing.expires_at:
            existing.status = "EXPIRED"
            db.commit()

        messages = {
            "COMPLETED": "You have already completed the AI screening for this role.",
            "EXPIRED": "Your screening window for this role has expired. Open your original invite link to reschedule.",
            "RESCHEDULE_REQUESTED": "Open your original invite link to pick your new screening date.",
        }
        detail = messages.get(
            existing.status,
            "You have already applied for this role. Please use your existing screening link.",
        )
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)

    resume_rel_path = _save_resume_file(resume)
    now_utc = _utc_now_naive()
    expires_at = now_utc + timedelta(hours=INVITE_WINDOW_HOURS)
    invite_token = secrets.token_urlsafe(32)
    expires_label = _format_ist(expires_at)

    staging = CandidateStaging(
        role_id=role.id,
        full_name=clean_name,
        email=clean_email,
        phone=clean_phone,
        current_job_role=current_job_role.strip() or None,
        current_company=current_company.strip() or None,
        resume_url=resume_rel_path,
        invite_token=invite_token,
        status="INVITED",
        applied_at=now_utc,
        expires_at=expires_at,
    )

    try:
        db.add(staging)
        db.flush()
        db.add(
            AuditLog(
                actor_user_id=None,
                company_id=company.id,
                action="CANDIDATE_APPLIED",
                details={
                    "staging_id": staging.id,
                    "role_title": role.title,
                    "email": clean_email,
                    "expires_at_ist": expires_label,
                },
            )
        )
        db.commit()
        db.refresh(staging)
    except IntegrityError as exc:
        db.rollback()
        _delete_file_safely(resume_rel_path, RESUME_UPLOAD_DIR)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An application with this email already exists for this role.",
        ) from exc

    invite_email_queued = bool(settings.EMAIL_AUTO_SEND and is_smtp_configured())
    if invite_email_queued:
        background_tasks.add_task(
            _dispatch_gate_email,
            staging.id,
            company.id,
            role.id,
            "INVITE",
            None,
            expires_label,
        )

    return {
        "staging_id": staging.id,
        "full_name": staging.full_name,
        "role_title": role.title,
        "company_name": company.name,
        "status": staging.status,
        "applied_at_ist": _format_ist(staging.applied_at),
        "expires_at_utc": staging.expires_at,
        "expires_at_ist": expires_label,
        "remaining_seconds": _remaining_seconds(staging.expires_at, now_utc),
        "invite_token": staging.invite_token,
        "interview_path": f"/interview/{staging.invite_token}",
        "invite_email_queued": invite_email_queued,
        "message": "Application received! Complete your AI screening within 48 hours.",
    }


# ---------- Protected Staging Gate Management (Recruiter / Admin) ----------
@staging_router.get("")
def list_staging_candidates(
    role_id: Optional[str] = Query(default=None),
    status_filter: Optional[str] = Query(default=None, alias="status"),
    company_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    company = _resolve_company(db, current_user, company_id)
    _expire_overdue_records(db, company_id=company.id)

    query = (
        db.query(CandidateStaging, JobRole.title)
        .join(JobRole, CandidateStaging.role_id == JobRole.id)
        .filter(JobRole.company_id == company.id)
    )
    if role_id:
        query = query.filter(CandidateStaging.role_id == role_id)
    if status_filter:
        query = query.filter(CandidateStaging.status == status_filter.upper())

    rows = query.order_by(CandidateStaging.applied_at.desc()).all()
    meta_map = _get_reschedule_meta(db, company.id)
    now_utc = _utc_now_naive()
    return [
        _serialize_staging_row(item, title, now_utc, meta_map.get(item.id))
        for item, title in rows
    ]


@staging_router.post("/sweep-expired")
def sweep_expired_invites(
    company_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    company = _resolve_company(db, current_user, company_id)
    count = _expire_overdue_records(db, company_id=company.id)
    return {"expired_count": count, "company_name": company.name}


@staging_router.get("/{staging_id}/resume")
def download_staging_resume(
    staging_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    item = db.query(CandidateStaging).filter(CandidateStaging.id == staging_id).first()
    if not item:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Candidate record not found")

    role = db.query(JobRole).filter(JobRole.id == item.role_id).first()
    if not role:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job role not found")
    _resolve_company(db, current_user, role.company_id)

    if not item.resume_url:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No resume file found")

    file_path = (BASE_DIR / item.resume_url).resolve()
    if not file_path.is_relative_to(RESUME_UPLOAD_DIR.resolve()) or not file_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resume file missing on server")

    safe_name = f"{_slugify(item.full_name) or 'resume'}{file_path.suffix}"
    return FileResponse(path=str(file_path), filename=safe_name, content_disposition_type="attachment")


@staging_router.post("/{staging_id}/remind")
def mark_candidate_reminded(
    staging_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    item = db.query(CandidateStaging).filter(CandidateStaging.id == staging_id).first()
    if not item:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Candidate record not found")

    role = db.query(JobRole).filter(JobRole.id == item.role_id).first()
    if not role:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job role not found")
    company = _resolve_company(db, current_user, role.company_id)

    if item.status not in ("INVITED", "REMINDED"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot send reminder when status is {item.status}",
        )

    item.status = "REMINDED"
    db.add(
        AuditLog(
            actor_user_id=current_user.id,
            company_id=company.id,
            action="INTERVIEW_REMINDER_LOGGED",
            details={"staging_id": item.id, "email": item.email, "role_title": role.title},
        )
    )
    db.commit()
    db.refresh(item)
    meta = _get_reschedule_meta(db, company.id, staging_id=item.id).get(item.id)
    return _serialize_staging_row(item, role.title, _utc_now_naive(), meta)


@staging_router.post("/{staging_id}/extend")
def extend_candidate_window(
    staging_id: str,
    payload: ExtendWindowRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    item = db.query(CandidateStaging).filter(CandidateStaging.id == staging_id).first()
    if not item:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Candidate record not found")

    role = db.query(JobRole).filter(JobRole.id == item.role_id).first()
    if not role:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job role not found")
    company = _resolve_company(db, current_user, role.company_id)

    if item.status == "COMPLETED":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Candidate has already completed the screening interview",
        )

    now_utc = _utc_now_naive()
    item.expires_at = now_utc + timedelta(hours=payload.hours)
    item.status = "INVITED"

    db.add(
        AuditLog(
            actor_user_id=current_user.id,
            company_id=company.id,
            action="INTERVIEW_WINDOW_EXTENDED",
            details={
                "staging_id": item.id,
                "email": item.email,
                "hours": payload.hours,
                "new_expires_at_ist": _format_ist(item.expires_at),
            },
        )
    )
    db.commit()
    db.refresh(item)
    meta = _get_reschedule_meta(db, company.id, staging_id=item.id).get(item.id)
    return _serialize_staging_row(item, role.title, now_utc, meta)