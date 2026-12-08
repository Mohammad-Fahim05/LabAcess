"""Allow another application after a terminal decision; retain the earlier request."""

from alembic import op
from sqlalchemy import inspect
from db import PG, run

revision = "005"
down_revision = "004"


def upgrade():
    c = op.get_bind()
    if PG:
        constraint = next(
            x
            for x in inspect(c).get_unique_constraints("requests")
            if set(x["column_names"]) == {"owner", "equipment", "starts", "ends"}
        )
        op.drop_constraint(constraint["name"], "requests", type_="unique")
    else:
        # Keep foreign keys enabled. Save dependent rows during the table rebuild.
        children = ("bookings", "audit", "approvals", "review_checkpoints")
        for name in children:
            run(c, f"CREATE TEMP TABLE saved_{name} AS SELECT * FROM {name}")
            run(c, f"DELETE FROM {name}")
        with op.batch_alter_table(
            "requests",
            recreate="always",
            naming_convention={"uq": "uq_%(table_name)s_%(column_0_name)s"},
        ) as batch:
            batch.drop_constraint("uq_requests_owner", type_="unique")
        for name in children:
            run(c, f"INSERT INTO {name} SELECT * FROM saved_{name}")
            run(c, f"DROP TABLE saved_{name}")
    run(
        c,
        "CREATE UNIQUE INDEX active_application ON requests(owner,equipment,starts,ends) WHERE status NOT IN ('rejected','cancelled')",
    )
    run(
        c,
        "CREATE TABLE closed_receipts(req TEXT PRIMARY KEY REFERENCES requests(id), receipt TEXT UNIQUE NOT NULL)",
    )
    run(c, "ALTER TABLE users ADD COLUMN email TEXT")
    run(
        c,
        "CREATE TABLE mail_queue(id TEXT PRIMARY KEY, recipient TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL, sent TEXT)",
    )
