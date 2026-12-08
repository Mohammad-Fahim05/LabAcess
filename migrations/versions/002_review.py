from alembic import op
from db import PG, run

revision = "002"
down_revision = "001"


def upgrade():
    conn = op.get_bind()
    run(conn, "ALTER TABLE requests ADD COLUMN source TEXT")
    run(
        conn,
        "CREATE TABLE review_checkpoints (req TEXT PRIMARY KEY REFERENCES requests(id), snapshot "
        + ("BYTEA" if PG else "BLOB")
        + " NOT NULL)",
    )
