from pathlib import Path
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from app.auth import decode_access_token
from app.database import get_db
from app.models import Company, User

BASE_DIR = Path(__file__).resolve().parent.parent.parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

router = APIRouter(tags=["Portal Pages"])


def _get_cookie_user(request: Request, db: Session) -> Optional[User]:
    raw_token = request.cookies.get("access_token")
    if not raw_token:
        return None
    token = raw_token[7:].strip() if raw_token.startswith("Bearer ") else raw_token
    try:
        payload = decode_access_token(token)
    except HTTPException:
        return None
    user_pk = payload.get("sub")
    if not user_pk:
        return None
    return db.query(User).filter(User.id == user_pk).first()


@router.get("/", include_in_schema=False)
def home(request: Request, db: Session = Depends(get_db)):
    user = _get_cookie_user(request, db)
    if user:
        target = "/admin" if user.role == "ADMIN" else "/recruiter"
        return RedirectResponse(url=target, status_code=302)
    return RedirectResponse(url="/login", status_code=302)


@router.get("/login", include_in_schema=False)
def login_page(request: Request, db: Session = Depends(get_db)):
    error = request.query_params.get("error")
    if not error:
        user = _get_cookie_user(request, db)
        if user and not user.must_change_password:
            target = "/admin" if user.role == "ADMIN" else "/recruiter"
            return RedirectResponse(url=target, status_code=302)
    return templates.TemplateResponse(request=request, name="login.html", context={})


@router.get("/admin", include_in_schema=False)
def admin_portal_page(request: Request, db: Session = Depends(get_db)):
    user = _get_cookie_user(request, db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    if user.role != "ADMIN":
        return RedirectResponse(url="/login?error=admin_only", status_code=302)
    if user.must_change_password:
        return RedirectResponse(url="/login?error=change_password", status_code=302)

    perms = user.permissions or {}
    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context={
            "user_id": user.user_id,
            "user_initials": (user.user_id[:2] or "AD").upper(),
            "can_manage_admins": bool(perms.get("manage_admins", False)),
            "can_manage_companies": bool(perms.get("manage_companies", True)),
        },
    )


@router.get("/recruiter", include_in_schema=False)
def recruiter_portal_page(request: Request, db: Session = Depends(get_db)):
    user = _get_cookie_user(request, db)
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    if user.must_change_password:
        return RedirectResponse(url="/login?error=change_password", status_code=302)

    company_name = ""
    if user.company_id:
        company = db.query(Company).filter(Company.id == user.company_id).first()
        company_name = company.name if company else ""

    return templates.TemplateResponse(
        request=request,
        name="recruiter.html",
        context={
            "user_id": user.user_id,
            "user_initials": (user.user_id[:2] or "HR").upper(),
            "user_role": user.role,
            "company_id": user.company_id or "",
            "company_name": company_name,
        },
    )


@router.get("/apply/{slug}", include_in_schema=False)
def public_apply_page(request: Request, slug: str):
    return templates.TemplateResponse(
        request=request,
        name="apply.html",
        context={"slug": slug},
    )


@router.get("/interview/{token}", include_in_schema=False)
def interview_gate_page(request: Request, token: str):
    return templates.TemplateResponse(
        request=request,
        name="interview.html",
        context={"token": token},
    )