import getpass
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone

try:
    import httpx
except ImportError:
    print("Missing 'httpx'. Run: pip install httpx")
    sys.exit(1)

BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
IST = timezone(timedelta(hours=5, minutes=30))
RESULTS: list[tuple[str, str, str]] = []


def record(status: str, step: str, detail: str = "") -> None:
    RESULTS.append((status, step, detail))
    tag = {"PASS": "[PASS]", "FAIL": "[FAIL]", "WARN": "[WARN]", "SKIP": "[SKIP]"}[status]
    suffix = f" -> {detail}" if detail else ""
    print(f"{tag} {step}{suffix}")


def make_test_pdf(text: str) -> bytes:
    """Builds a minimal valid PDF 1.4 with exact xref offsets so pypdf can parse it."""
    safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 11 Tf 72 720 Td ({safe}) Tj ET".encode("latin-1", errors="replace")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> >> /MediaBox [0 0 612 792] /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def check_page(client: httpx.Client, path: str, label: str) -> None:
    r = client.get(path, follow_redirects=False)
    if r.status_code == 200:
        record("PASS", f"Page {label}", f"GET {path} -> 200")
    else:
        record("FAIL", f"Page {label}", f"GET {path} -> {r.status_code}")


def main() -> None:
    admin_user = os.getenv("ADMIN_USER") or input("Admin User ID [super_admin]: ").strip() or "super_admin"
    admin_pass = os.getenv("ADMIN_PASS") or getpass.getpass(f"Password for {admin_user}: ")

    run_tag = str(int(time.time()))[-6:]
    test_email = f"e2e.hiregate+{run_tag}@example.com"

    with httpx.Client(base_url=BASE_URL, timeout=60.0) as client:
        # 1. Health & login page
        try:
            r = client.get("/api/health")
            assert r.status_code == 200 and r.json().get("status") == "ok", f"{r.status_code} {r.text}"
            record("PASS", "Health check", "/api/health ok")
        except Exception as exc:
            record("FAIL", "Health check", f"Server unreachable or unhealthy: {exc}")
            print("\nStart uvicorn first: uvicorn app.main:app --reload")
            sys.exit(1)

        check_page(client, "/login", "Login")

        # 2. Admin login (sets cookie + returns JWT)
        r = client.post("/api/auth/login", json={"user_id": admin_user, "password": admin_pass})
        if r.status_code != 200:
            record("FAIL", "Admin login", f"{r.status_code} {r.text}")
            sys.exit(1)
        token = r.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        record("PASS", "Admin login", f"role={r.json()['user']['role']}")

        # 3. Auth /me & HTML portals (cookie-based)
        r = client.get("/api/auth/me", headers=headers)
        record("PASS" if r.status_code == 200 else "FAIL", "GET /api/auth/me", f"{r.status_code}")
        check_page(client, "/admin", "Admin Portal")
        check_page(client, "/recruiter", "Recruiter Portal")

        # 4. Admin overview APIs
        for ep in ["/api/admin/stats", "/api/admin/companies", "/api/admin/users", "/api/admin/custom-fields", "/api/admin/audit-logs?limit=5"]:
            r = client.get(ep, headers=headers)
            record("PASS" if r.status_code == 200 else "FAIL", f"GET {ep}", f"{r.status_code}")

        companies = client.get("/api/admin/companies", headers=headers).json()
        if not companies:
            record("FAIL", "Company check", "No company found. Create one in /admin first.")
            sys.exit(1)
        company = next((c for c in companies if c.get("is_active")), companies[0])
        cid = company["id"]
        print(f"\nUsing company: {company['name']} (id={cid})")

        # 5. Recruiter stats & test role creation with JD file
        r = client.get("/api/recruiter/stats", params={"company_id": cid}, headers=headers)
        record("PASS" if r.status_code == 200 else "FAIL", "GET /api/recruiter/stats", f"{r.status_code}")

        jd_bytes = b"Role: Python FastAPI Engineer. Must know SQLAlchemy, MySQL, REST APIs, and Docker."
        r = client.post(
            "/api/recruiter/roles",
            headers=headers,
            data={
                "title": f"E2E Test Engineer {run_tag}",
                "jd_text": jd_bytes.decode("utf-8"),
                "custom_questions": "What is your notice period?\nName one production FastAPI API you shipped.",
                "is_open": "true",
                "company_id": cid,
            },
            files={"jd_file": ("test_jd.txt", jd_bytes, "text/plain")},
        )
        if r.status_code != 201:
            record("FAIL", "POST /api/recruiter/roles", f"{r.status_code} {r.text}")
            sys.exit(1)
        role = r.json()
        role_id, role_slug = role["id"], role["slug"]
        record("PASS", "Create job role + JD", f"slug={role_slug}")

        r = client.get(f"/api/recruiter/roles/{role_id}/jd-file", headers=headers)
        record("PASS" if r.status_code == 200 else "FAIL", "Download JD (recruiter)", f"{r.status_code}, {len(r.content)} bytes")

        # 6. Public apply page & JD download (no auth)
        anon = httpx.Client(base_url=BASE_URL, timeout=60.0)
        try:
            check_page(anon, f"/apply/{role_slug}", "Public Apply")
            r = anon.get(f"/api/apply/{role_slug}")
            record("PASS" if r.status_code == 200 else "FAIL", "GET /api/apply/{slug}", f"{r.status_code}")
            r = anon.get(f"/api/apply/{role_slug}/jd-file")
            record("PASS" if r.status_code == 200 else "FAIL", "Download JD (public)", f"{r.status_code}")

            # 7. Submit application with valid minimal PDF resume
            pdf_bytes = make_test_pdf("Candidate E2E Tester. 3 years Python, FastAPI, MySQL, SQLAlchemy, Docker.")
            r = anon.post(
                f"/api/apply/{role_slug}",
                data={
                    "full_name": f"E2E Tester {run_tag}",
                    "email": test_email,
                    "phone": "+919876543210",
                    "current_job_role": "Backend Developer",
                    "current_company": "Test Labs",
                },
                files={"resume": ("e2e_resume.pdf", pdf_bytes, "application/pdf")},
            )
            if r.status_code != 201:
                record("FAIL", "Submit application", f"{r.status_code} {r.text}")
                sys.exit(1)
            app_data = r.json()
            staging_id = app_data["staging_id"]
            invite_token = app_data["invite_token"]
            record("PASS", "Submit application", f"staging_id={staging_id}")

            # Duplicate email check (expects 409)
            r_dup = anon.post(
                f"/api/apply/{role_slug}",
                data={
                    "full_name": f"E2E Tester {run_tag}",
                    "email": test_email,
                    "phone": "+919876543210",
                },
                files={"resume": ("e2e_resume.pdf", pdf_bytes, "application/pdf")},
            )
            record(
                "PASS" if r_dup.status_code == 409 else "FAIL",
                "Duplicate email guard",
                f"expected 409, got {r_dup.status_code}",
            )

            # 8. Gate page & auto-reschedule
            check_page(anon, f"/interview/{invite_token}", "Interview Gate")
            r = anon.get(f"/api/apply/gate/{invite_token}")
            record("PASS" if r.status_code == 200 and r.json().get("can_start_interview") else "FAIL", "Gate check", f"{r.status_code}")

            tomorrow_ist = (datetime.now(IST) + timedelta(days=1)).strftime("%Y-%m-%d")
            r = anon.post(
                f"/api/apply/gate/{invite_token}/reschedule",
                json={"scheduled_date": tomorrow_ist, "scheduled_time": "11:00", "reason": "E2E auto-reschedule test"},
            )
            if r.status_code == 200 and r.json().get("status") == "INVITED":
                record("PASS", "Auto-reschedule", r.json().get("scheduled_for_ist", ""))
            else:
                record("FAIL", "Auto-reschedule", f"{r.status_code} {r.text}")

            # 9. Staging management endpoints
            r = client.get("/api/staging", params={"company_id": cid, "role_id": role_id}, headers=headers)
            found = r.status_code == 200 and any(x["id"] == staging_id for x in r.json())
            record("PASS" if found else "FAIL", "List staging applicants", f"{r.status_code}")

            r = client.get(f"/api/staging/{staging_id}/resume", headers=headers)
            record("PASS" if r.status_code == 200 else "FAIL", "Download staging resume", f"{r.status_code}")

            r = client.post(f"/api/staging/{staging_id}/remind", headers=headers)
            record("PASS" if r.status_code == 200 and r.json().get("status") == "REMINDED" else "FAIL", "Remind staging", f"{r.status_code}")

            r = client.post(f"/api/staging/{staging_id}/extend", json={"hours": 48}, headers=headers)
            record("PASS" if r.status_code == 200 and r.json().get("status") == "INVITED" else "FAIL", "Extend +48h", f"{r.status_code}")

            # 10. Interview questions (Gemini or fallback)
            r = anon.get(f"/api/interview/{invite_token}/questions")
            if r.status_code != 200:
                record("FAIL", "Load interview questions", f"{r.status_code} {r.text}")
                questions = []
            else:
                q_data = r.json()
                questions = q_data.get("questions", [])
                src = q_data.get("question_source")
                status_tag = "PASS" if src == "gemini" else "WARN"
                record(status_tag, "Load interview questions", f"count={len(questions)}, source={src}")

            # 11. Submit interview answers & verify Gemini evaluation
            if questions:
                sample_answers = [
                    {
                        "question": q["question"],
                        "answer": (
                            "I built and deployed a production FastAPI service backed by MySQL and SQLAlchemy ORM, "
                            "handling authentication, async uploads, Alembic migrations, and Docker deployment."
                        ),
                        "source": q.get("source", "core"),
                    }
                    for q in questions
                ]
                r = anon.post(f"/api/interview/{invite_token}/submit", json={"answers": sample_answers})
                if r.status_code == 201:
                    sub = r.json()
                    leaked = "ai_score" in sub or "recommendation" in sub
                    record(
                        "PASS" if not leaked else "FAIL",
                        "Submit interview & score",
                        f"status={sub.get('status')}, score_leaked={leaked}",
                    )
                    # Check gate is now COMPLETED
                    rg = anon.get(f"/api/apply/gate/{invite_token}")
                    record(
                        "PASS" if rg.status_code == 200 and rg.json().get("status") == "COMPLETED" else "FAIL",
                        "Post-submit gate lock",
                        f"status={rg.json().get('status') if rg.status_code == 200 else rg.status_code}",
                    )

                    # 12. Recruiter review, resume & decision
                    rc = client.get("/api/recruiter/candidates", params={"company_id": cid, "role_id": role_id}, headers=headers)
                    cands = rc.json() if rc.status_code == 200 else []
                    match = next((c for c in cands if c.get("email") == test_email), None)
                    if not match:
                        record("FAIL", "Find evaluated candidate", f"count={len(cands)}")
                    else:
                        cand_id = match["id"]
                        record("PASS", "Evaluated candidate listed", f"ai_score={match.get('ai_score')}")
                        rd = client.get(f"/api/recruiter/candidates/{cand_id}", headers=headers)
                        record("PASS" if rd.status_code == 200 else "FAIL", "Candidate detail + transcript", f"{rd.status_code}")
                        rr = client.get(f"/api/recruiter/candidates/{cand_id}/resume", headers=headers)
                        record("PASS" if rr.status_code == 200 else "FAIL", "Download evaluated resume", f"{rr.status_code}")
                        rp = client.patch(
                            f"/api/recruiter/candidates/{cand_id}/decision",
                            json={"decision_status": "SHORTLISTED"},
                            headers=headers,
                        )
                        record(
                            "PASS" if rp.status_code == 200 and rp.json().get("decision_status") == "SHORTLISTED" else "FAIL",
                            "Update recruiter decision",
                            f"{rp.status_code}",
                        )
                elif r.status_code == 503:
                    record("WARN", "Submit interview & score", f"GEMINI_API_KEY not configured (503): {r.text}")
                else:
                    record("FAIL", "Submit interview & score", f"{r.status_code} {r.text}")
            else:
                record("SKIP", "Submit interview & score", "Skipped because questions failed to load")
        finally:
            anon.close()

        # 13. Daily KPI log create + delete cleanup
        r = client.post(
            "/api/recruiter/daily-logs",
            params={"company_id": cid},
            headers=headers,
            json={
                "role_id": role_id,
                "log_date": date.today().isoformat(),
                "applied_count": 2,
                "attended_count": 1,
                "rejected_count": 0,
                "extra_fields": {},
                "notes": "E2E smoke test",
            },
        )
        if r.status_code == 201:
            log_id = r.json()["id"]
            record("PASS", "Create daily KPI log", f"log_id={log_id}")
            rd = client.delete(f"/api/recruiter/daily-logs/{log_id}", headers=headers)
            record("PASS" if rd.status_code == 200 else "FAIL", "Delete daily KPI log", f"{rd.status_code}")
        else:
            record("FAIL", "Create daily KPI log", f"{r.status_code} {r.text}")

        # 14. Close the test role so it stays tidy
        rt = client.patch(f"/api/recruiter/roles/{role_id}/toggle", headers=headers)
        record(
            "PASS" if rt.status_code == 200 and rt.json().get("is_open") is False else "FAIL",
            "Close test role",
            f"is_open={rt.json().get('is_open') if rt.status_code == 200 else rt.status_code}",
        )

    # Summary
    counts = {k: sum(1 for s, _, _ in RESULTS if s == k) for k in ("PASS", "WARN", "FAIL", "SKIP")}
    print("\n=== SUMMARY ===")
    print(f"PASS: {counts['PASS']} | WARN: {counts['WARN']} | FAIL: {counts['FAIL']} | SKIP: {counts['SKIP']}")
    print(f"Leftover test data (since role/candidate delete routes don't exist yet): closed role '{role_slug}' and applicant '{test_email}'.")
    if counts["FAIL"] > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()