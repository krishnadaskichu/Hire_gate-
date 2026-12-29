import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, Optional
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.auth import get_current_user
from app.database import get_db
from app.models import (
    AuditLog,
    CandidateEvaluated,
    CandidateStaging,
    Company,
    JobRole,
    User,
)
from app.routers.recruiter_router import _resolve_company
from app.services.gemini_service import (
    analyze_answer_media,
    evaluate_screening_answers,
    extract_document_text,
    format_feedback_summary,
    generate_screening_questions,
)

interview_router = APIRouter(prefix="/api/interview", tags=["AI Screening Interview"])
candidate_router = APIRouter(prefix="/api/recruiter/candidates", tags=["Candidate Evaluations"])

BASE_DIR = Path(__file__).resolve().parent.parent.parent
RESUME_UPLOAD_DIR = BASE_DIR / "uploads" / "resumes"
IST = timezone(timedelta(hours=5, minutes=30))


class SubmittedAnswerItem(BaseModel):
    question: str = Field(..., min_length=3, max_length=1000)
    answer: str = Field(default="", max_length=3000)
    source: Literal["core", "custom"] = "core"
    audio_base64: Optional[str] = None
    audio_mime_type: Optional[str] = None
    snapshots: Optional[list[str]] = None


class StepAnswerRequest(BaseModel):
    index: int = Field(..., ge=1)
    question: str = Field(..., min_length=3, max_length=1000)
    source: Literal["core", "custom"] = "core"
    answer: str = Field(default="", max_length=3000)
    audio_base64: Optional[str] = None
    audio_mime_type: Optional[str] = None
    snapshots: Optional[list[str]] = None


class FinalizeInterviewRequest(BaseModel):
    answers: list[SubmittedAnswerItem] = Field(default_factory=list, max_length=30)


class SubmitInterviewRequest(BaseModel):
    answers: list[SubmittedAnswerItem] = Field(..., min_length=1, max_length=30)


class CandidateDecisionRequest(BaseModel):
    decision_status: Optional[Literal["PENDING", "SHORTLISTED", "SELECTED", "REJECTED"]] = None
    extra_fields: Optional[dict[str, Any]] = None


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _format_ist(dt_utc_naive: Optional[datetime]) -> Optional[str]:
    if not dt_utc_naive:
        return None
    return dt_utc_naive.replace(tzinfo=timezone.utc).astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def _validate_active_staging(
    db: Session,
    token: str,
) -> tuple[CandidateStaging, JobRole, Company]:
    staging = (
        db.query(CandidateStaging)
        .filter(CandidateStaging.invite_token == token.strip())
        .first()
    )
    if not staging:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invalid interview link")

    role = db.query(JobRole).filter(JobRole.id == staging.role_id).first()
    company = db.query(Company).filter(Company.id == role.company_id).first() if role else None
    if not role or not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Associated role not found")
    if not company.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This company workspace is currently paused",
        )

    now_utc = _utc_now_naive()
    if staging.status in ("INVITED", "REMINDED") and now_utc > staging.expires_at:
        staging.status = "EXPIRED"
        db.add(
            AuditLog(
                actor_user_id=None,
                company_id=company.id,
                action="INVITE_EXPIRED",
                details={"staging_id": staging.id, "email": staging.email},
            )
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your 48-hour screening window has expired. Please request a reschedule from your gate link.",
        )

    if staging.status == "COMPLETED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="You have already completed this screening interview.",
        )
    if staging.status == "EXPIRED":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your 48-hour screening window has expired. Please request a reschedule.",
        )
    if staging.status == "RESCHEDULE_REQUESTED":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your reschedule request is pending recruiter review.",
        )

    return staging, role, company


def _load_staged_step_notes(db: Session, company_id: str, staging_id: str) -> dict[int, dict[str, Any]]:
    logs = (
        db.query(AuditLog)
        .filter(
            AuditLog.company_id == company_id,
            AuditLog.action == "INTERVIEW_STEP_ANALYZED",
        )
        .order_by(AuditLog.created_at.desc())
        .all()
    )
    by_idx: dict[int, dict[str, Any]] = {}
    for row in logs:
        d = row.details or {}
        if d.get("staging_id") != staging_id:
            continue
        idx = int(d.get("index") or 0)
        if idx > 0 and idx not in by_idx:
            by_idx[idx] = d
    return by_idx


