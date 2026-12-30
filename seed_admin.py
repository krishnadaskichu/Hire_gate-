import getpass
import sys
from sqlalchemy import inspect
import app.models  # noqa: F401
from app.auth import hash_password
from app.database import Base, SessionLocal, engine
from app.models import AuditLog, User


def seed_super_admin() -> None:
    Base.metadata.create_all(bind=engine)
    print("Tables ready:", inspect(engine).get_table_names())

    db = SessionLocal()
    try:
        user_id = "super_admin"
        existing = db.query(User).filter(User.user_id == user_id).first()
        if existing:
            print(f"Admin '{user_id}' already exists. Skipping.")
            return

        print("Creating initial Super Admin account (user_id: super_admin)")
        print("Note: characters stay hidden as you type the password.")
        password = getpass.getpass("Enter password (6-72 chars): ")
        confirm = getpass.getpass("Confirm password: ")

        if password != confirm:
            print("Error: passwords do not match.")
            sys.exit(1)

        byte_len = len(password.encode("utf-8"))
        if byte_len < 6 or byte_len > 72:
            print("Error: password must be between 6 and 72 bytes.")
            sys.exit(1)

        admin = User(
            company_id=None,
            user_id=user_id,
            password_hash=hash_password(password),
            role="ADMIN",
            permissions={"manage_admins": True, "manage_companies": True},
            must_change_password=False,
        )
        db.add(admin)
        db.flush()

        db.add(
            AuditLog(
                actor_user_id=admin.id,
                company_id=None,
                action="SUPER_ADMIN_SEEDED",
                details={"user_id": user_id},
            )
        )
        db.commit()
        print(f"Success! Super Admin '{user_id}' created.")
    finally:
        db.close()


if __name__ == "__main__":
    seed_super_admin()