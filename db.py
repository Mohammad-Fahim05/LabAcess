"""Shared transaction boundary, initial schema and synthetic fixtures."""

import re
import hashlib
import os
import secrets
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import create_engine, event, text

ROOT = Path(__file__).resolve().parent
engine = create_engine(
    os.getenv(
        "DATABASE_URL", "sqlite:///" + (ROOT / "labaccess.db").as_posix()
    ).replace("postgresql://", "postgresql+psycopg://", 1),
    pool_pre_ping=True,
)
PG = engine.dialect.name == "postgresql"

if not PG:

    @event.listens_for(engine, "connect")
    def sqlite_settings(conn, _):
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")


def now():
    return datetime.now(timezone.utc)


def stamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def run(c, sql, **params):
    return c.execute(text(sql), params)


def one(c, sql, **params):
    return run(c, sql, **params).mappings().first()


@contextmanager
def transaction(write=False):
    with engine.connect() as c:
        with c.begin():
            if write and not PG:
                c.exec_driver_sql("BEGIN IMMEDIATE")
            yield c


def lock(c):
    run(c, "SELECT id FROM desk_lock WHERE id=1" + (" FOR UPDATE" if PG else ""))


def digest(password, salt):
    return hashlib.scrypt(
        password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1
    ).hex()


TABLES = [
    "equipment(id TEXT PRIMARY KEY, name TEXT NOT NULL)",
    "users(id TEXT PRIMARY KEY, role TEXT NOT NULL, salt TEXT NOT NULL, password TEXT NOT NULL)",
    "sessions(token TEXT PRIMARY KEY, owner TEXT REFERENCES users(id), expires TEXT NOT NULL)",
    "training(owner TEXT PRIMARY KEY REFERENCES users(id), valid_until TEXT NOT NULL)",
    "policies(version INTEGER PRIMARY KEY, effective TEXT NOT NULL, training BOOLEAN NOT NULL, approval BOOLEAN NOT NULL, hours INTEGER NOT NULL, citation TEXT NOT NULL)",
    "requests(id TEXT PRIMARY KEY, owner TEXT REFERENCES users(id), equipment TEXT REFERENCES equipment(id), starts TEXT NOT NULL, ends TEXT NOT NULL, status TEXT NOT NULL, version INTEGER REFERENCES policies(version), UNIQUE(owner,equipment,starts,ends))",
    "approvals(id TEXT PRIMARY KEY, req TEXT REFERENCES requests(id), staff TEXT REFERENCES users(id), version INTEGER REFERENCES policies(version), decision TEXT NOT NULL, at TEXT NOT NULL)",
    "bookings(receipt TEXT PRIMARY KEY, req TEXT UNIQUE REFERENCES requests(id), equipment TEXT REFERENCES equipment(id), starts TEXT NOT NULL, ends TEXT NOT NULL, version INTEGER REFERENCES policies(version), lo BIGINT NOT NULL, hi BIGINT NOT NULL, CHECK(lo<hi))",
    "audit(id TEXT PRIMARY KEY, req TEXT REFERENCES requests(id), actor TEXT REFERENCES users(id), action TEXT NOT NULL, version INTEGER REFERENCES policies(version), at TEXT NOT NULL)",
]


def schema(c):
    for definition in TABLES:
        run(c, "CREATE TABLE " + definition)
    if PG:
        run(c, "CREATE EXTENSION IF NOT EXISTS btree_gist")
        run(
            c,
            "ALTER TABLE bookings ADD CONSTRAINT available EXCLUDE USING gist (equipment WITH =, int8range(lo,hi,'[)') WITH &&)",
        )
        run(
            c,
            "CREATE INDEX policy_search ON policies USING gin(to_tsvector('english',citation))",
        )
    else:
        run(
            c,
            """CREATE TRIGGER available BEFORE INSERT ON bookings WHEN EXISTS
            (SELECT 1 FROM bookings WHERE equipment=NEW.equipment AND starts<NEW.ends AND ends>NEW.starts)
            BEGIN SELECT RAISE(ABORT,'overlapping booking'); END""",
        )


EQUIPMENT = {"camera": "Camera kit", "tripod": "Tripod", "oscilloscope": "Oscilloscope"}


def publish(c, effective, training, approval, hours, equipment="camera"):
    version = run(c, "SELECT COALESCE(MAX(version),0)+1 FROM policies").scalar_one()
    name = run(c, "SELECT name FROM categories WHERE id=:id", id=equipment).scalar_one()
    citation = (
        f"{name} loans last up to {hours} hours. "
        + (
            f"{name} safety training must cover the full loan. "
            if training
            else "No training required. "
        )
        + ("Staff approval is required." if approval else "No staff approval required.")
    )
    run(
        c,
        "INSERT INTO policies VALUES (:v,:e,:t,:a,:h,:s,:unit)",
        unit=equipment,
        v=version,
        e=effective,
        t=training,
        a=approval,
        h=hours,
        s=citation,
    )
    return version