# ---------- Public Candidate Screening Endpoints ----------
@interview_router.get("/{token}/questions")
def get_interview_questions(token: str, db: Session = Depends(get_db)):
    staging, role, company = _validate_active_staging(db, token)

    jd_text = (role.jd_text or "").strip() or extract_document_text(role.jd_file_url)
    resume_text = extract_document_text(staging.resume_url)

    core_questions, gen_source = generate_screening_questions(
        role_title=role.title,
        jd_text=jd_text,
        resume_text=resume_text,
        candidate_role=staging.current_job_role,
        candidate_company=staging.current_company,
    )

    custom_questions = [
        str(q).strip() for q in (role.custom_questions or []) if str(q).strip()
    ]

    combined = [
        {"index": idx + 1, "question": q, "source": "core"}
        for idx, q in enumerate(core_questions)
    ] + [
        {"index": len(core_questions) + idx + 1, "question": q, "source": "custom"}
        for idx, q in enumerate(custom_questions)
    ]

    rem_seconds = max(0, int((staging.expires_at - _utc_now_naive()).total_seconds()))
    return {
        "staging_id": staging.id,
        "full_name": staging.full_name,
        "company_name": company.name,
        "role_title": role.title,
        "question_source": gen_source,
        "expires_at_ist": _format_ist(staging.expires_at),
        "remaining_seconds": rem_seconds,
        "questions": combined,
    }


@interview_router.post("/{token}/answer")
def analyze_single_interview_answer(
    token: str,
    payload: StepAnswerRequest,
    db: Session = Depends(get_db),
):
    staging, role, company = _validate_active_staging(db, token)
    jd_text = (role.jd_text or "").strip() or extract_document_text(role.jd_file_url)

    has_audio = bool((payload.audio_base64 or "").strip())
    has_text = bool((payload.answer or "").strip())
    if not has_audio and not has_text:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide an audio recording or text answer.",
        )

    analysis = analyze_answer_media(
        question=payload.question.strip(),
        source=payload.source,
        jd_text=jd_text,
        audio_base64=payload.audio_base64,
        audio_mime_type=payload.audio_mime_type,
        snapshots=payload.snapshots,
        fallback_text=payload.answer.strip(),
    )

    snaps = [s for s in (payload.snapshots or []) if (s or "").strip()][:2]
    db.add(
        AuditLog(
            actor_user_id=None,
            company_id=company.id,
            action="INTERVIEW_STEP_ANALYZED",
            details={
                "staging_id": staging.id,
                "index": payload.index,
                "question": payload.question.strip(),
                "source": payload.source,
                "answer_text": payload.answer.strip() or analysis.get("note") or analysis.get("short_value") or "Audio recorded",
                "note": analysis.get("note") or "",
                "short_value": analysis.get("short_value") or "",
                "has_audio": has_audio,
                "snapshot_count": len(snaps),
            },
        )
    )
    db.commit()

    return {
        "index": payload.index,
        "source": payload.source,
        "short_value": analysis.get("short_value") or "",
        "camera_available": bool(analysis.get("camera_available")),
        "status": "saved",
    }


