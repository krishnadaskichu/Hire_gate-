import json
import logging
import re
import uuid
from datetime import date
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.database import get_db
from app.models import (
    AuditLog,
    CandidateEvaluated,
    CandidateStaging,
    Company,
    CustomFieldDefinition,
    DailyRoleLog,
    EmailTemplate,
    JobRole,
    User,
)
from app.schemas import CustomFieldResponse, DailyRoleLogCreate, DailyRoleLogResponse
from app.services.email_service import (
    DEFAULT_TEMPLATES,
    get_sender_email,
    is_smtp_configured,
    normalize_cc_list,
    render_template_text,
    send_email_batch,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/recruiter", tags=["Recruiter Portal"])

BASE_DIR = Path(__file__).resolve().parent.parent.parent
JD_UPLOAD_DIR = BASE_DIR / "uploads" / "jds"
JD_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_JD_EXTENSIONS = {".pdf", ".doc", ".docx", ".txt", ".md"}
MAX_JD_BYTES = 10 * 1024 * 1024  # 10 MB

MAIL_SENT_STATUS_BY_TYPE: dict[str, str] = {
    "SELECTION": "SELECTION_SENT",
    "REJECTION": "REJECTION_SENT",
}


class JobRoleUpdate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=2, max_length=255)
    jd_text: Optional[str] = None
    custom_questions: Optional[list[str]] = None
    is_open: Optional[bool] = None


class BotOutreachRequest(BaseModel):
    role_id: str = Field(..., min_length=1)
    target_status: str = Field(..., description="SELECTED or REJECTED")
    company_id: Optional[str] = None
    force_resend: bool = False


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def _parse_questions(raw: str) -> list[str]:
    text = (raw or "").strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(q).strip() for q in parsed if str(q).strip()]
        except json.JSONDecodeError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="custom_questions must be a valid JSON list or newline-separated text",
            ) from exc
    return [line.strip() for line in text.splitlines() if line.strip()]


def _resolve_company(
    db: Session,
    current_user: User,
    requested_company_id: Optional[str] = None,
) -> Company:
    if current_user.role == "RECRUITER":
        if not current_user.company_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Recruiter account is not assigned to a company",
            )
        if requested_company_id and requested_company_id != current_user.company_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied for this company",
            )
        company_id = current_user.company_id
    else:
        if not requested_company_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="ADMIN requests must pass company_id",
            )
        company_id = requested_company_id

    company = db.query(Company).filter(Company.id == company_id).first()
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")
    if not company.is_active and current_user.role != "ADMIN":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Company account is currently inactive",
        )
    return company


def _save_jd_file(file: UploadFile) -> tuple[str, Optional[str]]:
    original_name = Path(file.filename or "").name
    ext = Path(original_name).suffix.lower()
    if ext not in ALLOWED_JD_EXTENSIONS:
        allowed = ", ".join(sorted(ALLOWED_JD_EXTENSIONS))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported JD file type '{ext}'. Allowed: {allowed}",
        )

    content = file.file.read(MAX_JD_BYTES + 1)
    if not content:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Uploaded JD file is empty")
    if len(content) > MAX_JD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="JD file exceeds the 10 MB limit",
        )

    JD_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    stored_name = f"{uuid.uuid4().hex}{ext}"
    dest = JD_UPLOAD_DIR / stored_name
    dest.write_bytes(content)

    extracted_text: Optional[str] = None
    if ext in {".txt", ".md"}:
        extracted_text = content.decode("utf-8", errors="ignore").strip() or None

    relative_path = f"uploads/jds/{stored_name}"
    return relative_path, extracted_text


def _delete_jd_file_safely(relative_path: Optional[str]) -> None:
    if not relative_path:
        return
    try:
        candidate = (BASE_DIR / relative_path).resolve()
        if candidate.is_relative_to(JD_UPLOAD_DIR.resolve()) and candidate.is_file():
            candidate.unlink()
    except OSError:
        pass


def _serialize_role(
    role: JobRole,
    staging_count: int = 0,
    evaluated_count: int = 0,
) -> dict[str, Any]:
    return {
        "id": role.id,
        "company_id": role.company_id,
        "title": role.title,
        "slug": role.slug,
        "jd_text": role.jd_text,
        "jd_file_name": Path(role.jd_file_url).name if role.jd_file_url else None,
        "jd_download_url": f"/api/recruiter/roles/{role.id}/jd-file" if role.jd_file_url else None,
        "custom_questions": role.custom_questions or [],
        "is_open": role.is_open,
        "apply_path": f"/apply/{role.slug}",
        "staging_count": staging_count,
        "evaluated_count": evaluated_count,
        "created_at": role.created_at,
    }


