import hashlib
import logging
import os
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi import Cookie, Depends, FastAPI, HTTPException, Response
from starlette.requests import Request as HTTPRequest
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy.exc import IntegrityError, OperationalError

from assistant import applicable, assistant, policy_answer, search
from db import (
    ROOT,
    PG,
    digest,
    lock,
    now,
    one,
    publish,
    run,
    seed,
    stamp,
    transaction,
)
from policy import Approval, Policy, Request, evaluate
from workflow import checkpoint_review

Unit = str


def micros(value):
    """Microseconds since 1970, used by the overlap constraint."""
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (datetime.fromisoformat(value) - epoch) // timedelta(microseconds=1)


@asynccontextmanager
async def lifespan(_):
    command.upgrade(Config(str(ROOT / "alembic.ini")), "head")
    with transaction(True) as c:
        seed(c)
    yield


app = FastAPI(title="LabAccess", lifespan=lifespan)


@app.middleware("http")
async def check_browser_origin(request, call_next):
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        origin = request.headers.get("origin")
        expected = os.getenv("PUBLIC_ORIGIN") or (
            "https://" + os.environ["RENDER_EXTERNAL_HOSTNAME"]
            if os.getenv("RENDER_EXTERNAL_HOSTNAME")
            else str(request.base_url).rstrip("/")
        )
        if (origin and origin != expected) or request.headers.get(
            "sec-fetch-site"
        ) == "cross-site":
            return JSONResponse(
                {"detail": "Cross-site request denied."}, status_code=403
            )
    return await call_next(request)


@app.exception_handler(OperationalError)
async def unavailable(_, err):
    logging.getLogger("labaccess").error(
        "Database operation failed (%s)", type(err.orig).__name__
    )
    return JSONResponse(
        {"detail": "Database unavailable. Retry shortly."}, status_code=503
    )


class Login(BaseModel):
    username: str
    password: str = Field(max_length=256)


class Slot(BaseModel):
    equipment: Unit = "camera"
    start: AwareDatetime
    end: AwareDatetime
    source: str | None = Field(default=None, max_length=500)


class Vote(BaseModel):
    approve: bool
    version: int


class Rules(BaseModel):
    equipment: Unit = "camera"
    effective: AwareDatetime
    training: bool = True
    approval: bool = True
    hours: int = Field(ge=1, le=168)


class Training(BaseModel):
    equipment: Unit = "camera"
    valid_until: AwareDatetime


class Message(BaseModel):
    message: str = Field(min_length=1, max_length=500)


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def user(session: str = Cookie(default="")):
    with transaction() as c:
        u = one(
            c,
            "SELECT u.id,u.role FROM sessions s JOIN users u ON u.id=s.owner WHERE token=:t AND expires>:e",
            t=token_hash(session),
            e=stamp(now()),
        )
        if not u:
            raise HTTPException(401, "Please sign in.")
        return dict(u)


def role(u, required):
    if u["role"] != required:
        raise HTTPException(403, "This action requires the " + required + " role.")


@app.post("/login")
def login(data: Login, response: Response, request: HTTPRequest):
    with transaction(True) as c:
        instant = now()
        expires = stamp(instant + timedelta(minutes=15))
        run(c, "DELETE FROM login_limits WHERE expires<=:t", t=stamp(instant))
        peer = request.client.host if request.client else "unknown"
        buckets = [
            (token_hash("ip:" + peer), 30),
            (token_hash("user:" + data.username), 5),
        ]
        for bucket, limit in buckets:
            # The upsert serializes concurrent attempts for this key on PostgreSQL.
            count = run(
                c,
                """INSERT INTO login_limits VALUES (:b,0,:e)
                ON CONFLICT(bucket) DO UPDATE SET bucket=excluded.bucket
                RETURNING failures""",
                b=bucket,
                e=expires,
            ).scalar_one()
            if count >= limit:
                return JSONResponse(
                    {"detail": "Too many sign-in attempts. Try again later."},
                    status_code=429,
                    headers={"Retry-After": "900"},
                )
        u = one(
            c,
            "SELECT * FROM users WHERE id=:n" + (" FOR UPDATE" if PG else ""),
            n=data.username,
        )
        actual = digest(data.password, u["salt"] if u else "00" * 16)
        if not u or not secrets.compare_digest(actual, u["password"]):
            for bucket, _ in buckets:
                run(
                    c,
                    "UPDATE login_limits SET failures=failures+1 WHERE bucket=:b",
                    b=bucket,
                )
            return JSONResponse({"detail": "Invalid credentials."}, status_code=401)
        run(c, "DELETE FROM login_limits WHERE bucket=:b", b=buckets[1][0])
        return open_session(c, response, u["id"], u["role"])


