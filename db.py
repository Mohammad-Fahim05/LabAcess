"""Shared transaction boundary, initial schema and synthetic fixtures."""

import hashlib
import os
import secrets
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import create_engine, event, text

ROOT = Path(__file__).resolve().parent
engine = create_engine(
    os.getenv("DATABASE_URL", "sqlite:///" + (ROOT / "labaccess.db").as_posix()),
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
    run(c, "SELECT id FROM equipment WHERE id='camera'" + (" FOR UPDATE" if PG else ""))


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
    citation = (
        f"{EQUIPMENT[equipment]} loans last up to {hours} hours. "
        + (
            f"{EQUIPMENT[equipment]} safety training must cover the full loan. "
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


def seed(c):
    run(
        c, "INSERT INTO equipment VALUES ('camera','Camera kit') ON CONFLICT DO NOTHING"
    )
    lock(c)
    if not one(c, "SELECT version FROM policies"):
        publish(c, "2000-01-01T00:00:00.000000+00:00", True, True, 8)
    for unit, hours, training, approval in [
        ("tripod", 24, False, False),
        ("oscilloscope", 2, True, True),
    ]:
        run(
            c,
            "INSERT INTO equipment VALUES (:id,:name) ON CONFLICT DO NOTHING",
            id=unit,
            name=EQUIPMENT[unit],
        )
        if not one(c, "SELECT version FROM policies WHERE equipment=:id", id=unit):
            publish(
                c, "2000-01-01T00:00:00.000000+00:00", training, approval, hours, unit
            )
    for name in ("student", "student2", "staff"):
        if not one(c, "SELECT id FROM users WHERE id=:n", n=name):
            salt = secrets.token_hex(16)
            password = os.environ.get(
                "LAB_" + name.upper() + "_PASSWORD", name + "-demo"
            )
            run(
                c,
                "INSERT INTO users VALUES (:n,:r,:s,:p)",
                n=name,
                r="staff" if name == "staff" else "student",
                s=salt,
                p=digest(password, salt),
            )
            if name != "staff":
                run(
                    c,
                    "INSERT INTO training VALUES (:n,:e)",
                    n=name,
                    e=stamp(now() + timedelta(days=365)),
                )
