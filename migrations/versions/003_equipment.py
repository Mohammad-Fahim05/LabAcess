from alembic import op
from db import run

revision = "003"
down_revision = "002"


def upgrade():
    c = op.get_bind()
    run(c, "ALTER TABLE policies ADD COLUMN equipment TEXT NOT NULL DEFAULT 'camera'")
    run(
        c,
        "CREATE TABLE equipment_training(owner TEXT REFERENCES users(id), equipment TEXT REFERENCES equipment(id), valid_until TEXT NOT NULL, PRIMARY KEY(owner,equipment))",
    )
