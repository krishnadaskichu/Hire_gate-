import csv
import io
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.database import get_db
from app.models import AuditLog, CandidateStaging, JobRole, User
from app.routers.recruiter_router import _resolve_company

router = APIRouter(prefix="/api/bulk-import", tags=["Bulk Applicant Import"])

ALLOWED_EXTENSIONS = {".csv", ".xlsx"}
MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB
DEFAULT_INVITE_HOURS = 48
IST = timezone(timedelta(hours=5, minutes=30))
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

HEADER_ALIASES = {
    "fullname": "full_name",
    "name": "full_name",
    "candidatename": "full_name",
    "applicantname": "full_name",
    "email": "email",
    "emailid": "email",
    "emailaddress": "email",
    "mail": "email",
    "phone": "phone",
    "phonenumber": "phone",
    "mobile": "phone",
    "mobilenumber": "phone",
    "contact": "phone",
    "contactnumber": "phone",
    "currentjobrole": "current_job_role",
    "currentrole": "current_job_role",
    "jobrole": "current_job_role",
    "role": "current_job_role",
    "designation": "current_job_role",
    "title": "current_job_role",
    "currentcompany": "current_company",
    "company": "current_company",
    "companyname": "current_company",
    "organization": "current_company",
    "organisation": "current_company",
    "employer": "current_company",
}

TEMPLATE_HEADERS = ["full_name", "email", "phone", "current_job_role", "current_company"]
TEMPLATE_SAMPLE = ["Aarav Nair", "aarav.nair@example.com", "+919876543210", "Python Developer", "Acme Tech"]


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _format_ist(dt_utc_naive: datetime) -> str:
    return (
        dt_utc_naive.replace(tzinfo=timezone.utc)
        .astimezone(IST)
        .strftime("%d %b %Y, %I:%M %p IST")
    )


def _normalize_header(raw: Any) -> str:
    key = re.sub(r"[^a-z0-9]+", "", str(raw or "").strip().lower())
    return HEADER_ALIASES.get(key, "")


def _clean_cell(value: Any, is_phone: bool = False) -> str:
    if value is None:
        return ""
    if is_phone and isinstance(value, (int, float)):
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return str(value).strip()
    text = str(value).strip()
    if is_phone and text.endswith(".0") and text[:-2].lstrip("+").isdigit():
        text = text[:-2]
    return text


def _parse_csv(content: bytes) -> list[tuple[int, dict[str, str]]]:
    try:
        decoded = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        decoded = content.decode("latin-1", errors="replace")

    reader = csv.reader(io.StringIO(decoded))
    raw_rows = list(reader)
    if not raw_rows:
        return []

    header_map = [_normalize_header(col) for col in raw_rows[0]]
    parsed: list[tuple[int, dict[str, str]]] = []
    for row_num, values in enumerate(raw_rows[1:], start=2):
        if not any(str(v or "").strip() for v in values):
            continue
        record: dict[str, str] = {}
        for idx, field in enumerate(header_map):
            if not field or field in record:
                continue
            val = values[idx] if idx < len(values) else ""
            record[field] = _clean_cell(val, is_phone=(field == "phone"))
        parsed.append((row_num, record))
    return parsed


def _parse_xlsx(content: bytes) -> list[tuple[int, dict[str, str]]]:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="openpyxl is not installed. Run: pip install openpyxl",
        ) from exc

    try:
        wb = load_workbook(filename=io.BytesIO(content), read_only=True, data_only=True)
        ws = wb.active
        raw_rows = list(ws.iter_rows(values_only=True))
        wb.close()
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Could not read Excel file: {exc}",
        ) from exc

    if not raw_rows:
        return []

    header_map = [_normalize_header(col) for col in raw_rows[0]]
    parsed: list[tuple[int, dict[str, str]]] = []
    for row_num, values in enumerate(raw_rows[1:], start=2):
        if not values or not any(v is not None and str(v).strip() for v in values):
            continue
        record: dict[str, str] = {}
        for idx, field in enumerate(header_map):
            if not field or field in record:
                continue
            val = values[idx] if idx < len(values) else None
            record[field] = _clean_cell(val, is_phone=(field == "phone"))
        parsed.append((row_num, record))
    return parsed


