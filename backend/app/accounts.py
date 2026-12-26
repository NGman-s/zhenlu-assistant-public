"""Local provisioning. Passwords are read from an interactive prompt only."""
from __future__ import annotations

import argparse
import getpass
import hashlib
import secrets

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.database import Database
from app.models import AuditEvent, ConsultationSession, CreationRequest, Doctor, DoctorSession, Patient
from app.services.creation import scoped_key

ITERATIONS = 600_000


def password_hash(password: str) -> str:
    if not (12 <= len(password) <= 256 and password.strip()):
        raise ValueError("口令应为 12 至 256 个字符。")
    salt = secrets.token_bytes(16)
    result = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${salt.hex()}${result.hex()}"


def verify_password(password: str, encoded: str | None) -> bool:
    # Use the same work factor for an unknown account.
    salt, iterations, expected = bytes(16), ITERATIONS, bytes(32)
    if encoded:
        algorithm, rounds, salt_hex, result_hex = encoded.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        iterations, salt, expected = int(rounds), bytes.fromhex(salt_hex), bytes.fromhex(result_hex)
    actual = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return secrets.compare_digest(actual, expected) and encoded is not None


def create_doctor(db: Session, account: str, name: str, password: str, *,
                  institution: str | None = None, admin: bool = False) -> Doctor:
    account, name = account.strip().casefold(), name.strip()
    if not 1 <= len(account) <= 80 or not 1 <= len(name) <= 80 or len(institution or "") > 120:
        raise ValueError("账号和姓名为 1 至 80 个字符，机构最多 120 个字符。")
    doctor = Doctor(account=account, name=name, institution=institution, is_admin=admin,
                    password_hash=password_hash(password))
    db.add(doctor)
    db.flush()
    return doctor


def claim_legacy(db: Session, doctor: Doctor) -> tuple[int, int]:
    """Move the entire single-user workspace and its idempotency records together."""
    for kind, model in (("session", ConsultationSession), ("patient", Patient)):
        ids = select(model.id).where(model.owner_id.is_(None))
        for reservation in db.scalars(select(CreationRequest).where(
            CreationRequest.kind == kind, CreationRequest.resource_id.in_(ids),
        )).all():
            reservation.request_key = scoped_key(reservation.request_key, doctor.id)
    patients = db.execute(update(Patient).where(Patient.owner_id.is_(None)).values(owner_id=doctor.id))
    sessions = db.execute(update(ConsultationSession).where(ConsultationSession.owner_id.is_(None))
                          .values(owner_id=doctor.id, updated_at=ConsultationSession.updated_at))
    db.flush()
    return patients.rowcount, sessions.rowcount


def _read_password() -> str:
    password = getpass.getpass("新口令（至少 12 个字符）")
    if password != getpass.getpass("再次输入口令"):
        raise ValueError("两次输入的口令不同。")
    return password


def main() -> None:
    parser = argparse.ArgumentParser(description="医生账号维护")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    create.add_argument("account")
    create.add_argument("--name", required=True)
    create.add_argument("--institution")
    create.add_argument("--admin", action="store_true")
    for command in ("reset", "disable", "enable", "claim-legacy"):
        sub = commands.add_parser(command)
        sub.add_argument("account")
        if command == "claim-legacy":
            sub.add_argument("--all-unassigned", action="store_true", required=True)
    args = parser.parse_args()
    database = Database(Settings().database_url)
    try:
        password = _read_password() if args.command in ("create", "reset") else ""
        database.create_all()
        message = "账号操作已完成。"
        with database.session_factory.begin() as db:
            if args.command == "create":
                doctor = create_doctor(db, args.account, args.name, password,
                                       institution=args.institution, admin=args.admin)
            else:
                doctor = db.scalar(select(Doctor).where(
                    Doctor.account == args.account.strip().casefold(),
                ).with_for_update())
                if not doctor:
                    raise ValueError("找不到医生账号。")
                if args.command == "claim-legacy":
                    patients, sessions = claim_legacy(db, doctor)
                    message = f"已认领 {patients} 份档案、{sessions} 次问诊。"
                else:
                    db.execute(delete(DoctorSession).where(DoctorSession.doctor_id == doctor.id))
                    if args.command == "reset":
                        doctor.password_hash = password_hash(password)
                    else:
                        doctor.enabled = args.command == "enable"
            db.add(AuditEvent(actor_id=None, method="CLI", action=f"{args.command}/{doctor.id}", status_code=200))
        print(message)
    except IntegrityError:
        parser.error("账号、档案编号或创建请求编号冲突，操作已回滚。")
    except ValueError as exc:
        parser.error(str(exc))
    finally:
        database.dispose()


if __name__ == "__main__":
    main()
