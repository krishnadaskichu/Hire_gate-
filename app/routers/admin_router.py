import re
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from app.auth import hash_password, require_admin
from app.database import get_db
from app.models import (
    AuditLog,
    CandidateEvaluated,
    CandidateStaging,
    Company,
    CustomFieldDefinition,
    JobRole,
    User,
)
from app.schemas import (
    CompanyCreate,
    CompanyResponse,
    CustomFieldCreate,
    CustomFieldResponse,
    UserCreate,
    UserResponse,
)

router = APIRouter(prefix="/api/admin", tags=["Admin Portal"])


class ResetPasswordRequest(BaseModel):
    new_password: str = Field(..., min_length=6, max_length=72)


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def _to_field_key(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")


# ---------- Overview Stats ----------
@router.get("/stats")
def get_admin_stats(
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    return {
        "total_companies": db.query(Company).count(),
        "active_companies": db.query(Company).filter(Company.is_active == True).count(),
        "total_admins": db.query(User).filter(User.role == "ADMIN").count(),
        "total_recruiters": db.query(User).filter(User.role == "RECRUITER").count(),
        "total_roles": db.query(JobRole).count(),
        "open_roles": db.query(JobRole).filter(JobRole.is_open == True).count(),
        "staging_candidates": db.query(CandidateStaging).count(),
        "evaluated_candidates": db.query(CandidateEvaluated).count(),
        "custom_fields_count": db.query(CustomFieldDefinition).count(),
    }


# ---------- Companies ----------
@router.get("/companies", response_model=list[CompanyResponse])
def list_companies(
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    return db.query(Company).order_by(Company.created_at.desc()).all()


@router.post("/companies", response_model=CompanyResponse, status_code=status.HTTP_201_CREATED)
def create_company(
    payload: CompanyCreate,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    perms = current_user.permissions or {}
    if not perms.get("manage_companies", True):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: manage_companies required",
        )

    slug = _slugify(payload.slug or payload.name)
    if not slug:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Company name or slug must contain alphanumeric characters",
        )

    if db.query(Company).filter(Company.slug == slug).first():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Company with slug '{slug}' already exists",
        )

    company = Company(
        name=payload.name.strip(),
        slug=slug,
        logo_url=payload.logo_url.strip() if payload.logo_url else None,
        is_active=True,
    )
    db.add(company)
    db.flush()

    db.add(
        AuditLog(
            actor_user_id=current_user.id,
            company_id=company.id,
            action="COMPANY_CREATED",
            details={"name": company.name, "slug": company.slug},
        )
    )
    db.commit()
    db.refresh(company)
    return company


@router.patch("/companies/{company_id}/toggle", response_model=CompanyResponse)
def toggle_company_status(
    company_id: str,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    perms = current_user.permissions or {}
    if not perms.get("manage_companies", True):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: manage_companies required",
        )

    company = db.query(Company).filter(Company.id == company_id).first()
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")

    company.is_active = not company.is_active

    db.add(
        AuditLog(
            actor_user_id=current_user.id,
            company_id=company.id,
            action="COMPANY_STATUS_CHANGED",
            details={"name": company.name, "is_active": company.is_active},
        )
    )
    db.commit()
    db.refresh(company)
    return company


# ---------- Users (Admins & Recruiters) ----------
@router.get("/users")
def list_users(
    role: Optional[str] = Query(default=None),
    company_id: Optional[str] = Query(default=None),
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    query = db.query(User)
    if role:
        query = query.filter(User.role == role.upper())
    if company_id:
        query = query.filter(User.company_id == company_id)

    users = query.order_by(User.created_at.desc()).all()
    companies = {c.id: c.name for c in db.query(Company).all()}

    results = []
    for u in users:
        data = UserResponse.model_validate(u).model_dump()
        data["company_name"] = companies.get(u.company_id) if u.company_id else None
        results.append(data)
    return results


@router.post("/users", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
def create_user(
    payload: UserCreate,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    clean_user_id = payload.user_id.strip()
    if db.query(User).filter(User.user_id == clean_user_id).first():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"User ID '{clean_user_id}' already exists",
        )

    perms = current_user.permissions or {}
    if payload.role == "ADMIN":
        if not perms.get("manage_admins", False):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Permission denied: manage_admins required to create admin accounts",
            )
        assigned_company_id = None
        user_perms = payload.permissions or {
            "manage_admins": False,
            "manage_companies": True,
        }
    else:
        if not payload.company_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="company_id is required for RECRUITER accounts",
            )
        company = db.query(Company).filter(Company.id == payload.company_id).first()
        if not company:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Assigned company not found",
            )
        assigned_company_id = company.id
        user_perms = {}

    new_user = User(
        company_id=assigned_company_id,
        user_id=clean_user_id,
        password_hash=hash_password(payload.password),
        role=payload.role,
        permissions=user_perms,
        must_change_password=payload.must_change_password,
    )
    db.add(new_user)
    db.flush()

    db.add(
        AuditLog(
            actor_user_id=current_user.id,
            company_id=assigned_company_id,
            action="USER_CREATED",
            details={"created_user_id": new_user.user_id, "role": new_user.role},
        )
    )
    db.commit()
    db.refresh(new_user)
    return new_user