@router.get("/template")
def download_import_template(
    fmt: Literal["xlsx", "csv"] = Query(default="xlsx"),
    current_user: User = Depends(get_current_user),
):
    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(TEMPLATE_HEADERS)
        writer.writerow(TEMPLATE_SAMPLE)
        return StreamingResponse(
            io.BytesIO(buf.getvalue().encode("utf-8-sig")),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="hiregate_bulk_import_template.csv"'},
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
    ws.title = "Applicants"
    ws.append(TEMPLATE_HEADERS)
    ws.append(TEMPLATE_SAMPLE)

    header_fill = PatternFill(start_color="2F7D8D", end_color="2F7D8D", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")
    for idx in range(1, len(TEMPLATE_HEADERS) + 1):
        cell = ws.cell(row=1, column=idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(vertical="center")
        ws.column_dimensions[get_column_letter(idx)].width = 24

    ws.freeze_panes = "A2"
    out = io.BytesIO()
    wb.save(out)
    out.seek(0)

    return StreamingResponse(
        out,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="hiregate_bulk_import_template.xlsx"'},
    )


@router.post("/upload")
def bulk_import_applicants(
    role_id: str = Form(...),
    invite_hours: int = Form(default=DEFAULT_INVITE_HOURS),
    dry_run: bool = Form(default=False),
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    role = db.query(JobRole).filter(JobRole.id == role_id.strip()).first()
    if not role:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job role not found")

    company = _resolve_company(db, current_user, role.company_id)

    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported file type. Upload a .csv or .xlsx file.",
        )

    content = file.file.read(MAX_UPLOAD_BYTES + 1)
    if not content:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Uploaded file is empty")
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="File exceeds the 5 MB limit")

    rows = _parse_csv(content) if ext == ".csv" else _parse_xlsx(content)
    if not rows:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No applicant rows found. Make sure the file has headers and at least one data row.",
        )

    sample_keys = set(rows[0][1].keys())
    missing_cols = {"full_name", "email", "phone"} - sample_keys
    if missing_cols:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Missing required column(s): {', '.join(sorted(missing_cols))}. Download the sample template for the exact format.",
        )

    existing_emails = {
        str(email).strip().lower()
        for (email,) in db.query(CandidateStaging.email)
        .filter(CandidateStaging.role_id == role.id)
        .all()
    }
    seen_in_file: set[str] = set()

    clamped_hours = max(1, min(168, int(invite_hours or DEFAULT_INVITE_HOURS)))
    now_utc = _utc_now_naive()
    expires_at = now_utc + timedelta(hours=clamped_hours)

    valid_records: list[dict[str, Any]] = []
    duplicates: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for row_num, rec in rows:
        name = rec.get("full_name", "").strip()[:255]
        email = rec.get("email", "").strip().lower()[:255]
        phone = rec.get("phone", "").strip()[:50]
        cur_role = rec.get("current_job_role", "").strip()[:255] or None
        cur_company = rec.get("current_company", "").strip()[:255] or None

        if len(name) < 2:
            errors.append({"row": row_num, "email": email, "reason": "Full name is missing or too short"})
            continue
        if not EMAIL_PATTERN.match(email):
            errors.append({"row": row_num, "email": email, "reason": "Invalid or missing email address"})
            continue
        if len(re.sub(r"\D", "", phone)) < 7:
            errors.append({"row": row_num, "email": email, "reason": "Invalid or missing phone number"})
            continue
        if email in existing_emails:
            duplicates.append({"row": row_num, "email": email, "reason": "Already exists for this job role"})
            continue
        if email in seen_in_file:
            duplicates.append({"row": row_num, "email": email, "reason": "Duplicate email inside uploaded file"})
            continue

        seen_in_file.add(email)
        valid_records.append(
            {
                "row": row_num,
                "full_name": name,
                "email": email,
                "phone": phone,
                "current_job_role": cur_role,
                "current_company": cur_company,
            }
        )

    if dry_run:
        return {
            "dry_run": True,
            "role_id": role.id,
            "role_title": role.title,
            "total_rows": len(rows),
            "ready_count": len(valid_records),
            "imported_count": 0,
            "skipped_duplicate_count": len(duplicates),
            "error_count": len(errors),
            "duplicates": duplicates[:25],
            "errors": errors[:25],
            "sample_ready": valid_records[:5],
        }

    created_items: list[dict[str, Any]] = []
    if valid_records:
        try:
            for item in valid_records:
                token = secrets.token_urlsafe(32)
                staging = CandidateStaging(
                    role_id=role.id,
                    full_name=item["full_name"],
                    email=item["email"],
                    phone=item["phone"],
                    current_job_role=item["current_job_role"],
                    current_company=item["current_company"],
                    resume_url=None,
                    invite_token=token,
                    status="INVITED",
                    applied_at=now_utc,
                    expires_at=expires_at,
                )
                db.add(staging)
                db.flush()
                created_items.append(
                    {
                        "id": staging.id,
                        "full_name": staging.full_name,
                        "email": staging.email,
                        "interview_path": f"/interview/{token}",
                    }
                )

            db.add(
                AuditLog(
                    actor_user_id=current_user.id,
                    company_id=company.id,
                    action="BULK_APPLICANTS_IMPORTED",
                    details={
                        "role_id": role.id,
                        "role_title": role.title,
                        "filename": Path(file.filename or "").name,
                        "imported_count": len(created_items),
                        "skipped_duplicate_count": len(duplicates),
                        "error_count": len(errors),
                        "invite_hours": clamped_hours,
                        "expires_at_ist": _format_ist(expires_at),
                    },
                )
            )
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Import interrupted by a duplicate email created concurrently. Please retry.",
            ) from exc

    return {
        "dry_run": False,
        "role_id": role.id,
        "role_title": role.title,
        "total_rows": len(rows),
        "ready_count": len(valid_records),
        "imported_count": len(created_items),
        "skipped_duplicate_count": len(duplicates),
        "error_count": len(errors),
        "expires_at_ist": _format_ist(expires_at),
        "imported": created_items[:25],
        "duplicates": duplicates[:25],
        "errors": errors[:25],
    }