import uuid
from sqlalchemy import (
    Boolean,
    CHAR,
    Column,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.orm import relationship
from app.database import Base


def generate_uuid() -> str:
    return str(uuid.uuid4())


class Company(Base):
    __tablename__ = "companies"

    id = Column(CHAR(36), primary_key=True, default=generate_uuid)
    name = Column(String(255), nullable=False)
    slug = Column(String(255), nullable=False, unique=True)
    logo_url = Column(Text, nullable=True)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, server_default=func.now())

    users = relationship("User", back_populates="company", cascade="all, delete-orphan")
    job_roles = relationship("JobRole", back_populates="company", cascade="all, delete-orphan")
    custom_fields = relationship("CustomFieldDefinition", back_populates="company", cascade="all, delete-orphan")
    daily_logs = relationship("DailyRoleLog", back_populates="company", cascade="all, delete-orphan")
    email_templates = relationship("EmailTemplate", back_populates="company", cascade="all, delete-orphan")
    evaluated_candidates = relationship("CandidateEvaluated", back_populates="company", cascade="all, delete-orphan")


class User(Base):
    __tablename__ = "users"

    id = Column(CHAR(36), primary_key=True, default=generate_uuid)
    company_id = Column(CHAR(36), ForeignKey("companies.id", ondelete="CASCADE"), nullable=True)
    user_id = Column(String(100), nullable=False, unique=True)
    password_hash = Column(String(255), nullable=False)
    role = Column(Enum("ADMIN", "RECRUITER", name="user_role_enum"), nullable=False)
    permissions = Column(JSON, default=lambda: {"manage_admins": False, "manage_companies": True})
    must_change_password = Column(Boolean, default=True)
    created_at = Column(DateTime, server_default=func.now())

    company = relationship("Company", back_populates="users")


