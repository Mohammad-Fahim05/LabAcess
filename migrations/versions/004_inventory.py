"""Preserve equipment IDs used by receipts and split physical units from categories."""

from alembic import op
from db import run

revision = "004"
down_revision = "003a"


def upgrade():
    c = op.get_bind()
    for sql in (
        "CREATE TABLE training_types(id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE)",
        "CREATE TABLE categories(id TEXT PRIMARY KEY,name TEXT NOT NULL UNIQUE, training_type TEXT REFERENCES training_types(id))",
        "INSERT INTO training_types SELECT id,name FROM equipment",
        "INSERT INTO categories SELECT id,name,id FROM equipment",
        "ALTER TABLE equipment RENAME TO equipment_units",
        "ALTER TABLE equipment_units ADD COLUMN category TEXT REFERENCES categories(id)",
        "ALTER TABLE equipment_units ADD COLUMN lab TEXT NOT NULL DEFAULT 'Campus lab'",
        "ALTER TABLE equipment_units ADD COLUMN status TEXT NOT NULL DEFAULT 'available'",
        "UPDATE equipment_units SET category=id",
        "CREATE TABLE certifications(owner TEXT REFERENCES users(id), kind TEXT REFERENCES training_types(id), valid_until TEXT NOT NULL, PRIMARY KEY(owner,kind))",
        "INSERT INTO certifications SELECT owner,'camera',valid_until FROM training",
        "INSERT INTO certifications SELECT owner,equipment,valid_until FROM equipment_training WHERE equipment<>'camera'",
        "DROP TABLE training",
        "DROP TABLE equipment_training",
        "CREATE TABLE desk_lock(id INTEGER PRIMARY KEY)",
        "INSERT INTO desk_lock VALUES (1)",
    ):
        run(c, sql)