def _get_role_for_user(db: Session, current_user: User, role_id: str) -> tuple[JobRole, Company]:
    role = db.query(JobRole).filter(JobRole.id == role_id).first()
    if not role:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job role not found")
    company = _resolve_company(db, current_user, role.company_id)
    return role, company


def _load_template(
    db: Session,
    company_id: str,
    template_type: str,
) -> tuple[str, str, list[str]]:
    tpl = (
        db.query(EmailTemplate)
        .filter(
            EmailTemplate.company_id == company_id,
            EmailTemplate.template_type == template_type,
        )
        .first()
    )
    defaults = DEFAULT_TEMPLATES[template_type]
    subject = (tpl.subject if tpl and tpl.subject else defaults["subject"]).strip()
    body_html = (tpl.body_html if tpl and tpl.body_html else defaults["body_html"]).strip()
    raw_cc = tpl.cc_emails if tpl and tpl.cc_emails else []
    try:
        cc_list = normalize_cc_list(raw_cc)
    except ValueError:
        cc_list = []
    return subject, body_html, cc_list


def _already_sent_candidate_ids(
    db: Session,
    company_id: str,
    role_id: str,
    template_type: str,
) -> set[str]:
    sent_ids: set[str] = set()
    rows = (
        db.query(AuditLog)
        .filter(AuditLog.company_id == company_id)
        .order_by(AuditLog.created_at.desc())
        .limit(5000)
        .all()
    )
    role_id_str = str(role_id)
    for row in rows:
        action = str(row.action or "").upper()
        if action not in {"EMAIL_SENT", "EMAIL_AUTO_SENT", "BOT_EMAIL_SENT"}:
            continue
        details = row.details if isinstance(row.details, dict) else {}
        if str(details.get("template_type", "")).upper() != template_type:
            continue
        if str(details.get("role_id", "")) != role_id_str:
            continue
        cid = details.get("candidate_id")
        if cid is not None:
            sent_ids.add(str(cid))
    return sent_ids


def _sync_daily_kpi_for_company(db: Session, company_id: str) -> None:
    """Auto-populates daily_role_logs counts from CandidateStaging and CandidateEvaluated."""
    roles = db.query(JobRole).filter(JobRole.company_id == company_id).all()
    if not roles:
        return
    role_ids = [r.id for r in roles]

    applied_rows = (
        db.query(
            CandidateStaging.role_id,
            func.date(CandidateStaging.applied_at),
            func.count(CandidateStaging.id),
        )
        .filter(CandidateStaging.role_id.in_(role_ids))
        .group_by(CandidateStaging.role_id, func.date(CandidateStaging.applied_at))
        .all()
    )

    attended_rows = (
        db.query(
            CandidateEvaluated.role_id,
            func.date(CandidateEvaluated.completed_at),
            func.count(CandidateEvaluated.id),
        )
        .filter(
            CandidateEvaluated.company_id == company_id,
            CandidateEvaluated.role_id.in_(role_ids),
        )
        .group_by(CandidateEvaluated.role_id, func.date(CandidateEvaluated.completed_at))
        .all()
    )

    rejected_rows = (
        db.query(
            CandidateEvaluated.role_id,
            func.date(CandidateEvaluated.completed_at),
            func.count(CandidateEvaluated.id),
        )
        .filter(
            CandidateEvaluated.company_id == company_id,
            CandidateEvaluated.role_id.in_(role_ids),
            CandidateEvaluated.decision_status == "REJECTED",
        )
        .group_by(CandidateEvaluated.role_id, func.date(CandidateEvaluated.completed_at))
        .all()
    )

    buckets: dict[tuple[str, date], dict[str, int]] = {}

    for rid, d, cnt in applied_rows:
        if d is None:
            continue
        b = buckets.setdefault((rid, d), {"applied": 0, "attended": 0, "rejected": 0})
        b["applied"] = int(cnt)

    for rid, d, cnt in attended_rows:
        if d is None:
            continue
        b = buckets.setdefault((rid, d), {"applied": 0, "attended": 0, "rejected": 0})
        b["attended"] = int(cnt)

    for rid, d, cnt in rejected_rows:
        if d is None:
            continue
        b = buckets.setdefault((rid, d), {"applied": 0, "attended": 0, "rejected": 0})
        b["rejected"] = int(cnt)

    if not buckets:
        return

    existing_logs = {
        (log.role_id, log.log_date): log
        for log in db.query(DailyRoleLog).filter(DailyRoleLog.company_id == company_id).all()
    }

    changed = False
    for (rid, log_date), counts in buckets.items():
        log = existing_logs.get((rid, log_date))
        if log:
            if (
                log.applied_count != counts["applied"]
                or log.attended_count != counts["attended"]
                or log.rejected_count != counts["rejected"]
            ):
                log.applied_count = counts["applied"]
                log.attended_count = counts["attended"]
                log.rejected_count = counts["rejected"]
                changed = True
        else:
            db.add(
                DailyRoleLog(
                    company_id=company_id,
                    role_id=rid,
                    log_date=log_date,
                    applied_count=counts["applied"],
                    attended_count=counts["attended"],
                    rejected_count=counts["rejected"],
                    extra_fields={},
                    notes=None,
                )
            )
            changed = True

    if changed:
        db.commit()