def open_session(c, response, username, account_role):
    token = secrets.token_urlsafe(32)
    run(c, "DELETE FROM sessions WHERE expires<=:e", e=stamp(now()))
    run(
        c,
        "INSERT INTO sessions VALUES (:t,:n,:e)",
        t=token_hash(token),
        n=username,
        e=stamp(now() + timedelta(hours=8)),
    )
    response.set_cookie(
        "session",
        token,
        httponly=True,
        samesite="strict",
        max_age=28800,
        secure=os.getenv("APP_ENV", "").lower() == "production",
    )
    return {"id": username, "role": account_role}


class Account(BaseModel, extra="forbid"):
    username: str = Field(pattern=r"^[a-z0-9_.]{3,30}$")
    password: str = Field(min_length=12, max_length=256)


class StaffCreatedAccount(Account):
    role: Literal["student", "staff"] = "student"


def insert_account(c, data, account_role):
    from db import validate_password

    try:
        validate_password(data.password)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    salt = secrets.token_hex(16)
    created = run(
        c,
        "INSERT INTO users(id,role,salt,password) VALUES (:n,:r,:s,:p) ON CONFLICT(id) DO NOTHING",
        n=data.username,
        r=account_role,
        s=salt,
        p=digest(data.password, salt),
    )
    if not created.rowcount:
        raise HTTPException(409, "That username is taken.")


@app.post("/register", status_code=201)
def register(data: Account, response: Response):
    with transaction(True) as c:
        insert_account(c, data, "student")
        return open_session(c, response, data.username, "student")


@app.post("/accounts", status_code=201)
def create_account(data: StaffCreatedAccount, u=Depends(user)):
    role(u, "staff")
    with transaction(True) as c:
        insert_account(c, data, data.role)
    return {"id": data.username, "role": data.role}


@app.post("/logout")
def logout(response: Response, session: str = Cookie(default="")):
    with transaction(True) as c:
        run(c, "DELETE FROM sessions WHERE token=:t", t=token_hash(session))
    response.delete_cookie("session")
    return {"signed_out": True}


@app.get("/me")
def me(u=Depends(user)):
    return u


@app.get("/")
def home():
    return FileResponse(ROOT / "index.html")


@app.get("/campus-lab.webp", include_in_schema=False)
def campus_photo():
    return FileResponse(ROOT / "campus-lab.webp", media_type="image/webp")


@app.get("/healthz")
def health():
    return {"ok": True}


@app.get("/readyz")
def ready():
    with transaction() as c:
        return {
            "database": run(c, "SELECT version_num FROM alembic_version").scalar_one()
        }


def get_request(c, rid, u):
    r = one(c, "SELECT * FROM requests WHERE id=:id", id=rid)
    if not r or (u["role"] != "staff" and u["id"] != r["owner"]):
        raise HTTPException(404, "Request not found.")
    return r


def require_unit(c, unit):
    row = one(
        c,
        "SELECT u.*,k.training_type FROM equipment_units u JOIN categories k ON k.id=u.category WHERE u.id=:id",
        id=unit,
    )
    if not row:
        raise HTTPException(404, "Unknown asset tag.")
    return row


@app.get("/inventory")
def inventory(u=Depends(user)):
    with transaction() as c:
        return (
            run(
                c,
                "SELECT u.*,k.name AS category_name,k.training_type FROM equipment_units u JOIN categories k ON k.id=u.category ORDER BY k.name,u.id",
            )
            .mappings()
            .all()
        )


