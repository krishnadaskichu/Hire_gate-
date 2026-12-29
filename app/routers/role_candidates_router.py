import csv
import io
import mimetypes
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import case, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.database import get_db
from app.models import AuditLog, CandidateEvaluated, CandidateStaging, JobRole, User
from app.routers.recruiter_router import _resolve_company

router = APIRouter(prefix="/api/pipeline", tags=["Role Candidates Pipeline"])

BASE_DIR = Path(__file__).resolve().parent.parent.parent
UPLOADS_ROOT = (BASE_DIR / "uploads").resolve()
IST = timezone(timedelta(hours=5, minutes=30))

MIME_FALLBACKS = {
    ".pdf": "application/pdf",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/plain; charset=utf-8",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
}


class PipelineDecisionRequest(BaseModel):
    decision_status: Literal["PENDING", "SHORTLISTED", "SELECTED", "REJECTED"]


def _format_ist(dt_utc_naive: Optional[datetime]) -> str:
    if not dt_utc_naive:
        return "—"
    return (
        dt_utc_naive.replace(tzinfo=timezone.utc)
        .astimezone(IST)
        .strftime("%d %b %Y, %I:%M %p IST")
    )


def _resolve_resume_path(relative_path: Optional[str]) -> Optional[Path]:
    if not relative_path:
        return None
    cleaned = str(relative_path).strip().lstrip("/\\")
    if not cleaned:
        return None
    candidate_path = (BASE_DIR / cleaned).resolve()
    if not candidate_path.is_relative_to(UPLOADS_ROOT) or not candidate_path.is_file():
        return None
    return candidate_path


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    return cleaned or "resume.pdf"


def _extract_feedback_text(cand: CandidateEvaluated) -> str:
    eval_obj = (cand.answers_json or {}).get("evaluation") or {}
    bullets = eval_obj.get("feedback_bullets")
    if isinstance(bullets, list) and bullets:
        cleaned = [str(b).strip().lstrip("•-* ").strip() for b in bullets if str(b).strip()][:4]
        return "\n".join(f"• {b}" for b in cleaned)
    return (eval_obj.get("summary") or cand.ai_feedback or "").strip()


def _extract_custom_answers_map(cand: CandidateEvaluated) -> dict[str, str]:
    eval_obj = (cand.answers_json or {}).get("evaluation") or {}
    items = eval_obj.get("extracted_custom_answers")
    result: dict[str, str] = {}
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                q = str(item.get("question") or "").strip()
                v = str(item.get("short_value") or "").strip()
                if q:
                    result[q] = v
    return result


def _candidate_dict(
    cand: CandidateEvaluated,
    role_title: str,
    include_full: bool = False,
) -> dict[str, Any]:
    resolved = _resolve_resume_path(cand.resume_url)
    has_resume = resolved is not None
    data: dict[str, Any] = {
        "id": cand.id,
        "role_id": cand.role_id,
        "role_title": role_title,
        "full_name": cand.full_name,
        "email": cand.email,
        "phone": cand.phone,
        "ai_score": float(cand.ai_score) if cand.ai_score is not None else None,
        "decision_status": cand.decision_status,
        "mail_sent_status": cand.mail_sent_status,
        "has_resume": has_resume,
        "resume_name": resolved.name if resolved else None,
        "resume_view_url": f"/api/pipeline/candidates/{cand.id}/resume?mode=view" if has_resume else None,
        "resume_download_url": f"/api/pipeline/candidates/{cand.id}/resume?mode=download" if has_resume else None,
        "completed_at": cand.completed_at,
        "completed_at_ist": _format_ist(cand.completed_at),
    }
    if include_full:
        data["answers_json"] = cand.answers_json or {}
        data["ai_feedback"] = cand.ai_feedback or ""
        data["current_job_role"] = cand.current_job_role
        data["current_company"] = cand.current_company
    return data