# ---------- Overview Stats ----------
@router.get("/stats")
def get_recruiter_stats(
    company_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    company = _resolve_company(db, current_user, company_id)
    _sync_daily_kpi_for_company(db, company.id)
    today = date.today()

    total_roles = db.query(JobRole).filter(JobRole.company_id == company.id).count()
    open_roles = (
        db.query(JobRole)
        .filter(JobRole.company_id == company.id, JobRole.is_open == True)
        .count()
    )
    staging_total = (
        db.query(CandidateStaging)
        .join(JobRole, CandidateStaging.role_id == JobRole.id)
        .filter(JobRole.company_id == company.id)
        .count()
    )
    staging_pending = (
        db.query(CandidateStaging)
        .join(JobRole, CandidateStaging.role_id == JobRole.id)
        .filter(
            JobRole.company_id == company.id,
            CandidateStaging.status.in_(["INVITED", "REMINDED", "RESCHEDULE_REQUESTED"]),
        )
        .count()
    )
    evaluated_count = (
        db.query(CandidateEvaluated)
        .filter(CandidateEvaluated.company_id == company.id)
        .count()
    )
    selected_count = (
        db.query(CandidateEvaluated)
        .filter(
            CandidateEvaluated.company_id == company.id,
            CandidateEvaluated.decision_status == "SELECTED",
        )
        .count()
    )
    shortlisted_count = (
        db.query(CandidateEvaluated)
        .filter(
            CandidateEvaluated.company_id == company.id,
            CandidateEvaluated.decision_status == "SHORTLISTED",
        )
        .count()
    )
    rejected_count = (
        db.query(CandidateEvaluated)
        .filter(
            CandidateEvaluated.company_id == company.id,
            CandidateEvaluated.decision_status == "REJECTED",
        )
        .count()
    )

    today_totals = (
        db.query(
            func.coalesce(func.sum(DailyRoleLog.applied_count), 0),
            func.coalesce(func.sum(DailyRoleLog.attended_count), 0),
            func.coalesce(func.sum(DailyRoleLog.rejected_count), 0),
        )
        .filter(DailyRoleLog.company_id == company.id, DailyRoleLog.log_date == today)
        .one()
    )

    custom_fields_count = (
        db.query(CustomFieldDefinition)
        .filter(CustomFieldDefinition.company_id == company.id)
        .count()
    )

    return {
        "company_id": company.id,
        "company_name": company.name,
        "company_slug": company.slug,
        "total_roles": total_roles,
        "open_roles": open_roles,
        "staging_total": staging_total,
        "staging_pending": staging_pending,
        "evaluated_count": evaluated_count,
        "shortlisted_count": shortlisted_count,
        "selected_count": selected_count,
        "rejected_count": rejected_count,
        "today_applied": int(today_totals[0]),
        "today_attended": int(today_totals[1]),
        "today_rejected": int(today_totals[2]),
        "custom_fields_count": custom_fields_count,
    }


# ---------- No-Code Custom Fields (Read-Only for Company Portal) ----------
@router.get("/custom-fields", response_model=list[CustomFieldResponse])
def list_company_custom_fields(
    scope: Optional[str] = Query(default=None),
    company_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    company = _resolve_company(db, current_user, company_id)
    query = db.query(CustomFieldDefinition).filter(CustomFieldDefinition.company_id == company.id)
    if scope:
        query = query.filter(CustomFieldDefinition.scope == scope.upper())
    return query.order_by(CustomFieldDefinition.created_at.asc()).all()


# ---------- Job Roles ----------
@router.get("/roles")
def list_roles(
    company_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    company = _resolve_company(db, current_user, company_id)
    roles = (
        db.query(JobRole)
        .filter(JobRole.company_id == company.id)
        .order_by(JobRole.created_at.desc())
        .all()
    )

    staging_counts = dict(
        db.query(CandidateStaging.role_id, func.count(CandidateStaging.id))
        .join(JobRole, CandidateStaging.role_id == JobRole.id)
        .filter(JobRole.company_id == company.id)
        .group_by(CandidateStaging.role_id)
        .all()
    )
    evaluated_counts = dict(
        db.query(CandidateEvaluated.role_id, func.count(CandidateEvaluated.id))
        .filter(CandidateEvaluated.company_id == company.id)
        .group_by(CandidateEvaluated.role_id)
        .all()
    )

    return [
        _serialize_role(
            r,
            staging_count=int(staging_counts.get(r.id, 0)),
            evaluated_count=int(evaluated_counts.get(r.id, 0)),
        )
        for r in roles
    ]


@router.post("/roles", status_code=status.HTTP_201_CREATED)
def create_role(
    title: str = Form(..., min_length=2, max_length=255),
    jd_text: str = Form(default=""),
    custom_questions: str = Form(default=""),
    is_open: bool = Form(default=True),
    company_id: Optional[str] = Form(default=None),
    jd_file: Optional[UploadFile] = File(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    company = _resolve_company(db, current_user, company_id or None)
    clean_title = title.strip()
    if len(clean_title) < 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Job title must be at least 2 characters",
        )

    base_slug = _slugify(f"{company.slug}-{clean_title}")
    if not base_slug:
        base_slug = f"role-{uuid.uuid4().hex[:8]}"
    slug = base_slug
    if db.query(JobRole).filter(JobRole.slug == slug).first():
        slug = f"{base_slug}-{uuid.uuid4().hex[:6]}"

    questions = _parse_questions(custom_questions)
    clean_jd_text = jd_text.strip() or None
    jd_file_url: Optional[str] = None

    if jd_file and jd_file.filename:
        jd_file_url, extracted = _save_jd_file(jd_file)
        if not clean_jd_text and extracted:
            clean_jd_text = extracted

    role = JobRole(
        company_id=company.id,
        title=clean_title,
        slug=slug,
        jd_text=clean_jd_text,
        jd_file_url=jd_file_url,
        custom_questions=questions,
        is_open=is_open,
    )
    db.add(role)
    db.flush()

    db.add(
        AuditLog(
            actor_user_id=current_user.id,
            company_id=company.id,
            action="JOB_ROLE_CREATED",
            details={
                "role_id": role.id,
                "title": role.title,
                "slug": role.slug,
                "has_jd_file": bool(jd_file_url),
                "question_count": len(questions),
            },
        )
    )
    db.commit()
    db.refresh(role)
    return _serialize_role(role)


@router.get("/roles/{role_id}")
def get_role(
    role_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    role, _ = _get_role_for_user(db, current_user, role_id)
    staging_count = db.query(CandidateStaging).filter(CandidateStaging.role_id == role.id).count()
    evaluated_count = db.query(CandidateEvaluated).filter(CandidateEvaluated.role_id == role.id).count()
    return _serialize_role(role, staging_count=staging_count, evaluated_count=evaluated_count)


@router.patch("/roles/{role_id}")
def update_role(
    role_id: str,
    payload: JobRoleUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    role, company = _get_role_for_user(db, current_user, role_id)

    if payload.title is not None:
        role.title = payload.title.strip()
    if payload.jd_text is not None:
        role.jd_text = payload.jd_text.strip() or None
    if payload.custom_questions is not None:
        role.custom_questions = [q.strip() for q in payload.custom_questions if q.strip()]
    if payload.is_open is not None:
        role.is_open = payload.is_open

    db.add(
        AuditLog(
            actor_user_id=current_user.id,
            company_id=company.id,
            action="JOB_ROLE_UPDATED",
            details={"role_id": role.id, "title": role.title, "is_open": role.is_open},
        )
    )
    db.commit()
    db.refresh(role)
    return _serialize_role(role)


@router.patch("/roles/{role_id}/toggle")
def toggle_role_status(
    role_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    role, company = _get_role_for_user(db, current_user, role_id)
    role.is_open = not role.is_open

    db.add(
        AuditLog(
            actor_user_id=current_user.id,
            company_id=company.id,
            action="JOB_ROLE_STATUS_CHANGED",
            details={"role_id": role.id, "title": role.title, "is_open": role.is_open},
        )
    )
    db.commit()
    db.refresh(role)
    return _serialize_role(role)


@router.post("/roles/{role_id}/jd-upload")
def upload_role_jd(
    role_id: str,
    jd_file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    role, company = _get_role_for_user(db, current_user, role_id)
    new_path, extracted = _save_jd_file(jd_file)
    old_path = role.jd_file_url

    role.jd_file_url = new_path
    if not role.jd_text and extracted:
        role.jd_text = extracted

    db.add(
        AuditLog(
            actor_user_id=current_user.id,
            company_id=company.id,
            action="JOB_ROLE_JD_UPLOADED",
            details={"role_id": role.id, "title": role.title, "file_name": Path(new_path).name},
        )
    )
    db.commit()
    db.refresh(role)

    _delete_jd_file_safely(old_path)
    return _serialize_role(role)


@router.get("/roles/{role_id}/jd-file")
def download_role_jd(
    role_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    role, _ = _get_role_for_user(db, current_user, role_id)
    if not role.jd_file_url:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No JD file uploaded for this role")

    file_path = (BASE_DIR / role.jd_file_url).resolve()
    if not file_path.is_relative_to(JD_UPLOAD_DIR.resolve()) or not file_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="JD file not found on server")

    safe_download_name = f"{_slugify(role.title) or 'jd'}{file_path.suffix}"
    return FileResponse(
        path=str(file_path),
        filename=safe_download_name,
        content_disposition_type="attachment",
    )


# ---------- Daily Role KPI Logs (Auto-Synced) ----------
@router.get("/daily-logs")
def list_daily_logs(
    role_id: Optional[str] = Query(default=None),
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    company_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    company = _resolve_company(db, current_user, company_id)
    _sync_daily_kpi_for_company(db, company.id)

    query = db.query(DailyRoleLog).filter(DailyRoleLog.company_id == company.id)
    if role_id:
        query = query.filter(DailyRoleLog.role_id == role_id)
    if date_from:
        query = query.filter(DailyRoleLog.log_date >= date_from)
    if date_to:
        query = query.filter(DailyRoleLog.log_date <= date_to)

    logs = query.order_by(DailyRoleLog.log_date.desc(), DailyRoleLog.created_at.desc()).all()
    roles = {r.id: r.title for r in db.query(JobRole).filter(JobRole.company_id == company.id).all()}
    users = {u.id: u.user_id for u in db.query(User).all()}

    results = []
    for log in logs:
        item = DailyRoleLogResponse.model_validate(log).model_dump()
        item["role_title"] = roles.get(log.role_id, "Unknown Role")
        item["created_by_user_id"] = users.get(log.created_by, "—") if log.created_by else "auto"
        results.append(item)
    return results


@router.post("/daily-logs", response_model=DailyRoleLogResponse, status_code=status.HTTP_201_CREATED)
def upsert_daily_log(
    payload: DailyRoleLogCreate,
    company_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    company = _resolve_company(db, current_user, company_id)
    role = (
        db.query(JobRole)
        .filter(JobRole.id == payload.role_id, JobRole.company_id == company.id)
        .first()
    )
    if not role:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Job role not found for this company",
        )

    existing = (
        db.query(DailyRoleLog)
        .filter(
            DailyRoleLog.role_id == payload.role_id,
            DailyRoleLog.log_date == payload.log_date,
        )
        .first()
    )

    if existing:
        existing.applied_count = payload.applied_count
        existing.attended_count = payload.attended_count
        existing.rejected_count = payload.rejected_count
        existing.extra_fields = payload.extra_fields or {}
        existing.notes = payload.notes.strip() if payload.notes else None
        existing.created_by = current_user.id
        target = existing
        action = "DAILY_LOG_UPDATED"
    else:
        target = DailyRoleLog(
            company_id=company.id,
            role_id=payload.role_id,
            log_date=payload.log_date,
            applied_count=payload.applied_count,
            attended_count=payload.attended_count,
            rejected_count=payload.rejected_count,
            extra_fields=payload.extra_fields or {},
            notes=payload.notes.strip() if payload.notes else None,
            created_by=current_user.id,
        )
        db.add(target)
        db.flush()
        action = "DAILY_LOG_CREATED"

    db.add(
        AuditLog(
            actor_user_id=current_user.id,
            company_id=company.id,
            action=action,
            details={
                "role_title": role.title,
                "log_date": str(payload.log_date),
                "applied": payload.applied_count,
                "attended": payload.attended_count,
                "rejected": payload.rejected_count,
            },
        )
    )
    db.commit()
    db.refresh(target)
    return target


@router.delete("/daily-logs/{log_id}")
def delete_daily_log(
    log_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    log = db.query(DailyRoleLog).filter(DailyRoleLog.id == log_id).first()
    if not log:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Daily log not found")
    company = _resolve_company(db, current_user, log.company_id)

    db.add(
        AuditLog(
            actor_user_id=current_user.id,
            company_id=company.id,
            action="DAILY_LOG_DELETED",
            details={"role_id": log.role_id, "log_date": str(log.log_date)},
        )
    )
    db.delete(log)
    db.commit()
    return {"message": "Daily log deleted"}


# ---------- Evaluated Candidates (Only Completed AI Interviews) ----------
@router.get("/candidates")
def list_evaluated_candidates(
    role_id: Optional[str] = Query(default=None),
    decision_status: Optional[str] = Query(default=None),
    company_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    company = _resolve_company(db, current_user, company_id)
    query = db.query(CandidateEvaluated).filter(CandidateEvaluated.company_id == company.id)
    if role_id:
        query = query.filter(CandidateEvaluated.role_id == role_id)
    if decision_status:
        query = query.filter(CandidateEvaluated.decision_status == decision_status.upper())

    candidates = query.order_by(CandidateEvaluated.completed_at.desc()).all()
    roles = {r.id: r.title for r in db.query(JobRole).filter(JobRole.company_id == company.id).all()}

    return [
        {
            "id": c.id,
            "role_id": c.role_id,
            "role_title": roles.get(c.role_id, "Unknown Role"),
            "full_name": c.full_name,
            "email": c.email,
            "phone": c.phone,
            "current_job_role": c.current_job_role,
            "current_company": c.current_company,
            "resume_url": c.resume_url,
            "ai_score": float(c.ai_score) if c.ai_score is not None else None,
            "ai_feedback": c.ai_feedback,
            "extra_fields": c.extra_fields or {},
            "decision_status": c.decision_status,
            "mail_sent_status": c.mail_sent_status,
            "completed_at": c.completed_at,
        }
        for c in candidates
    ]


# ---------- Manual Bot Outreach (Selected / Rejected, Duplicate-Safe) ----------
@router.post("/candidates/bot-outreach")
def bot_outreach_send(
    payload: BotOutreachRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    target_status = payload.target_status.strip().upper()
    if target_status not in {"SELECTED", "REJECTED"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="target_status must be SELECTED or REJECTED",
        )

    if not is_smtp_configured():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="SMTP is not configured. Check SMTP_HOST, SMTP_USER, and SMTP_PASSWORD in .env.",
        )

    company = _resolve_company(db, current_user, payload.company_id)
    role = (
        db.query(JobRole)
        .filter(JobRole.id == payload.role_id, JobRole.company_id == company.id)
        .first()
    )
    if not role:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Job role not found for the active company",
        )

    template_type = "SELECTION" if target_status == "SELECTED" else "REJECTION"
    expected_mail_status = MAIL_SENT_STATUS_BY_TYPE[template_type]
    subject_tpl, body_tpl, cc_list = _load_template(db, company.id, template_type)

    candidates = (
        db.query(CandidateEvaluated)
        .filter(
            CandidateEvaluated.company_id == company.id,
            CandidateEvaluated.role_id == role.id,
            CandidateEvaluated.decision_status == target_status,
        )
        .all()
    )

    already_sent_ids = (
        set()
        if payload.force_resend
        else _already_sent_candidate_ids(db, company.id, role.id, template_type)
    )

    eligible: list[CandidateEvaluated] = []
    skipped_already_sent = 0
    skipped_missing_email = 0

    for c in candidates:
        email = (c.email or "").strip()
        if not email:
            skipped_missing_email += 1
            continue
        mail_status = (c.mail_sent_status or "NONE").upper()
        if not payload.force_resend and (str(c.id) in already_sent_ids or mail_status == expected_mail_status):
            skipped_already_sent += 1
            continue
        eligible.append(c)

    if not eligible:
        return {
            "company_id": company.id,
            "role_id": role.id,
            "role_title": role.title,
            "target_status": target_status,
            "sender": get_sender_email(),
            "sent_count": 0,
            "failed_count": 0,
            "skipped_already_sent": skipped_already_sent,
            "skipped_missing_email": skipped_missing_email,
            "message": (
                f"{role.title}: no unsent {target_status.lower()} candidates "
                f"(skipped {skipped_already_sent} already sent)."
            ),
        }

    batch_payload: list[dict[str, Any]] = []
    candidate_by_id: dict[str, CandidateEvaluated] = {}

    for c in eligible:
        cid = str(c.id)
        candidate_by_id[cid] = c
        context = {
            "candidate_name": c.full_name or "Candidate",
            "role_title": role.title,
            "company_name": company.name,
            "ai_score": "" if c.ai_score is None else str(float(c.ai_score)),
        }
        rendered_subject = render_template_text(subject_tpl, context, escape_html=False)
        rendered_body = render_template_text(body_tpl, context, escape_html=True)

        batch_payload.append(
            {
                "id": cid,
                "to_email": c.email.strip(),
                "subject": rendered_subject,
                "body_html": rendered_body,
                "cc_emails": cc_list,
            }
        )

    results = send_email_batch(batch_payload)

    sent_count = 0
    failed_count = 0

    for res in results:
        cid = str(res.get("id", ""))
        cand = candidate_by_id.get(cid)
        recipient = res.get("to") or (cand.email if cand else "")
        if res.get("sent"):
            sent_count += 1
            if cand is not None:
                cand.mail_sent_status = expected_mail_status
            db.add(
                AuditLog(
                    actor_user_id=current_user.id,
                    company_id=company.id,
                    action="EMAIL_SENT",
                    details={
                        "candidate_id": cid,
                        "candidate_name": cand.full_name if cand else "",
                        "email": recipient,
                        "role_id": role.id,
                        "role_title": role.title,
                        "template_type": template_type,
                        "source": "mail_bot",
                    },
                )
            )
        else:
            failed_count += 1
            logger.warning("Bot outreach failed for candidate %s (%s): %s", cid, recipient, res.get("error"))
            db.add(
                AuditLog(
                    actor_user_id=current_user.id,
                    company_id=company.id,
                    action="EMAIL_SEND_FAILED",
                    details={
                        "candidate_id": cid,
                        "email": recipient,
                        "role_id": role.id,
                        "role_title": role.title,
                        "template_type": template_type,
                        "error": res.get("error"),
                        "source": "mail_bot",
                    },
                )
            )

    db.commit()

    return {
        "company_id": company.id,
        "role_id": role.id,
        "role_title": role.title,
        "target_status": target_status,
        "sender": get_sender_email(),
        "sent_count": sent_count,
        "failed_count": failed_count,
        "skipped_already_sent": skipped_already_sent,
        "skipped_missing_email": skipped_missing_email,
        "message": (
            f"{role.title}: sent {sent_count}, skipped {skipped_already_sent} already sent, "
            f"failed {failed_count}."
        ),
    }


# ---------- 48h Staging Gate Summary (Counts Only) ----------
@router.get("/staging-summary")
def get_staging_summary(
    company_id: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    company = _resolve_company(db, current_user, company_id)
    rows = (
        db.query(JobRole.id, JobRole.title, CandidateStaging.status, func.count(CandidateStaging.id))
        .join(CandidateStaging, CandidateStaging.role_id == JobRole.id)
        .filter(JobRole.company_id == company.id)
        .group_by(JobRole.id, JobRole.title, CandidateStaging.status)
        .all()
    )

    summary: dict[str, dict[str, Any]] = {}
    for role_id, title, st, cnt in rows:
        entry = summary.setdefault(
            role_id,
            {
                "role_id": role_id,
                "role_title": title,
                "INVITED": 0,
                "REMINDED": 0,
                "COMPLETED": 0,
                "EXPIRED": 0,
                "RESCHEDULE_REQUESTED": 0,
                "total": 0,
            },
        )
        entry[st] = int(cnt)
        entry["total"] += int(cnt)

    return list(summary.values())