def decision(c, r):
    p = applicable(c, r["starts"], r["equipment"])
    if not p:
        return "no_policy", None
    unit = require_unit(c, r["equipment"])
    if unit["status"] != "available":
        return "unit_unavailable", p
    training = one(
        c,
        "SELECT valid_until FROM certifications WHERE owner=:n AND kind=:kind",
        n=r["owner"],
        kind=unit["training_type"],
    )
    a = one(
        c,
        "SELECT version FROM approvals WHERE req=:id AND decision='approved' ORDER BY version DESC LIMIT 1",
        id=r["id"],
    )
    start, end = map(datetime.fromisoformat, (r["starts"], r["ends"]))
    if end - start > timedelta(hours=p["hours"]):
        return "duration_exceeded", p
    result = evaluate(
        Request(r["id"], start, end),
        Policy(str(p["version"]), p["training"], p["approval"]),
        now=now(),
        training_valid_until=datetime.fromisoformat(training["valid_until"])
        if training
        else None,
        approval=Approval(r["id"], str(a["version"])) if a else None,
    )
    return result.value, p


def transition(c, rid, u, status, version):
    if status in ("approval_required", "approval_stale"):
        checkpoint_review(c, rid, version)
    run(
        c,
        "UPDATE requests SET status=:s,version=:v WHERE id=:id",
        s=status,
        v=version,
        id=rid,
    )
    run(
        c,
        "INSERT INTO audit VALUES (:a,:id,:u,:s,:v,:t)",
        a=str(uuid4()),
        id=rid,
        u=u["id"],
        s=status,
        v=version,
        t=stamp(now()),
    )


def detail(c, rid, u):
    r = dict(get_request(c, rid, u))
    r["policy"] = one(c, "SELECT * FROM policies WHERE version=:v", v=r["version"])
    r["overdue"] = r["status"] == "checked_out" and r["ends"] <= stamp(now())
    r["receipt"] = run(
        c,
        "SELECT receipt FROM bookings WHERE req=:id UNION ALL SELECT receipt FROM closed_receipts WHERE req=:id",
        id=rid,
    ).scalar()
    r["history"] = (
        run(
            c,
            "SELECT actor,action,version,at FROM audit WHERE req=:id ORDER BY at,id",
            id=rid,
        )
        .mappings()
        .all()
    )
    return r


@app.get("/availability")
def availability(
    start: AwareDatetime,
    end: AwareDatetime,
    equipment: Unit = "camera",
    u=Depends(user),
):
    if end <= start:
        raise HTTPException(422, "End must follow start.")
    with transaction() as c:
        unit = require_unit(c, equipment)
        booked = (
            run(
                c,
                "SELECT starts,ends FROM bookings WHERE equipment=:eq AND starts<:e AND ends>:s ORDER BY starts",
                eq=equipment,
                s=stamp(start),
                e=stamp(end),
            )
            .mappings()
            .all()
        )
        return {
            "equipment": unit["name"],
            "available": not booked and unit["status"] == "available",
            "booked": booked,
        }


@app.post("/assistant")
def draft(m: Message, u=Depends(user)):
    return assistant.invoke({"message": m.message})


@app.post("/requests")
def create(slot: Slot, u=Depends(user)):
    role(u, "student")
    with transaction(True) as c:
        lock(c)
        require_unit(c, slot.equipment)
        s, e = stamp(slot.start), stamp(slot.end)
        existing = one(
            c,
            "SELECT id FROM requests WHERE owner=:u AND equipment=:eq AND starts=:s AND ends=:e AND status NOT IN ('rejected','cancelled')",
            eq=slot.equipment,
            u=u["id"],
            s=s,
            e=e,
        )
        if existing:
            return detail(c, existing["id"], u)
        rid = str(uuid4())
        run(
            c,
            "INSERT INTO requests (id,owner,equipment,starts,ends,status,version) VALUES (:id,:u,:eq,:s,:e,'new',NULL)",
            id=rid,
            eq=slot.equipment,
            u=u["id"],
            s=s,
            e=e,
        )
        run(c, "UPDATE requests SET source=:s WHERE id=:id", s=slot.source, id=rid)
        status, p = decision(c, get_request(c, rid, u))
        transition(c, rid, u, status, p["version"] if p else None)
        return detail(c, rid, u)


