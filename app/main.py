from pathlib import Path
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from app.routers import (
    admin_router,
    apply_router,
    auth_router,
    bulk_import_router,
    email_router,
    interview_router,
    pages_router,
    recruiter_router,
    role_candidates_router,
)

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)
(STATIC_DIR / "css").mkdir(parents=True, exist_ok=True)
(BASE_DIR / "uploads" / "jds").mkdir(parents=True, exist_ok=True)
(BASE_DIR / "uploads" / "resumes").mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Acquarius Hire Gate", version="1.0.0")

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

app.include_router(pages_router.router)
app.include_router(auth_router.router)
app.include_router(admin_router.router)
app.include_router(recruiter_router.router)
app.include_router(apply_router.public_router)
app.include_router(apply_router.staging_router)
app.include_router(interview_router.interview_router)
app.include_router(interview_router.candidate_router)
app.include_router(email_router.router)
app.include_router(role_candidates_router.router)
app.include_router(bulk_import_router.router)


@app.get("/api/health")
def health_check():
    return {"status": "ok"}