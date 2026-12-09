"""Verify a populated v1 database upgrades without losing its receipt or training."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class UpgradeTests(unittest.TestCase):
    def test_existing_receipt_and_training(self):
        with tempfile.TemporaryDirectory() as folder:
            env = {
                **os.environ,
                "DATABASE_URL": "sqlite:///" + (Path(folder) / "old.db").as_posix(),
            }
            program = """
from alembic import command
from alembic.config import Config
from db import transaction,run,one,engine
cfg=Config('alembic.ini')
command.upgrade(cfg,'003')
with transaction(True) as c:
    for statement in [
        "INSERT INTO equipment VALUES ('camera','Camera kit')",
        "INSERT INTO users VALUES ('old','student','00','old-hash')",
        "INSERT INTO training VALUES ('old','2030-01-02')",
        "INSERT INTO policies VALUES (1,'2020',1,1,8,'Camera rules','camera')",
        "INSERT INTO requests VALUES ('R','old','camera','2028','2029','booked',1,NULL)",
        "INSERT INTO bookings VALUES ('receipt-1','R','camera','2028','2029',1,1,2)",
        "INSERT INTO audit VALUES ('a','R','old','booked',1,'2027')"]:
        run(c,statement)
command.upgrade(cfg,'head')
with transaction() as c:
    assert one(c,"SELECT * FROM bookings WHERE req='R'")['receipt']=='receipt-1'
    assert one(c,"SELECT * FROM certifications WHERE owner='old'")['kind']=='camera'
    assert one(c,"SELECT * FROM audit WHERE req='R'")['action']=='booked'
    assert not run(c,"PRAGMA foreign_key_check").all()
engine.dispose()
"""
            subprocess.run([sys.executable, "-c", program], env=env, check=True)

    def test_fresh_production_bootstrap(self):
        with tempfile.TemporaryDirectory() as folder:
            env = {
                **os.environ,
                "DATABASE_URL": "sqlite:///"
                + (Path(folder) / "production.db").as_posix(),
                "APP_ENV": "production",
                "LAB_STAFF_USER": "lab.admin",
                "LAB_STAFF_PASSWORD": "",
            }
            program = """
from app import app
from fastapi.testclient import TestClient
from db import transaction,run
import os
try:
    with TestClient(app): pass
except RuntimeError as err:
    assert 'LAB_STAFF_PASSWORD' in str(err)
else: raise AssertionError('Missing production credential accepted')
os.environ['LAB_STAFF_PASSWORD']='production test credential'
with TestClient(app,base_url='https://testserver') as c:
    with transaction() as conn:
        assert run(conn,'SELECT id,role FROM users').all()==[('lab.admin','staff')]
    assert c.post('/login',json={'username':'lab.admin','password':os.environ['LAB_STAFF_PASSWORD']}).status_code==200
    assert c.get('/me').json()['role']=='staff'
    assert 'student-demo' not in c.get('/').text
"""
            subprocess.run([sys.executable, "-c", program], env=env, check=True)