@app.get("/requests")
def requests(u=Depends(user)):
    with transaction() as c:
        ids = (
            run(
                c,
                "SELECT id FROM requests WHERE owner=:u OR :staff ORDER BY starts DESC",
                u=u["id"],
                staff=u["role"] == "staff",
            )
            .scalars()
            .all()
        )
        return [detail(c, i, u) for i in ids]


@app.get("/requests/{rid}")
def read(rid: str, u=Depends(user)):
    with transaction() as c:
        return detail(c, rid, u)


@app.post("/requests/{rid}/approval")
def approve(rid: str, vote: Vote, u=Depends(user)):
    role(u, "staff")
    with transaction(True) as c:
        lock(c)
        r = get_request(c, rid, u)
        status, p = decision(c, r)
        if (
            r["status"]
            in ("booked", "checked_out", "returned", "cancelled", "rejected")
            or not p
            or p["version"] != vote.version
            or status not in ("approval_required", "approval_stale")
        ):
            raise HTTPException(
                409, "Review the current policy and request before deciding."
            )
        result = "approved" if vote.approve else "rejected"
        checkpoint_review(c, rid, vote.version, result)
        run(
            c,
            "INSERT INTO approvals VALUES (:a,:id,:u,:v,:s,:t)",
            a=str(uuid4()),
            id=rid,
            u=u["id"],
            v=vote.version,
            s=result,
            t=stamp(now()),
        )
        transition(c, rid, u, result, vote.version)
        enqueue_mail(c, r, result)
        return detail(c, rid, u)


@app.post("/requests/{rid}/confirm")
def confirm(rid: str, u=Depends(user)):
    role(u, "student")
    with transaction(True) as c:
        lock(c)
        r = get_request(c, rid, u)
        if r["status"] in ("booked", "checked_out", "returned"):
            return detail(c, rid, u)
        if r["status"] in ("rejected", "cancelled"):
            raise HTTPException(409, "This request is closed.")
        status, p = decision(c, r)
        if status == "ready_to_book":
            try:
                with c.begin_nested():
                    run(
                        c,
                        "INSERT INTO bookings VALUES (:receipt,:id,:eq,:s,:e,:v,:lo,:hi)",
                        receipt=str(uuid4()),
                        eq=r["equipment"],
                        id=rid,
                        s=r["starts"],
                        e=r["ends"],
                        v=p["version"],
                        lo=micros(r["starts"]),
                        hi=micros(r["ends"]),
                    )
                status = "booked"
            except IntegrityError as exc:
                if (
                    "overlapping booking" not in str(exc.orig)
                    and getattr(exc.orig, "sqlstate", None) != "23P01"
                ):
                    raise
                status = "slot_taken"
        transition(c, rid, u, status, p["version"] if p else None)
        result = detail(c, rid, u)
    if status != "booked":
        return JSONResponse(jsonable_encoder(result), status_code=409)
    return result


@app.post("/policies")
def new_policy(rules: Rules, u=Depends(user)):
    role(u, "staff")
    with transaction(True) as c:
        lock(c)
        category = require_unit(c, rules.equipment)["category"]
        v = publish(
            c,
            stamp(rules.effective),
            rules.training,
            rules.approval,
            rules.hours,
            category,
        )
        run(
            c,
            "INSERT INTO audit VALUES (:id,NULL,:u,'published',:v,:t)",
            id=str(uuid4()),
            u=u["id"],
            v=v,
            t=stamp(now()),
        )
        return {"version": v}


@app.put("/training/{student}")
def train(student: str, data: Training, u=Depends(user)):
    role(u, "staff")
    with transaction(True) as c:
        lock(c)
        if not one(c, "SELECT id FROM users WHERE role='student' AND id=:n", n=student):
            raise HTTPException(404, "Unknown student.")
        kind = require_unit(c, data.equipment)["training_type"]
        run(
            c,
            "INSERT INTO certifications VALUES (:n,:kind,:e) ON CONFLICT(owner,kind) DO UPDATE SET valid_until=excluded.valid_until",
            n=student,
            kind=kind,
            e=stamp(data.valid_until),
        )
        run(
            c,
            "INSERT INTO audit VALUES (:id,NULL,:u,:a,NULL,:t)",
            id=str(uuid4()),
            u=u["id"],
            a=data.equipment
            + " training "
            + student
            + " until "
            + stamp(data.valid_until),
            t=stamp(now()),
        )
        return {"updated": student}