def _create_evaluated_record(
    db: Session,
    staging: CandidateStaging,
    role: JobRole,
    company: Company,
    cleaned_qa: list[dict[str, Any]],
) -> dict[str, Any]:
    existing_eval = (
        db.query(CandidateEvaluated)
        .filter(CandidateEvaluated.staging_id == staging.id)
        .first()
    )
    if existing_eval:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Evaluation already recorded for this interview.",
        )

    jd_text = (role.jd_text or "").strip() or extract_document_text(role.jd_file_url)
    resume_text = extract_document_text(staging.resume_url)

    try:
        evaluation = evaluate_screening_answers(
            role_title=role.title,
            jd_text=jd_text,
            resume_text=resume_text,
            candidate_name=staging.full_name,
            qa_pairs=cleaned_qa,
        )
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"AI evaluation failed: {exc}",
        ) from exc

    now_utc = _utc_now_naive()
    feedback_text = format_feedback_summary(evaluation)
    serialized_qa = [
        {
            "question": item["question"],
            "answer": item.get("answer") or item.get("note") or "",
            "source": item.get("source", "core"),
            "snapshot_count": len(item.get("snapshots") or []),
        }
        for item in cleaned_qa
    ]
    answers_payload = {
        "responses": serialized_qa,
        "evaluation": evaluation.model_dump(),
    }

    evaluated = CandidateEvaluated(
        staging_id=staging.id,
        role_id=role.id,
        company_id=company.id,
        full_name=staging.full_name,
        email=staging.email,
        phone=staging.phone,
        current_job_role=staging.current_job_role,
        current_company=staging.current_company,
        resume_url=staging.resume_url,
        answers_json=answers_payload,
        ai_score=evaluation.ai_score,
        ai_feedback=feedback_text,
        extra_fields={},
        decision_status="PENDING",
        mail_sent_status="NONE",
        completed_at=now_utc,
    )

    staging.status = "COMPLETED"

    try:
        db.add(evaluated)
        db.flush()
        db.add(
            AuditLog(
                actor_user_id=None,
                company_id=company.id,
                action="INTERVIEW_COMPLETED",
                details={
                    "evaluated_id": evaluated.id,
                    "role_title": role.title,
                    "email": staging.email,
                    "ai_score": float(evaluation.ai_score),
                    "recommendation": evaluation.recommendation,
                },
            )
        )
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Evaluation already submitted for this candidate.",
        ) from exc

    return {
        "status": "COMPLETED",
        "full_name": staging.full_name,
        "role_title": role.title,
        "company_name": company.name,
        "questions_answered": len(serialized_qa),
        "completed_at_ist": _format_ist(now_utc),
        "message": "Thank you! Your AI screening has been submitted and forwarded to the recruiting team.",
    }


@interview_router.post("/{token}/finalize", status_code=status.HTTP_201_CREATED)
def finalize_interview(
    token: str,
    payload: FinalizeInterviewRequest,
    db: Session = Depends(get_db),
):
    staging, role, company = _validate_active_staging(db, token)
    step_notes = _load_staged_step_notes(db, company.id, staging.id)

    cleaned_qa: list[dict[str, Any]] = []
    if payload.answers:
        for idx, item in enumerate(payload.answers, start=1):
            step = step_notes.get(idx, {})
            q_text = item.question.strip()
            a_text = item.answer.strip() or step.get("answer_text") or step.get("note") or step.get("short_value") or ""
            if not q_text or not a_text:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Question {idx} requires an answer or recording.",
                )
            snaps = [s for s in (item.snapshots or []) if (s or "").strip()][:2]
            cleaned_qa.append(
                {
                    "question": q_text,
                    "answer": a_text,
                    "note": step.get("note") or a_text,
                    "short_value": step.get("short_value") or "",
                    "source": item.source,
                    "snapshots": snaps if snaps else ([True] * int(step.get("snapshot_count") or 0)),
                }
            )
    else:
        for idx in sorted(step_notes.keys()):
            step = step_notes[idx]
            cleaned_qa.append(
                {
                    "question": step.get("question") or f"Question {idx}",
                    "answer": step.get("answer_text") or step.get("note") or step.get("short_value") or "Audio recorded",
                    "note": step.get("note") or "",
                    "short_value": step.get("short_value") or "",
                    "source": step.get("source") or "core",
                    "snapshots": [True] * int(step.get("snapshot_count") or 0),
                }
            )

    if not cleaned_qa:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No recorded answers found to finalize.",
        )

    return _create_evaluated_record(db, staging, role, company, cleaned_qa)


