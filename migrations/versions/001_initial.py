from alembic import op
from db import schema

revision = "001"
down_revision = None


def upgrade():
    schema(op.get_bind())