@app.get("/policy-search")
def search_policy(
    q: str, start: AwareDatetime, equipment: Unit = "camera", u=Depends(user)
):
    with transaction() as c:
        return search(c, q, stamp(start), equipment)


@app.get("/policy-answer")
def answer_policy(
    q: str, start: AwareDatetime, equipment: Unit = "camera", u=Depends(user)
):
    if not q.strip() or len(q) > 500:
        raise HTTPException(422, "Enter a policy question of up to 500 characters.")
    with transaction() as c:
        return policy_answer(c, q, stamp(start), equipment)


def enqueue_mail(c, r, event):
    email = run(c, "SELECT email FROM users WHERE id=:n", n=r["owner"]).scalar()
    if email:
        run(
            c,
            "INSERT INTO mail_queue VALUES (:id,:to,:subject,:body,NULL) ON CONFLICT DO NOTHING",
            id=f"{r['id']}:{event}:{r['version']}",
            to=email,
            subject=f"LabAccess: {event}",
            body=f"{r['equipment']} | {r['starts']} to {r['ends']}. Request {r['id']}: {event}.",
        )


@app.post("/requests/{rid}/loan/{action}")
def loan(rid: str, action: Literal["cancel", "checkout", "return"], u=Depends(user)):
    if action != "cancel":
        role(u, "staff")
    with transaction(True) as c:
        lock(c)
        r = get_request(c, rid, u)
        status = r["status"]
        if action == "cancel":
            if status in ("checked_out", "returned", "rejected", "cancelled"):
                raise HTTPException(409, "Request already closed or checked out.")
            run(
                c,
                "INSERT INTO closed_receipts SELECT req,receipt FROM bookings WHERE req=:id",
                id=rid,
            )
            run(c, "DELETE FROM bookings WHERE req=:id", id=rid)
            target = "cancelled"
        elif action == "checkout":
            if status != "booked" or not r["starts"] <= stamp(now()) < r["ends"]:
                raise HTTPException(
                    409, "Checkout requires a confirmed booking in its pickup window."
                )
            if require_unit(c, r["equipment"])["status"] != "available" or one(
                c,
                "SELECT id FROM requests WHERE equipment=:eq AND status='checked_out'",
                eq=r["equipment"],
            ):
                raise HTTPException(409, "Unit is blocked or has an outstanding loan.")
            target = "checked_out"
        else:
            if status != "checked_out":
                raise HTTPException(409, "Only checked-out items can be returned.")
            target = "returned"
        transition(c, rid, u, target, r["version"])
        return detail(c, rid, u)


class ManagementInput(BaseModel):
    fields: dict[str, str] = Field(default_factory=dict)
    csv_text: str = Field(default="", max_length=200000)