@router.get("/roles")
def list_company_roles_with_counts(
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

    counts_rows = (
        db.query(
            CandidateEvaluated.role_id,
            func.count(CandidateEvaluated.id).label("total"),
            func.sum(case((CandidateEvaluated.decision_status == "SELECTED", 1), else_=0)).label("selected"),
            func.sum(case((CandidateEvaluated.decision_status == "REJECTED", 1), else_=0)).label("rejected"),
            func.sum(case((CandidateEvaluated.decision_status == "SHORTLISTED", 1), else_=0)).label("shortlisted"),
            func.sum(case((CandidateEvaluated.decision_status == "PENDING", 1), else_=0)).label("pending"),
        )
        .filter(CandidateEvaluated.company_id == company.id)
        .group_by(CandidateEvaluated.role_id)
        .all()
    )
    count_map = {
        row.role_id: {
            "total": int(row.total or 0),
            "selected": int(row.selected or 0),
            "rejected": int(row.rejected or 0),
            "shortlisted": int(row.shortlisted or 0),
            "pending": int(row.pending or 0),
        }
        for row in counts_rows
    }

    return {
        "company_id": company.id,
        "company_name": company.name,
        "roles": [
            {
                "id": r.id,
                "title": r.title,
                "slug": r.slug,
                "is_open": bool(r.is_open),
                "created_at": r.created_at,
                "counts": count_map.get(
                    r.id,
                    {"total": 0, "selected": 0, "rejected": 0, "shortlisted": 0, "pending": 0},
                ),
            }
            for r in roles
        ],
    }


@router.get("/roles/{role_id}/candidates")
def list_role_candidates(
    role_id: str,
    decision_status: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    role = db.query(JobRole).filter(JobRole.id == role_id).first()
    if not role:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job role not found")

    company = _resolve_company(db, current_user, role.company_id)

    all_rows = (
        db.query(CandidateEvaluated)
        .filter(
            CandidateEvaluated.role_id == role.id,
            CandidateEvaluated.company_id == company.id,
        )
        .all()
    )

    counts = {"total": len(all_rows), "selected": 0, "rejected": 0, "shortlisted": 0, "pending": 0}
    for row in all_rows:
        st = (row.decision_status or "PENDING").upper()
        if st == "SELECTED":
            counts["selected"] += 1
        elif st == "REJECTED":
            counts["rejected"] += 1
        elif st == "SHORTLISTED":
            counts["shortlisted"] += 1
        else:
            counts["pending"] += 1

    filtered = all_rows
    if decision_status and decision_status.strip():
        target = decision_status.strip().upper()
        filtered = [c for c in all_rows if (c.decision_status or "").upper() == target]

    filtered.sort(
        key=lambda c: (
            c.ai_score is not None,
            float(c.ai_score) if c.ai_score is not None else -1.0,
            c.completed_at or datetime.min,
        ),
        reverse=True,
    )

    return {
        "company_id": company.id,
        "company_name": company.name,
        "role": {
            "id": role.id,
            "title": role.title,
            "slug": role.slug,
            "is_open": bool(role.is_open),
        },
        "counts": counts,
        "candidates": [_candidate_dict(c, role.title, include_full=False) for c in filtered],
    }


@router.get("/roles/{role_id}/export")
def export_role_candidates(
    role_id: str,
    fmt: Literal["xlsx", "csv"] = Query(default="xlsx"),
    decision_status: Optional[str] = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    role = db.query(JobRole).filter(JobRole.id == role_id).first()
    if not role:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job role not found")

    company = _resolve_company(db, current_user, role.company_id)
    query = db.query(CandidateEvaluated).filter(
        CandidateEvaluated.role_id == role.id,
        CandidateEvaluated.company_id == company.id,
    )
    if decision_status and decision_status.strip():
        query = query.filter(CandidateEvaluated.decision_status == decision_status.strip().upper())

    candidates = query.all()
    candidates.sort(
        key=lambda c: (
            c.ai_score is not None,
            float(c.ai_score) if c.ai_score is not None else -1.0,
            c.completed_at or datetime.min,
        ),
        reverse=True,
    )

    # Collect unique custom question headers in order of appearance
    custom_headers: list[str] = []
    custom_maps: list[dict[str, str]] = []
    for cand in candidates:
        cmap = _extract_custom_answers_map(cand)
        custom_maps.append(cmap)
        for q in cmap:
            if q not in custom_headers:
                custom_headers.append(q)

    base_headers = [
        "Name",
        "Phone",
        "Email",
        "AI Score",
        "Recommendation",
        "Status",
        "Mail Status",
        "Current Role",
        "Current Company",
        "Completed (IST)",
    ]
    headers = base_headers + custom_headers + ["Feedback (4 Key Points)"]

    rows: list[list[Any]] = []
    for cand, cmap in zip(candidates, custom_maps):
        eval_obj = (cand.answers_json or {}).get("evaluation") or {}
        rec = str(eval_obj.get("recommendation") or "").replace("_", " ").strip()
        row = [
            cand.full_name,
            cand.phone or "",
            cand.email or "",
            round(float(cand.ai_score), 1) if cand.ai_score is not None else "",
            rec,
            cand.decision_status or "PENDING",
            cand.mail_sent_status or "NONE",
            cand.current_job_role or "",
            cand.current_company or "",
            _format_ist(cand.completed_at),
        ]
        row.extend(cmap.get(q, "") for q in custom_headers)
        row.append(_extract_feedback_text(cand))
        rows.append(row)

    stamp = datetime.now(IST).strftime("%Y%m%d")
    slug_part = _safe_filename(f"{role.title}_{stamp}")

    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(headers)
        writer.writerows(rows)
        csv_bytes = buf.getvalue().encode("utf-8-sig")
        return StreamingResponse(
            io.BytesIO(csv_bytes),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{slug_part}.csv"'},
        )

    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="openpyxl is not installed. Run: pip install openpyxl",
        ) from exc

    wb = Workbook()
    ws = wb.active
    ws.title = "Candidates"
    ws.append(headers)

    header_fill = PatternFill(start_color="2F7D8D", end_color="2F7D8D", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(vertical="center", wrap_text=True)

    for row in rows:
        ws.append(row)

    wrap_top = Alignment(vertical="top", wrap_text=True)
    for r_idx in range(2, len(rows) + 2):
        for c_idx in range(1, len(headers) + 1):
            ws.cell(row=r_idx, column=c_idx).alignment = wrap_top

    for col_idx, header in enumerate(headers, start=1):
        letter = get_column_letter(col_idx)
        if header == "Feedback (4 Key Points)":
            ws.column_dimensions[letter].width = 48
        elif header in {"Email", "Name", "Completed (IST)"}:
            ws.column_dimensions[letter].width = 24
        elif header in custom_headers:
            ws.column_dimensions[letter].width = 22
        else:
            ws.column_dimensions[letter].width = 16

    ws.freeze_panes = "A2"
    out = io.BytesIO()
    wb.save(out)
    out.seek(0)

    return StreamingResponse(
        out,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{slug_part}.xlsx"'},
    )


@router.get("/candidates/{candidate_id}")
def get_pipeline_candidate_detail(
    candidate_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    cand = db.query(CandidateEvaluated).filter(CandidateEvaluated.id == candidate_id).first()
    if not cand:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Candidate not found")

    _resolve_company(db, current_user, cand.company_id)
    role = db.query(JobRole).filter(JobRole.id == cand.role_id).first()
    return _candidate_dict(cand, role.title if role else "Unknown Role", include_full=True)


@router.get("/candidates/{candidate_id}/resume")
def serve_pipeline_resume(
    candidate_id: str,
    mode: Literal["view", "download"] = Query(default="view"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    cand = db.query(CandidateEvaluated).filter(CandidateEvaluated.id == candidate_id).first()
    if not cand:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Candidate not found")

    _resolve_company(db, current_user, cand.company_id)
    file_path = _resolve_resume_path(cand.resume_url)
    if not file_path:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resume file not found")

    ext = file_path.suffix.lower()
    guessed, _ = mimetypes.guess_type(file_path.name)
    media_type = MIME_FALLBACKS.get(ext) or guessed or "application/octet-stream"
    safe_name = _safe_filename(file_path.name)
    disposition = "inline" if mode == "view" else "attachment"

    return FileResponse(
        path=str(file_path),
        media_type=media_type,
        headers={"Content-Disposition": f'{disposition}; filename="{safe_name}"'},
    )


@router.patch("/candidates/{candidate_id}/decision")
def update_pipeline_decision(
    candidate_id: str,
    payload: PipelineDecisionRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    cand = db.query(CandidateEvaluated).filter(CandidateEvaluated.id == candidate_id).first()
    if not cand:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Candidate not found")

    company = _resolve_company(db, current_user, cand.company_id)
    old_status = cand.decision_status
    cand.decision_status = payload.decision_status

    db.add(
        AuditLog(
            actor_user_id=current_user.id,
            company_id=company.id,
            action="CANDIDATE_DECISION_UPDATED",
            details={
                "candidate_id": cand.id,
                "email": cand.email,
                "role_id": cand.role_id,
                "from_status": old_status,
                "to_status": payload.decision_status,
            },
        )
    )
    db.commit()
    db.refresh(cand)

    return {
        "id": cand.id,
        "role_id": cand.role_id,
        "decision_status": cand.decision_status,
        "mail_sent_status": cand.mail_sent_status,
    }


@router.delete("/candidates/{candidate_id}")
def delete_pipeline_candidate(
    candidate_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    cand = db.query(CandidateEvaluated).filter(CandidateEvaluated.id == candidate_id).first()
    if not cand:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Candidate not found")

    company = _resolve_company(db, current_user, cand.company_id)
    resume_path = _resolve_resume_path(cand.resume_url)
    snap = {"candidate_id": cand.id, "full_name": cand.full_name, "email": cand.email, "role_id": cand.role_id}

    db.delete(cand)
    db.add(
        AuditLog(
            actor_user_id=current_user.id,
            company_id=company.id,
            action="CANDIDATE_DELETED",
            details=snap,
        )
    )
    db.commit()

    if resume_path:
        try:
            resume_path.unlink(missing_ok=True)
        except OSError:
            pass

    return {"deleted": True, **snap}


@router.delete("/roles/{role_id}")
def delete_pipeline_role(
    role_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    role = db.query(JobRole).filter(JobRole.id == role_id).first()
    if not role:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job role not found")

    company = _resolve_company(db, current_user, role.company_id)
    eval_cands = (
        db.query(CandidateEvaluated)
        .filter(CandidateEvaluated.role_id == role.id, CandidateEvaluated.company_id == company.id)
        .all()
    )
    staging_cands = db.query(CandidateStaging).filter(CandidateStaging.role_id == role.id).all()
    resume_paths = [
        p
        for p in (
            [_resolve_resume_path(c.resume_url) for c in eval_cands]
            + [_resolve_resume_path(s.resume_url) for s in staging_cands]
        )
        if p is not None
    ]

    snap = {
        "role_id": role.id,
        "title": role.title,
        "deleted_evaluated": len(eval_cands),
        "deleted_staging": len(staging_cands),
    }

    try:
        for c in eval_cands:
            db.delete(c)
        for s in staging_cands:
            db.delete(s)
        db.delete(role)
        db.add(
            AuditLog(
                actor_user_id=current_user.id,
                company_id=company.id,
                action="JOB_ROLE_DELETED",
                details=snap,
            )
        )
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot delete this role because it still has linked daily KPI logs. Delete its KPI logs first.",
        ) from exc

    for p in resume_paths:
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass

    return {"deleted": True, **snap}