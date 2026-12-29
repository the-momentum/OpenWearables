"""drop app_registration terms_version

Revision ID: 3f9a6c21d8b4
Revises: d3a81f5c7e24

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3f9a6c21d8b4"
down_revision: Union[str, None] = "d3a81f5c7e24"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_column("app_registration", "terms_version")


def downgrade() -> None:
    # Nullable: the dropped values are gone, and a made-up version would pass for what was accepted.
    op.add_column("app_registration", sa.Column("terms_version", sa.String(length=50), nullable=True))