DEMO_ACCOUNTS = ("student", "student2", "staff")
DEMO_PASSWORDS = tuple(name + "-demo" for name in DEMO_ACCOUNTS)


def validate_password(password):
    if (
        not 12 <= len(password.strip()) <= 256
        or len(password) > 256
        or password in DEMO_PASSWORDS
    ):
        raise ValueError("Use a unique password of 12 to 256 characters.")


def reset_password(username, password):
    validate_password(password)
    salt = secrets.token_hex(16)
    with transaction(True) as c:
        changed = run(
            c,
            "UPDATE users SET salt=:s,password=:p WHERE id=:n",
            s=salt,
            p=digest(password, salt),
            n=username,
        )
        if changed.rowcount != 1:
            raise ValueError("Unknown account.")
        run(c, "DELETE FROM sessions WHERE owner=:n", n=username)


def seed(c):
    lock(c)
    for unit, hours, training, approval in [
        ("camera", 8, True, True),
        ("tripod", 24, False, False),
        ("oscilloscope", 2, True, True),
    ]:
        name = EQUIPMENT[unit]
        run(
            c,
            "INSERT INTO training_types VALUES (:id,:n) ON CONFLICT DO NOTHING",
            id=unit,
            n=name,
        )
        run(
            c,
            "INSERT INTO categories VALUES (:id,:n,:id) ON CONFLICT DO NOTHING",
            id=unit,
            n=name,
        )
        run(
            c,
            "INSERT INTO equipment_units(id,name,category) VALUES (:id,:n,:id) ON CONFLICT DO NOTHING",
            id=unit,
            n=name,
        )
        if not one(c, "SELECT version FROM policies WHERE equipment=:id", id=unit):
            publish(
                c, "2000-01-01T00:00:00.000000+00:00", training, approval, hours, unit
            )
    production = os.getenv("APP_ENV", "").lower() == "production"
    if production:
        for demo_name in DEMO_ACCOUNTS:
            existing = one(
                c, "SELECT salt,password FROM users WHERE id=:n", n=demo_name
            )
            if existing and any(
                secrets.compare_digest(
                    digest(default, existing["salt"]), existing["password"]
                )
                for default in DEMO_PASSWORDS
            ):
                raise RuntimeError(
                    f"Reset the stored demo credential with python db.py {demo_name} before production startup."
                )
        if one(c, "SELECT id FROM users WHERE role='staff'"):
            return
        name = os.getenv("LAB_STAFF_USER", "staff").lower()
        password = os.getenv("LAB_STAFF_PASSWORD", "")
        if not re.fullmatch(r"[a-z0-9_.]{3,30}", name):
            raise RuntimeError("Configure a valid LAB_STAFF_USER.")
        try:
            validate_password(password)
        except ValueError as exc:
            raise RuntimeError(
                "Configure a strong LAB_STAFF_PASSWORD before first production startup."
            ) from exc
        if one(c, "SELECT id FROM users WHERE id=:n", n=name):
            raise RuntimeError("Bootstrap staff username is already assigned.")
        accounts = [(name, "staff", password)]
    else:
        accounts = [
            (
                name,
                "staff" if name == "staff" else "student",
                os.getenv("LAB_" + name.upper() + "_PASSWORD", name + "-demo"),
            )
            for name in DEMO_ACCOUNTS
        ]
    for name, account_role, password in accounts:
        existing = one(c, "SELECT id FROM users WHERE id=:n", n=name)
        if not existing:
            salt = secrets.token_hex(16)
            run(
                c,
                "INSERT INTO users(id,role,salt,password) VALUES (:n,:r,:s,:p)",
                n=name,
                r=account_role,
                s=salt,
                p=digest(password, salt),
            )
            if account_role == "student":
                run(
                    c,
                    "INSERT INTO certifications VALUES (:n,'camera',:e)",
                    n=name,
                    e=stamp(now() + timedelta(days=365)),
                )


if __name__ == "__main__":
    import argparse
    from getpass import getpass

    parser = argparse.ArgumentParser(
        description="Reset a LabAccess password and revoke its sessions."
    )
    parser.add_argument("username")
    args = parser.parse_args()
    password = getpass("New password: ")
    if password != getpass("Repeat password: "):
        parser.error("Passwords differ.")
    try:
        reset_password(args.username, password)
    except ValueError as exc:
        parser.error(str(exc))
