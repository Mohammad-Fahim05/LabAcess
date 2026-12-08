from alembic import op
from db import run

revision = "003a"
down_revision = "003"


def upgrade():
    run(
        op.get_bind(),
        """CREATE TABLE login_limits (
        bucket TEXT PRIMARY KEY, failures INTEGER NOT NULL, expires TEXT NOT NULL)""",
    )
