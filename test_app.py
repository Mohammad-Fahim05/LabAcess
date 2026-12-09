"""Integration suite. TEST_DATABASE_URL must point to a disposable database."""

import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ["DATABASE_URL"] = os.environ.get(
    "TEST_DATABASE_URL", "sqlite:///" + (Path(temp.name) / "test.db").as_posix()
)

if os.getenv("TEST_DATABASE_URL"):
    from sqlalchemy.engine import make_url

    if not (make_url(os.environ["TEST_DATABASE_URL"]).database or "").endswith("_test"):
        raise RuntimeError(
            "Use a dedicated PostgreSQL database with a name ending in _test."
        )

from fastapi.testclient import TestClient
from app import app
from db import engine, now, run, stamp, transaction


class DeskTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.host = TestClient(app)
        cls.host.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.host.__exit__(None, None, None)
        engine.dispose()

    def setUp(self):
        with transaction(True) as c:
            for table in (
                "closed_receipts",
                "mail_queue",
                "review_checkpoints",
                "audit",
                "bookings",
                "approvals",
                "requests",
                "sessions",
                "login_limits",
            ):
                run(c, "DELETE FROM " + table)
            run(c, "DELETE FROM users WHERE id IN ('new.learner','new.reviewer')")
            run(c, "DELETE FROM policies WHERE version>1")
            run(c, "DELETE FROM equipment_units WHERE id IN ('P-01','P-02')")
            run(c, "DELETE FROM categories WHERE id='av'")
            run(c, "DELETE FROM training_types WHERE id='projectors'")
            run(
                c,
                "UPDATE certifications SET valid_until=:t WHERE kind='camera'",
                t=stamp(now() + timedelta(days=365)),
            )
        self.a, self.b, self.staff = [
            self.login(n) for n in ("student", "student2", "staff")
        ]
        self.start = now() + timedelta(days=1)
        self.slot = {
            "start": stamp(self.start),
            "end": stamp(self.start + timedelta(hours=1)),
        }

    def login(self, n):
        c = TestClient(app)
        self.addCleanup(c.close)
        self.assertEqual(
            c.post("/login", json={"username": n, "password": n + "-demo"}).status_code,
            200,
        )
        return c

    def create(self, c, slot=None):
        r = c.post("/requests", json=slot or self.slot)
        self.assertEqual(r.status_code, 200, r.text)
        return "/requests/" + r.json()["id"]

    def vote(self, url, version=1, approve=True):
        r = self.staff.post(
            url + "/approval", json={"approve": approve, "version": version}
        )
        self.assertEqual(r.status_code, 200, r.text)

    def test_auth_validation_and_privacy(self):
        self.assertEqual(self.host.get("/requests").status_code, 401)
        self.assertEqual(self.a.post("/requests", json={}).status_code, 422)
        url = self.create(self.a)
        self.assertEqual(self.b.get(url).status_code, 404)
        self.assertEqual(
            self.a.post(
                url + "/approval", json={"approve": True, "version": 1}
            ).status_code,
            403,
        )
        self.a.post("/logout")
        self.assertEqual(self.a.get(url).status_code, 401)

    def test_replay_restart_and_audit(self):
        url = self.create(self.a)
        self.assertEqual(self.create(self.a), url)
        self.vote(url)
        with TestClient(app) as restarted:
            restarted.cookies.update(self.a.cookies)
            booked = restarted.post(url + "/confirm").json()
        self.assertEqual(booked["status"], "booked")
        self.assertEqual(
            self.a.post(url + "/confirm").json()["receipt"], booked["receipt"]
        )
        self.assertEqual(
            [a["action"] for a in booked["history"]],
            ["approval_required", "approved", "booked"],
        )
        with transaction() as c:
            self.assertEqual(run(c, "SELECT COUNT(*) FROM bookings").scalar(), 1)

    def test_lost_confirmation_response_after_commit(self):
        url = self.create(self.a)
        self.vote(url)

        async def drop_response(scope, receive, send):
            async def disconnect(message):
                if message["type"] == "http.response.start":
                    raise ConnectionResetError(
                        "connection lost before response delivery"
                    )
                await send(message)

            await app(scope, receive, disconnect)

        with TestClient(drop_response) as client:
            client.cookies.update(self.a.cookies)
            with self.assertRaises(ConnectionResetError):
                client.post(url + "/confirm")
        with transaction() as c:
            receipt = run(c, "SELECT receipt FROM bookings").scalar_one()
        self.assertEqual(self.a.post(url + "/confirm").json()["receipt"], receipt)
        with transaction() as c:
            self.assertEqual(run(c, "SELECT COUNT(*) FROM bookings").scalar_one(), 1)

    def test_changed_policy_and_training(self):
        url = self.create(self.a)
        self.vote(url)
        rules = {"effective": stamp(now()), "hours": 2}
        self.assertEqual(self.staff.post("/policies", json=rules).json()["version"], 2)
        result = self.a.post(url + "/confirm")
        self.assertEqual(
            (result.status_code, result.json()["status"]), (409, "approval_stale")
        )
        self.vote(url, 2)
        self.staff.put("/training/student", json={"valid_until": self.slot["start"]})
        self.assertEqual(
            self.a.post(url + "/confirm").json()["status"], "training_required"
        )
        self.staff.put("/training/student", json={"valid_until": self.slot["end"]})
        self.assertEqual(self.a.post(url + "/confirm").json()["status"], "booked")

    def test_competing_and_adjacent(self):
        urls = [self.create(c) for c in (self.a, self.b)]
        for url in urls:
            self.vote(url)
        with ThreadPoolExecutor(2) as workers:
            results = list(
                workers.map(
                    lambda p: p[0].post(p[1] + "/confirm").status_code,
                    zip((self.a, self.b), urls),
                )
            )
        self.assertEqual(sorted(results), [200, 409])
        self.assertFalse(
            self.a.get("/availability", params=self.slot).json()["available"]
        )
        adjacent = {
            "start": self.slot["end"],
            "end": stamp(self.start + timedelta(hours=2)),
        }
        url = self.create(self.a, adjacent)
        self.vote(url)
        self.assertEqual(self.a.post(url + "/confirm").status_code, 200)

    def test_rejection_and_unrelated_approval(self):
        first = self.create(self.a)
        second = self.create(self.b)
        self.vote(first)
        self.assertEqual(
            self.b.post(second + "/confirm").json()["status"], "approval_required"
        )
        self.vote(second, approve=False)
        self.assertEqual(self.b.post(second + "/confirm").status_code, 409)
        self.assertEqual(self.b.get(second).json()["status"], "rejected")

    def test_offline_assistant_and_model_timeout(self):
        def ask(msg):
            return self.a.post("/assistant", json={"message": msg}).json()

        self.assertIn("clarification", ask("a camera sometime"))
        self.assertEqual(
            ask("camera tomorrow from 10:00 to 12:00")["evidence"]["version"], 1
        )
        with (
            patch.dict(os.environ, {"LAB_MODEL": "demo"}),
            patch("urllib.request.urlopen", side_effect=TimeoutError),
        ):
            self.assertIn("unavailable", ask("camera")["clarification"])
        self.assertEqual(self.a.get("/requests").json(), [])

    def test_effective_dates_duration_and_open_policy(self):
        for day in (0, 7):
            self.staff.post(
                "/policies",
                json={
                    "effective": stamp(now() + timedelta(days=day)),
                    "training": False,
                    "approval": False,
                    "hours": 1,
                },
            )
        url = self.create(self.a)
        self.assertEqual(self.a.post(url + "/confirm").json()["version"], 2)
        slot = dict(self.slot, end=stamp(self.start + timedelta(hours=2)))
        self.assertEqual(
            self.a.get(self.create(self.a, slot)).json()["status"], "duration_exceeded"
        )

    def test_search_citation_and_abstention(self):
        for q in ("How long?", "certification", "permission", "camera kit"):
            result = self.a.get(
                "/policy-search", params={"start": self.slot["start"], "q": q}
            ).json()
            self.assertEqual(result["passages"][0]["version"], 1)
        result = self.a.get(
            "/policy-search",
            params={"start": self.slot["start"], "q": "Where is my locker?"},
        ).json()
        self.assertEqual(result["passages"], [])

    def test_publication_lock_orders_confirmation(self):
        from threading import Event
        from db import lock, publish

        url = self.create(self.a)
        self.vote(url)
        started = Event()

        def confirm():
            started.set()
            return self.a.post(url + "/confirm")

        with ThreadPoolExecutor(1) as pool:
            with transaction(True) as c:
                lock(c)
                publish(c, stamp(now()), True, True, 8)
                pending = pool.submit(confirm)
                self.assertTrue(started.wait(3))
                self.assertFalse(pending.done())
            self.assertEqual(
                pending.result(timeout=10).json()["status"], "approval_stale"
            )

    def test_db_unavailable(self):
        from sqlalchemy.exc import OperationalError

        with patch(
            "db.engine.connect",
            side_effect=OperationalError("connect", None, Exception("offline")),
        ):
            self.assertEqual(self.host.get("/readyz").status_code, 503)
            self.assertEqual(self.host.get("/healthz").status_code, 200)

    def test_equipment_availability_and_training_are_independent(self):
        from db import seed

        with transaction(True) as c:
            seed(c)
        camera = self.create(self.a)
        self.vote(camera)
        self.a.post(camera + "/confirm").raise_for_status()
        tripod = self.create(self.a, {**self.slot, "equipment": "tripod"})
        self.assertTrue(
            self.a.get(
                "/availability", params={**self.slot, "equipment": "tripod"}
            ).json()["available"]
        )
        self.assertEqual(self.a.post(tripod + "/confirm").json()["status"], "booked")
        scope = self.create(self.a, {**self.slot, "equipment": "oscilloscope"})
        self.assertEqual(self.a.get(scope).json()["status"], "training_required")
        self.staff.put(
            "/training/student",
            json={"equipment": "oscilloscope", "valid_until": self.slot["end"]},
        ).raise_for_status()
        self.assertEqual(
            self.a.post(scope + "/confirm").json()["status"], "approval_required"
        )
        result = self.a.post(
            "/assistant", json={"message": "tripod tomorrow from 10:00 to 11:00"}
        ).json()
        self.assertEqual(result["evidence"]["equipment"], "tripod")

    def test_policy_answers_cite_effective_clause(self):
        params = {"start": self.slot["start"], "q": "How long?"}
        answer = self.a.get("/policy-answer", params=params).json()
        self.assertEqual(answer["citations"][0]["section"], 1)
        self.assertIn("8 hours", answer["answer"])
        self.assertEqual(
            self.a.get(
                "/policy-answer", params={**params, "q": "locker location"}
            ).json()["citations"],
            [],
        )

    def test_login_limit_origin_and_production_credentials(self):
        from db import seed

        invalid = {"username": "student", "password": "incorrect"}
        for _ in range(5):
            self.assertEqual(self.host.post("/login", json=invalid).status_code, 401)
        self.assertEqual(self.host.post("/login", json=invalid).status_code, 429)
        self.assertEqual(
            self.a.post(
                "/logout", headers={"Origin": "https://another.example"}
            ).status_code,
            403,
        )
        self.assertEqual(self.a.get("/me").status_code, 200)
        with patch.dict(
            os.environ,
            {"APP_ENV": "production", "LAB_STUDENT_PASSWORD": "a long test credential"},
        ):
            with (
                self.assertRaisesRegex(RuntimeError, "stored demo credential"),
                transaction(True) as c,
            ):
                seed(c)

    def test_reset_revokes_sessions(self):
        from db import reset_password, one

        with transaction() as c:
            old = dict(one(c, "SELECT * FROM users WHERE id='student'"))
        try:
            reset_password("student", "long replacement credential")
            self.assertEqual(self.a.get("/me").status_code, 401)
            self.assertEqual(
                self.host.post(
                    "/login",
                    json={
                        "username": "student",
                        "password": "long replacement credential",
                    },
                ).status_code,
                200,
            )
        finally:
            with transaction(True) as c:
                run(
                    c,
                    "UPDATE users SET salt=:s,password=:p WHERE id='student'",
                    s=old["salt"],
                    p=old["password"],
                )

    def test_two_projectors_and_reapplication(self):
        def save(kind, fields):
            self.staff.post(
                "/manage/" + kind, json={"fields": fields}
            ).raise_for_status()

        save("training-type", {"id": "projectors", "name": "AV training"})
        save(
            "category",
            {
                "id": "av",
                "name": "Projector",
                "training_type": "projectors",
                "hours": "4",
                "training": "false",
                "approval": "true",
            },
        )
        for unit in ("P-01", "P-02"):
            save(
                "unit",
                {
                    "id": unit,
                    "name": "Projector",
                    "category": "av",
                    "lab": "Media",
                    "status": "available",
                },
            )
        first = self.create(self.a, {**self.slot, "equipment": "P-01"})
        version = self.a.get(first).json()["version"]
        self.vote(first, version, False)
        again = self.create(self.a, {**self.slot, "equipment": "P-01"})
        self.assertNotEqual(first, again)
        self.assertEqual(self.a.get(first).json()["status"], "rejected")
        other = self.create(self.a, {**self.slot, "equipment": "P-02"})
        conflict = self.create(self.b, {**self.slot, "equipment": "P-01"})
        for url in (again, other, conflict):
            self.vote(url, version)
        self.assertEqual(self.staff.post(again + "/confirm").status_code, 403)
        self.a.post(again + "/confirm").raise_for_status()
        self.a.post(other + "/confirm").raise_for_status()
        self.assertEqual(self.b.post(conflict + "/confirm").status_code, 409)
        self.a.post(again + "/loan/cancel").raise_for_status()
        self.b.post(conflict + "/confirm").raise_for_status()
        result = self.staff.post(
            "/manage/unit",
            json={
                "fields": {
                    "id": "P-01",
                    "name": "Projector",
                    "category": "av",
                    "lab": "Media",
                    "status": "damaged",
                }
            },
        ).json()
        self.assertIn(conflict.split("/")[-1], [r["id"] for r in result["affected"]])

    def test_csv_rollback_and_staff_permissions(self):
        data = {"csv_text": "id,name\nother,Other\nother,Duplicate\n"}
        self.assertEqual(
            self.a.post("/manage/training-type", json=data).status_code, 403
        )
        self.assertEqual(
            self.staff.post("/manage/training-type", json=data).status_code, 422
        )
        with transaction() as c:
            self.assertEqual(
                run(c, "SELECT COUNT(*) FROM training_types WHERE id='other'").scalar(),
                0,
            )

    def test_overdue_blocks_next_checkout_and_email_failure_is_retryable(self):
        from db import seed
        from notifications import process

        with transaction(True) as c:
            seed(c)
            run(
                c, "UPDATE users SET email='student@example.invalid' WHERE id='student'"
            )
        a = self.create(self.a)
        self.vote(a)
        self.a.post(a + "/confirm").raise_for_status()
        second_start = self.start + timedelta(hours=1)
        b = self.create(
            self.a,
            {
                "start": stamp(second_start),
                "end": stamp(second_start + timedelta(hours=1)),
            },
        )
        self.vote(b)
        self.a.post(b + "/confirm").raise_for_status()
        with transaction(True) as c:
            run(
                c,
                "UPDATE sessions SET expires=:t",
                t=stamp(second_start + timedelta(days=1)),
            )
        with patch("app.now", return_value=self.start):
            self.staff.post(a + "/loan/checkout").raise_for_status()
        with patch("app.now", return_value=second_start):
            self.assertTrue(self.staff.get(a).json()["overdue"])
            self.assertEqual(self.staff.post(b + "/loan/checkout").status_code, 409)
            self.staff.post(a + "/loan/return").raise_for_status()
            self.staff.post(b + "/loan/checkout").raise_for_status()
        with (
            patch("notifications.deliver", side_effect=OSError("SMTP offline")),
            self.assertLogs(level="ERROR"),
        ):
            self.assertGreater(process(), 0)
        self.assertIsNotNone(self.a.get(b).json()["receipt"])
        with patch("notifications.deliver") as send:
            self.assertEqual(process(), 0)
            self.assertGreater(send.call_count, 0)
            send.reset_mock()
            self.assertEqual(process(), 0)
            send.assert_not_called()

    def test_public_registration_creates_untrained_student_session(self):
        credentials = {"username": "new.learner", "password": "new learner test pass"}
        with TestClient(app) as client:
            self.assertEqual(
                client.post(
                    "/register", json={**credentials, "role": "staff"}
                ).status_code,
                422,
            )
            self.assertEqual(
                client.post("/register", json=credentials).status_code, 201
            )
            self.assertEqual(
                client.get("/me").json(), {"id": "new.learner", "role": "student"}
            )
            self.assertEqual(
                client.post("/register", json=credentials).status_code, 409
            )
            camera = self.create(client)
            self.assertEqual(client.get(camera).json()["status"], "training_required")
            tripod = self.create(client, {**self.slot, "equipment": "tripod"})
            client.post(tripod + "/confirm").raise_for_status()

    def test_staff_provisions_reviewer(self):
        payload = {
            "username": "new.reviewer",
            "password": "reviewer test password",
            "role": "staff",
        }
        self.assertEqual(self.a.post("/accounts", json=payload).status_code, 403)
        self.assertEqual(self.staff.post("/accounts", json=payload).status_code, 201)
        self.assertEqual(self.staff.post("/accounts", json=payload).status_code, 409)
        with TestClient(app) as c:
            self.assertEqual(c.post("/login", json=payload).json()["role"], "staff")