@interview_router.post("/{token}/submit", status_code=status.HTTP_201_CREATED)
def submit_interview_answers(
    token: str,
    payload: SubmitInterviewRequest,
    db: Session = Depends(get_db),
):
    staging, role, company = _validate_active_staging(db, token)

    cleaned_qa = []
    for item in payload.answers:
        q_text = item.question.strip()
        a_text = item.answer.strip()
        has_audio = bool((item.audio_base64 or "").strip())
        if not q_text or (not a_text and not has_audio):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="All questions require a non-empty answer or recording.",
            )
        snaps = [s for s in (item.snapshots or []) if (s or "").strip()][:2]
        cleaned_qa.append(
            {
                "question": q_text,
                "answer": a_text or "Audio recorded",
                "source": item.source,
                "snapshots": snaps,
            }
        )

    return _create_evaluated_record(db, staging, role, company, cleaned_qa)


# ---------- Protected Recruiter / Admin Candidate Detail & Decision Endpoints ----------
@candidate_router.get("/{candidate_id}")
def get_evaluated_candidate_detail(
    candidate_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    candidate = db.query(CandidateEvaluated).filter(CandidateEvaluated.id == candidate_id).first()
    if not candidate:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Evaluated candidate not found")

    _resolve_company(db, current_user, candidate.company_id)
    role = db.query(JobRole).filter(JobRole.id == candidate.role_id).first()

    return {
        "id": candidate.id,
        "staging_id": candidate.staging_id,
        "role_id": candidate.role_id,
        "role_title": role.title if role else "Unknown Role",
        "company_id": candidate.company_id,
        "full_name": candidate.full_name,
        "email": candidate.email,
        "phone": candidate.phone,
        "current_job_role": candidate.current_job_role,
        "current_company": candidate.current_company,
        "has_resume": bool(candidate.resume_url),
        "resume_download_url": f"/api/recruiter/candidates/{candidate.id}/resume" if candidate.resume_url else None,
        "ai_score": float(candidate.ai_score) if candidate.ai_score is not None else None,
        "ai_feedback": candidate.ai_feedback,
        "answers_json": candidate.answers_json or {},
        "extra_fields": candidate.extra_fields or {},
        "decision_status": candidate.decision_status,
        "mail_sent_status": candidate.mail_sent_status,
        "completed_at": candidate.completed_at,
        "completed_at_ist": _format_ist(candidate.completed_at),
    }


@candidate_router.patch("/{candidate_id}/decision")
def update_candidate_decision(
    candidate_id: str,
    payload: CandidateDecisionRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    candidate = db.query(CandidateEvaluated).filter(CandidateEvaluated.id == candidate_id).first()
    if not candidate:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Evaluated candidate not found")

    company = _resolve_company(db, current_user, candidate.company_id)

    changes: dict[str, Any] = {}
    if payload.decision_status is not None:
        changes["from_status"] = candidate.decision_status
        candidate.decision_status = payload.decision_status
        changes["to_status"] = payload.decision_status
    if payload.extra_fields is not None:
        merged = dict(candidate.extra_fields or {})
        merged.update(payload.extra_fields)
        candidate.extra_fields = merged
        changes["extra_fields_updated"] = list(payload.extra_fields.keys())

    if not changes:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No updates provided")

    db.add(
        AuditLog(
            actor_user_id=current_user.id,
            company_id=company.id,
            action="CANDIDATE_DECISION_UPDATED",
            details={
                "candidate_id": candidate.id,
                "email": candidate.email,
                **changes,
            },
        )
    )
    db.commit()
    db.refresh(candidate)

    return {
        "id": candidate.id,
        "decision_status": candidate.decision_status,
        "extra_fields": candidate.extra_fields or {},
        "mail_sent_status": candidate.mail_sent_status,
    }


@candidate_router.get("/{candidate_id}/resume")
def download_evaluated_resume(
    candidate_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    candidate = db.query(CandidateEvaluated).filter(CandidateEvaluated.id == candidate_id).first()
    if not candidate:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Evaluated candidate not found")

    _resolve_company(db, current_user, candidate.company_id)
    if not candidate.resume_url:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No resume file found")

    file_path = (BASE_DIR / candidate.resume_url).resolve()
    if not file_path.is_relative_to(RESUME_UPLOAD_DIR.resolve()) or not file_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resume file missing on server")

    safe_name = f"{_slugify(candidate.full_name) or 'resume'}{file_path.suffix}"
    return FileResponse(path=str(file_path), filename=safe_name, content_disposition_type="attachment")