@router.post("/users/{user_pk}/reset-password")
def reset_user_password(
    user_pk: str,
    payload: ResetPasswordRequest,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    target = db.query(User).filter(User.id == user_pk).first()
    if not target:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    if target.role == "ADMIN" and target.id != current_user.id:
        perms = current_user.permissions or {}
        if not perms.get("manage_admins", False):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Permission denied: manage_admins required to reset another admin's password",
            )

    target.password_hash = hash_password(payload.new_password)
    target.must_change_password = True

    db.add(
        AuditLog(
            actor_user_id=current_user.id,
            company_id=target.company_id,
            action="PASSWORD_RESET_BY_ADMIN",
            details={"target_user_id": target.user_id, "role": target.role},
        )
    )
    db.commit()
    return {"message": f"Password reset for '{target.user_id}'. User must change it on next login."}


# ---------- No-Code Custom Fields ----------
@router.get("/custom-fields", response_model=list[CustomFieldResponse])
def list_custom_fields(
    company_id: Optional[str] = Query(default=None),
    scope: Optional[str] = Query(default=None),
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    query = db.query(CustomFieldDefinition)
    if company_id:
        query = query.filter(CustomFieldDefinition.company_id == company_id)
    if scope:
        query = query.filter(CustomFieldDefinition.scope == scope.upper())
    return query.order_by(CustomFieldDefinition.created_at.desc()).all()


@router.post("/custom-fields", response_model=CustomFieldResponse, status_code=status.HTTP_201_CREATED)
def create_custom_field(
    payload: CustomFieldCreate,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    if not payload.company_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="company_id is required",
        )
    company = db.query(Company).filter(Company.id == payload.company_id).first()
    if not company:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Company not found")

    field_key = _to_field_key(payload.field_label)
    if not field_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Field label must contain alphanumeric characters",
        )

    existing = (
        db.query(CustomFieldDefinition)
        .filter(
            CustomFieldDefinition.company_id == payload.company_id,
            CustomFieldDefinition.scope == payload.scope,
            CustomFieldDefinition.field_key == field_key,
        )
        .first()
    )
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Custom field '{field_key}' already exists for {payload.scope}",
        )

    clean_options = [opt.strip() for opt in payload.options_json if opt.strip()]
    if payload.field_type == "select" and not clean_options:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Dropdown ('select') fields require at least one option",
        )

    field = CustomFieldDefinition(
        company_id=payload.company_id,
        scope=payload.scope,
        field_key=field_key,
        field_label=payload.field_label.strip(),
        field_type=payload.field_type,
        options_json=clean_options,
    )
    db.add(field)
    db.flush()

    db.add(
        AuditLog(
            actor_user_id=current_user.id,
            company_id=company.id,
            action="CUSTOM_FIELD_CREATED",
            details={"scope": field.scope, "field_key": field.field_key, "field_type": field.field_type},
        )
    )
    db.commit()
    db.refresh(field)
    return field


@router.delete("/custom-fields/{field_id}")
def delete_custom_field(
    field_id: str,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    field = db.query(CustomFieldDefinition).filter(CustomFieldDefinition.id == field_id).first()
    if not field:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Custom field not found")

    db.add(
        AuditLog(
            actor_user_id=current_user.id,
            company_id=field.company_id,
            action="CUSTOM_FIELD_DELETED",
            details={"scope": field.scope, "field_key": field.field_key},
        )
    )
    db.delete(field)
    db.commit()
    return {"message": "Custom field deleted"}


# ---------- Audit Logs ----------
@router.get("/audit-logs")
def list_audit_logs(
    limit: int = Query(default=100, ge=1, le=500),
    company_id: Optional[str] = Query(default=None),
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    query = db.query(AuditLog)
    if company_id:
        query = query.filter(AuditLog.company_id == company_id)

    logs = query.order_by(AuditLog.created_at.desc()).limit(limit).all()
    users = {u.id: u.user_id for u in db.query(User).all()}
    companies = {c.id: c.name for c in db.query(Company).all()}

    return [
        {
            "id": log.id,
            "actor_user_id": users.get(log.actor_user_id, "system"),
            "company_id": log.company_id,
            "company_name": companies.get(log.company_id) if log.company_id else "Global",
            "action": log.action,
            "details": log.details or {},
            "created_at": log.created_at,
        }
        for log in logs
    ]