@app.post("/manage/{kind}")
def manage(
    kind: Literal["category", "unit", "student", "certification", "training-type"],
    data: ManagementInput,
    u=Depends(user),
):
    import csv
    import io
    from db import validate_password

    role(u, "staff")
    affected = []
    try:
        rows = (
            csv.DictReader(io.StringIO(data.csv_text), strict=True)
            if data.csv_text
            else [data.fields]
        )
        count = 0
        with transaction(True) as c:
            lock(c)
            for count, row in enumerate(rows, 1):

                def field(key):
                    value = row.get(key, "")
                    if not value or not value.strip() or len(value) > 256:
                        raise ValueError(f"Row {count}: check {key}.")
                    return value.strip()

                key = field("id")
                if kind == "training-type":
                    run(
                        c,
                        "INSERT INTO training_types VALUES (:id,:n)",
                        id=key,
                        n=field("name"),
                    )
                elif kind == "category":
                    kind_id = field("training_type")
                    hours = int(field("hours"))
                    if not 1 <= hours <= 168:
                        raise ValueError("Hours must be between 1 and 168.")

                    def flag(key):
                        value = field(key).lower()
                        if value not in ("true", "false"):
                            raise ValueError(f"{key} must be true or false.")
                        return value == "true"

                    run(
                        c,
                        "INSERT INTO categories VALUES (:id,:n,:k)",
                        id=key,
                        n=field("name"),
                        k=kind_id,
                    )
                    publish(
                        c, stamp(now()), flag("training"), flag("approval"), hours, key
                    )
                elif kind == "unit":
                    status = field("status")
                    if status not in ("available", "maintenance", "damaged", "retired"):
                        raise ValueError("Invalid unit status.")
                    category = field("category")
                    existing = one(
                        c, "SELECT category FROM equipment_units WHERE id=:id", id=key
                    )
                    if existing and existing["category"] != category:
                        raise ValueError(
                            "An existing asset tag must keep its category."
                        )
                    run(
                        c,
                        """INSERT INTO equipment_units(id,name,category,lab,status) VALUES (:id,:n,:cat,:lab,:s)
                      ON CONFLICT(id) DO UPDATE SET name=excluded.name,lab=excluded.lab,status=excluded.status""",
                        id=key,
                        n=field("name"),
                        cat=category,
                        lab=field("lab"),
                        s=status,
                    )
                    if status != "available":
                        affected.extend(
                            run(
                                c,
                                "SELECT id,owner,starts,ends FROM requests WHERE equipment=:id AND ends>:t AND status IN ('booked','approved','checked_out')",
                                id=key,
                                t=stamp(now()),
                            )
                            .mappings()
                            .all()
                        )
                elif kind == "student":
                    email = field("email")
                    if "@" not in email or any(x in email for x in ("\r", "\n", ",")):
                        raise ValueError("Enter one email address.")
                    if one(
                        c,
                        "SELECT id FROM users WHERE id=:id AND role='student'",
                        id=key,
                    ):
                        run(
                            c, "UPDATE users SET email=:e WHERE id=:id", e=email, id=key
                        )
                    else:
                        password = field("password")
                        validate_password(password)
                        salt = secrets.token_hex(16)
                        run(
                            c,
                            "INSERT INTO users(id,role,salt,password,email) VALUES (:id,'student',:s,:p,:e)",
                            id=key,
                            s=salt,
                            p=digest(password, salt),
                            e=email,
                        )
                else:
                    if not one(
                        c,
                        "SELECT id FROM users WHERE id=:id AND role='student'",
                        id=key,
                    ):
                        raise ValueError("Unknown student.")
                    expires = datetime.fromisoformat(field("valid_until"))
                    if expires.utcoffset() is None:
                        raise ValueError("Include the timezone in valid_until.")
                    run(
                        c,
                        "INSERT INTO certifications VALUES (:id,:kind,:e) ON CONFLICT(owner,kind) DO UPDATE SET valid_until=excluded.valid_until",
                        id=key,
                        kind=field("training_type"),
                        e=stamp(expires),
                    )
                run(
                    c,
                    "INSERT INTO audit VALUES (:id,NULL,:u,:a,NULL,:t)",
                    id=str(uuid4()),
                    u=u["id"],
                    a=f"Managed {kind} {key}",
                    t=stamp(now()),
                )
            if not count:
                raise ValueError("Provide at least one data row.")
    except (ValueError, csv.Error, IntegrityError) as exc:
        raise HTTPException(
            422,
            str(exc)
            if not isinstance(exc, IntegrityError)
            else f"Row {count}: duplicate identifier or unknown reference.",
        ) from exc
    return {"saved": count, "affected": affected}


@app.get("/manage/{kind}")
def management_records(
    kind: Literal["category", "unit", "student", "certification", "training-type"],
    u=Depends(user),
):
    role(u, "staff")
    queries = {
        "unit": "SELECT id,name,category,lab,status FROM equipment_units ORDER BY id",
        "category": "SELECT id,name,training_type FROM categories ORDER BY name",
        "training-type": "SELECT id,name FROM training_types ORDER BY name",
        "student": "SELECT id,email FROM users WHERE role='student' ORDER BY id",
        "certification": "SELECT owner AS id,kind AS training_type,valid_until FROM certifications ORDER BY owner,kind",
    }
    with transaction() as c:
        return run(c, queries[kind]).mappings().all()
