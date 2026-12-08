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
                "review_checkpoints",
                "audit",
                "bookings",
                "approvals",
                "requests",
                "sessions",
            ):
                run(c, "DELETE FROM " + table)
            run(c, "DELETE FROM policies WHERE version>1")
            run(
                c,
                "UPDATE training SET valid_until=:t",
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
