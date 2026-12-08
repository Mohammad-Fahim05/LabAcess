import hashlib
import os
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi import Cookie, Depends, FastAPI, HTTPException, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy.exc import IntegrityError, OperationalError

from assistant import applicable, assistant, policy_answer, search
from db import (
    EQUIPMENT,
    ROOT,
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

Unit = Literal["camera", "tripod", "oscilloscope"]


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


@app.exception_handler(OperationalError)
async def unavailable(_, err):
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
def login(data: Login, response: Response):
    with transaction(True) as c:
        u = one(c, "SELECT * FROM users WHERE id=:n", n=data.username)
        if not u or not secrets.compare_digest(
            digest(data.password, u["salt"]), u["password"]
        ):
            raise HTTPException(401, "Invalid credentials.")
        token = secrets.token_urlsafe(32)
        run(c, "DELETE FROM sessions WHERE expires<=:e", e=stamp(now()))
        run(
            c,
            "INSERT INTO sessions VALUES (:t,:n,:e)",
            t=token_hash(token),
            n=u["id"],
            e=stamp(now() + timedelta(hours=8)),
        )
        response.set_cookie(
            "session",
            token,
            httponly=True,
            samesite="strict",
            max_age=28800,
            secure=os.getenv("APP_ENV") == "production",
        )
        return {"id": u["id"], "role": u["role"]}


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


def decision(c, r):
    p = applicable(c, r["starts"], r["equipment"])
    if not p:
        return "no_policy", None
    training = (
        one(c, "SELECT valid_until FROM training WHERE owner=:n", n=r["owner"])
        if r["equipment"] == "camera"
        else one(
            c,
            "SELECT valid_until FROM equipment_training WHERE owner=:n AND equipment=:eq",
            n=r["owner"],
            eq=r["equipment"],
        )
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
    r["receipt"] = run(c, "SELECT receipt FROM bookings WHERE req=:id", id=rid).scalar()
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
            "equipment": EQUIPMENT[equipment],
            "available": not booked,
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
        s, e = stamp(slot.start), stamp(slot.end)
        existing = one(
            c,
            "SELECT id FROM requests WHERE owner=:u AND equipment=:eq AND starts=:s AND ends=:e",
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
            r["status"] in ("booked", "rejected")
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
        return detail(c, rid, u)


@app.post("/requests/{rid}/confirm")
def confirm(rid: str, u=Depends(user)):
    with transaction(True) as c:
        lock(c)
        r = get_request(c, rid, u)
        if r["status"] == "booked":
            return detail(c, rid, u)
        if r["status"] == "rejected":
            raise HTTPException(409, "Staff rejected this request.")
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
        v = publish(
            c,
            stamp(rules.effective),
            rules.training,
            rules.approval,
            rules.hours,
            rules.equipment,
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
        if data.equipment == "camera":
            run(
                c,
                "UPDATE training SET valid_until=:e WHERE owner=:n",
                e=stamp(data.valid_until),
                n=student,
            )
        else:
            run(
                c,
                "INSERT INTO equipment_training VALUES (:n,:eq,:e) ON CONFLICT(owner,equipment) DO UPDATE SET valid_until=excluded.valid_until",
                n=student,
                eq=data.equipment,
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
