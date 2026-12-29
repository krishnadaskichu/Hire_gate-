from datetime import date, datetime
from typing import Any, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field


# ---------- Auth ----------
class LoginRequest(BaseModel):
    user_id: str = Field(..., min_length=1, max_length=100)
    password: str = Field(..., min_length=1, max_length=72)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=72)
    new_password: str = Field(..., min_length=6, max_length=72)


class UserCreate(BaseModel):
    user_id: str = Field(..., min_length=3, max_length=100)
    password: str = Field(..., min_length=6, max_length=72)
    role: Literal["ADMIN", "RECRUITER"]
    company_id: Optional[str] = None
    permissions: Optional[dict[str, Any]] = None
    must_change_password: bool = True


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    company_id: Optional[str] = None
    user_id: str
    role: str
    permissions: Optional[dict[str, Any]] = None
    must_change_password: bool
    created_at: Optional[datetime] = None


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserResponse
    company_name: Optional[str] = None
    company_slug: Optional[str] = None


# ---------- Companies ----------
class CompanyCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=255)
    slug: Optional[str] = Field(default=None, max_length=255)
    logo_url: Optional[str] = None


class CompanyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    slug: str
    logo_url: Optional[str] = None
    is_active: bool
    created_at: Optional[datetime] = None


# ---------- Job Roles ----------
class JobRoleCreate(BaseModel):
    title: str = Field(..., min_length=2, max_length=255)
    jd_text: Optional[str] = None
    custom_questions: list[str] = Field(default_factory=list)
    is_open: bool = True


class JobRoleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    company_id: str
    title: str
    slug: str
    jd_text: Optional[str] = None
    jd_file_url: Optional[str] = None
    custom_questions: Optional[list[Any]] = None
    is_open: bool
    created_at: Optional[datetime] = None


# ---------- No-Code Custom Fields ----------
class CustomFieldCreate(BaseModel):
    company_id: Optional[str] = None
    scope: Literal["JOB_ROLE", "CANDIDATE", "DAILY_LOG"]
    field_label: str = Field(..., min_length=1, max_length=255)
    field_type: Literal["text", "number", "date", "select", "boolean"] = "text"
    options_json: list[str] = Field(default_factory=list)


class CustomFieldResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    company_id: str
    scope: str
    field_key: str
    field_label: str
    field_type: str
    options_json: Optional[list[Any]] = None
    created_at: Optional[datetime] = None


# ---------- Daily Role Logs ----------
class DailyRoleLogCreate(BaseModel):
    role_id: str
    log_date: date
    applied_count: int = Field(default=0, ge=0)
    attended_count: int = Field(default=0, ge=0)
    rejected_count: int = Field(default=0, ge=0)
    extra_fields: dict[str, Any] = Field(default_factory=dict)
    notes: Optional[str] = None


class DailyRoleLogResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    company_id: str
    role_id: str
    log_date: date
    applied_count: int
    attended_count: int
    rejected_count: int
    extra_fields: Optional[dict[str, Any]] = None
    notes: Optional[str] = None
    created_by: Optional[str] = None
    created_at: Optional[datetime] = None