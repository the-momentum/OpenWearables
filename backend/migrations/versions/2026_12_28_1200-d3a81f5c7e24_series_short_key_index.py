"""series short key index

Revision ID: d3a81f5c7e24
Revises: bc7919069555

The unique index on the short key is built in the background once every sample has its short ids
(index_series_short_key_task), not here: on a large table that takes hours. This revision only allows the build. The
downgrade forbids it and drops the index, since an earlier release doesn't retry a write that meets the second unique
index.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d3a81f5c7e24"
down_revision: Union[str, None] = "bc7919069555"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("DELETE FROM data_migration WHERE name IN ('series_short_key', 'series_short_key:enabled')")
    # Not now(), which is when the first of the pending revisions began
    op.execute("INSERT INTO data_migration (name, created_at) VALUES ('series_short_key:enabled', clock_timestamp())")


def downgrade() -> None:
    # The lock the task holds while it runs, so it can't create the index or its marker after this
    lock = sa.text("SELECT pg_try_advisory_xact_lock(hashtextextended('data_migration:series_short_key', 0))")
    if not op.get_bind().execute(lock).scalar():
        raise RuntimeError(
            "The index on the series short key is being built. Wait until it is done, then downgrade again."
        )
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP INDEX IF EXISTS uq_series_sample_short_key")
    op.execute("DELETE FROM data_migration WHERE name IN ('series_short_key', 'series_short_key:enabled')")
