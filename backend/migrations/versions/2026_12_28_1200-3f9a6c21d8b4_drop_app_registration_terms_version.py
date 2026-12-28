"""drop app_registration terms_version

Revision ID: 3f9a6c21d8b4
Revises: bc7919069555

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3f9a6c21d8b4"
down_revision: Union[str, None] = "bc7919069555"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_column("app_registration", "terms_version")


def downgrade() -> None:
    # "2026-10" is the only version any release ever stored.
    op.add_column(
        "app_registration",
        sa.Column("terms_version", sa.String(length=50), nullable=False, server_default="2026-10"),
    )
    op.alter_column("app_registration", "terms_version", server_default=None)