class JobRole(Base):
    __tablename__ = "job_roles"

    id = Column(CHAR(36), primary_key=True, default=generate_uuid)
    company_id = Column(CHAR(36), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    title = Column(String(255), nullable=False)
    slug = Column(String(255), nullable=False, unique=True)
    jd_text = Column(LONGTEXT, nullable=True)
    jd_file_url = Column(Text, nullable=True)
    custom_questions = Column(JSON, default=list)
    is_open = Column(Boolean, default=True)
    created_at = Column(DateTime, server_default=func.now())

    company = relationship("Company", back_populates="job_roles")
    staging_candidates = relationship("CandidateStaging", back_populates="job_role", cascade="all, delete-orphan")
    evaluated_candidates = relationship("CandidateEvaluated", back_populates="job_role", cascade="all, delete-orphan")
    daily_logs = relationship("DailyRoleLog", back_populates="job_role", cascade="all, delete-orphan")


class CandidateStaging(Base):
    __tablename__ = "candidates_staging"
    __table_args__ = (UniqueConstraint("role_id", "email", name="uq_role_email"),)

    id = Column(CHAR(36), primary_key=True, default=generate_uuid)
    role_id = Column(CHAR(36), ForeignKey("job_roles.id", ondelete="CASCADE"), nullable=False)
    full_name = Column(String(255), nullable=False)
    email = Column(String(255), nullable=False)
    phone = Column(String(50), nullable=False)
    current_job_role = Column(String(255), nullable=True)
    current_company = Column(String(255), nullable=True)
    resume_url = Column(Text, nullable=True)
    invite_token = Column(String(255), nullable=False, unique=True)
    status = Column(
        Enum("INVITED", "REMINDED", "COMPLETED", "EXPIRED", "RESCHEDULE_REQUESTED", name="staging_status_enum"),
        default="INVITED",
    )
    applied_at = Column(DateTime, server_default=func.now())
    expires_at = Column(DateTime, nullable=False)

    job_role = relationship("JobRole", back_populates="staging_candidates")
    evaluated_record = relationship("CandidateEvaluated", back_populates="staging", uselist=False, cascade="all, delete-orphan")


class CandidateEvaluated(Base):
    __tablename__ = "candidates_evaluated"

    id = Column(CHAR(36), primary_key=True, default=generate_uuid)
    staging_id = Column(CHAR(36), ForeignKey("candidates_staging.id", ondelete="CASCADE"), nullable=False, unique=True)
    role_id = Column(CHAR(36), ForeignKey("job_roles.id", ondelete="CASCADE"), nullable=False)
    company_id = Column(CHAR(36), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    full_name = Column(String(255), nullable=False)
    email = Column(String(255), nullable=False)
    phone = Column(String(50), nullable=False)
    current_job_role = Column(String(255), nullable=True)
    current_company = Column(String(255), nullable=True)
    resume_url = Column(Text, nullable=True)
    answers_json = Column(JSON, nullable=False)
    ai_score = Column(Numeric(5, 2), nullable=True)
    ai_feedback = Column(Text, nullable=True)
    extra_fields = Column(JSON, default=dict)
    decision_status = Column(
        Enum("PENDING", "SHORTLISTED", "SELECTED", "REJECTED", name="decision_status_enum"),
        default="PENDING",
    )
    mail_sent_status = Column(
        Enum("NONE", "SELECTION_SENT", "REJECTION_SENT", name="mail_sent_status_enum"),
        default="NONE",
    )
    completed_at = Column(DateTime, server_default=func.now())

    staging = relationship("CandidateStaging", back_populates="evaluated_record")
    job_role = relationship("JobRole", back_populates="evaluated_candidates")
    company = relationship("Company", back_populates="evaluated_candidates")


class CustomFieldDefinition(Base):
    __tablename__ = "custom_field_definitions"

    id = Column(CHAR(36), primary_key=True, default=generate_uuid)
    company_id = Column(CHAR(36), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    scope = Column(Enum("JOB_ROLE", "CANDIDATE", "DAILY_LOG", name="field_scope_enum"), nullable=False)
    field_key = Column(String(100), nullable=False)
    field_label = Column(String(255), nullable=False)
    field_type = Column(Enum("text", "number", "date", "select", "boolean", name="field_type_enum"), default="text")
    options_json = Column(JSON, default=list)
    created_at = Column(DateTime, server_default=func.now())

    company = relationship("Company", back_populates="custom_fields")


class DailyRoleLog(Base):
    __tablename__ = "daily_role_logs"
    __table_args__ = (UniqueConstraint("role_id", "log_date", name="uq_role_date"),)

    id = Column(CHAR(36), primary_key=True, default=generate_uuid)
    company_id = Column(CHAR(36), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    role_id = Column(CHAR(36), ForeignKey("job_roles.id", ondelete="CASCADE"), nullable=False)
    log_date = Column(Date, nullable=False)
    applied_count = Column(Integer, default=0)
    attended_count = Column(Integer, default=0)
    rejected_count = Column(Integer, default=0)
    extra_fields = Column(JSON, default=dict)
    notes = Column(Text, nullable=True)
    created_by = Column(CHAR(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    company = relationship("Company", back_populates="daily_logs")
    job_role = relationship("JobRole", back_populates="daily_logs")
    creator = relationship("User", foreign_keys=[created_by])


class EmailTemplate(Base):
    __tablename__ = "email_templates"
    __table_args__ = (UniqueConstraint("company_id", "template_type", name="uq_company_template"),)

    id = Column(CHAR(36), primary_key=True, default=generate_uuid)
    company_id = Column(CHAR(36), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    template_type = Column(Enum("INVITE", "REMINDER", "SELECTION", "REJECTION", name="template_type_enum"), nullable=False)
    subject = Column(String(255), nullable=False)
    body_html = Column(LONGTEXT, nullable=False)
    cc_emails = Column(JSON, default=list)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    company = relationship("Company", back_populates="email_templates")


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(CHAR(36), primary_key=True, default=generate_uuid)
    actor_user_id = Column(CHAR(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    company_id = Column(CHAR(36), ForeignKey("companies.id", ondelete="SET NULL"), nullable=True)
    action = Column(String(100), nullable=False)
    details = Column(JSON, default=dict)
    created_at = Column(DateTime, server_default=func.now())

    actor = relationship("User", foreign_keys=[actor_user_id])
    company = relationship("Company", foreign_keys=[company_id])