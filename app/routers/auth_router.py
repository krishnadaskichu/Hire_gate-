from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.orm import Session
from app.auth import (
    create_access_token,
    get_current_user,
    hash_password,
    verify_password,
)
from app.config import settings
from app.database import get_db
from app.models import AuditLog, Company, User
from app.schemas import (
    ChangePasswordRequest,
    LoginRequest,
    TokenResponse,
    UserResponse,
)

router = APIRouter(prefix="/api/auth", tags=["Authentication"])


def _get_company_info(db: Session, company_id: str | None) -> tuple[str | None, str | None]:
    if not company_id:
        return None, None
    company = db.query(Company).filter(Company.id == company_id).first()
    if not company:
        return None, None
    return company.name, company.slug


@router.post("/login", response_model=TokenResponse)
def login(payload: LoginRequest, response: Response, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.user_id == payload.user_id.strip()).first()
    if not user or not verify_password(payload.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid user ID or password",
        )

    company_name, company_slug = None, None
    if user.company_id:
        company = db.query(Company).filter(Company.id == user.company_id).first()
        if company and not company.is_active and user.role != "ADMIN":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Company account is currently inactive",
            )
        if company:
            company_name = company.name
            company_slug = company.slug

    access_token = create_access_token(
        data={
            "sub": user.id,
            "user_id": user.user_id,
            "role": user.role,
            "company_id": user.company_id,
        }
    )

    # HttpOnly cookie for browser portal pages (set secure=True on HTTPS in production)
    response.set_cookie(
        key="access_token",
        value=f"Bearer {access_token}",
        httponly=True,
        samesite="lax",
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        secure=False,
    )

    db.add(
        AuditLog(
            actor_user_id=user.id,
            company_id=user.company_id,
            action="USER_LOGIN",
            details={"user_id": user.user_id, "role": user.role},
        )
    )
    db.commit()

    return TokenResponse(
        access_token=access_token,
        user=UserResponse.model_validate(user),
        company_name=company_name,
        company_slug=company_slug,
    )


@router.post("/logout")
def logout(response: Response):
    response.delete_cookie(key="access_token")
    return {"message": "Logged out successfully"}


@router.get("/me")
def get_me(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    company_name, company_slug = _get_company_info(db, current_user.company_id)
    return {
        "user": UserResponse.model_validate(current_user),
        "company_name": company_name,
        "company_slug": company_slug,
    }


@router.post("/change-password")
def change_password(
    payload: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not verify_password(payload.current_password, current_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect",
        )
    if payload.new_password == payload.current_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password must be different from the current password",
        )

    current_user.password_hash = hash_password(payload.new_password)
    current_user.must_change_password = False

    db.add(
        AuditLog(
            actor_user_id=current_user.id,
            company_id=current_user.company_id,
            action="PASSWORD_CHANGED",
            details={"user_id": current_user.user_id},
        )
    )
    db.commit()

    return {"message": "Password updated successfully"}